// SPDX-FileCopyrightText: 2022 James R. Barlow
// SPDX-License-Identifier: MPL-2.0

#include "object.h"
#include "locked_bindings.h"
#include "numeric-inl.h"
#include "pikepdf.h"
#include "qpdf_lock.h"
#include "utils.h"

#include "namepath.h"
#include "parsers.h"

#include <cctype>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <optional>
#include <utility>

#include <qpdf/Buffer.hh>
#include <qpdf/Constants.h>
#include <qpdf/DLL.h>
#include <qpdf/Pl_String.hh>
#include <qpdf/QPDF.hh>
#include <qpdf/QPDFExc.hh>
#include <qpdf/QPDFObjGen.hh>
#include <qpdf/QPDFObjectHandle.hh>
#include <qpdf/QPDFWriter.hh>
#include <qpdf/QPDFXRefEntry.hh>
#include <qpdf/Types.h>

// Encodes Python key to bytes, handling surrogates for invalid UTF-8.
std::string string_from_key(py::handle key)
{
    if (py::isinstance<py::bytes>(key)) {
        py::bytes b = py::borrow<py::bytes>(key);
        return std::string(static_cast<const char *>(b.data()), b.size());
    }
    if (py::isinstance<py::str>(key)) {
        py::bytes encoded_key =
            py::borrow<py::bytes>(key.attr("encode")("utf-8", "surrogateescape"));
        return std::string(
            static_cast<const char *>(encoded_key.data()), encoded_key.size());
    }
    throw py::type_error("Key must be str or bytes");
}

/*
  Helper: Decode C++ string to Python str using surrogateescape
  This prevents crashes when dictionary keys contain invalid UTF-8 (e.g. \x80)
*/
py::str safe_decode(std::string const &s)
{
    // Use the C-API to handle the specific "surrogateescape" requirement
    // PyUnicode_DecodeUTF8 returns a "New Reference"
    py::handle py_s = PyUnicode_DecodeUTF8(s.c_str(), s.size(), "surrogateescape");

    if (!py_s) {
        throw py::python_error(); // LCOV_EXCL_LINE
    }

    return py::steal<py::str>(py_s);
}

/*
Type table

See objects.rst. In short and with technical details:

These qpdf types are directly mapped to a native Python equivalent. The C++
object is never returned to Python; a Python object is returned instead.
Adding one of these to a qpdf container type causes the appropriate conversion.
    Boolean <-> bool
    Integer <-> int
    Real <-> Decimal
    Real <- float
    Null <-> None

PDF semantics dictate that setting a dictionary key to Null deletes the key.

    d['/Key'] = None  # would delete /Key

For Python users this would be unexpected, so this action is prohibited.
You cannot set keys to None.

pikepdf.String is a "type" that can be converted with str() or bytes() as
needed.

*/

void ensure_array(QPDFObjectHandle h, const char *action)
{
    if (!h.isArray()) {
        std::string msg = std::string("pikepdf.Object is not an Array: cannot ") +
                          action + " object of type " + h.getTypeName();
        throw py::type_error(msg.c_str());
    }
}

size_t list_range_check(QPDFObjectHandle h, int index)
{
    ensure_array(h, "index");
    int n = h.getArrayNItems();
    if (index < 0)
        index += n; // Support negative indexing
    if (index < 0 || index >= n)
        throw py::index_error("array index out of range");
    return static_cast<size_t>(index);
}

static void ensure_keyed(
    QPDFObjectHandle &h, const char *action, std::string const &key)
{
    if (!h.isDictionary() && !h.isStream()) {
        throw py::value_error(("pikepdf.Object is not a Dictionary or Stream: cannot " +
                               std::string(action) + " key '" + key +
                               "' on object of type " + h.getTypeName())
                .c_str());
    }
}

// Whether `dict` has a value for `key` that is not null. `holder` is the
// dictionary itself, or the stream whose dictionary it is.
//
// To tell whether the value is null, qpdf has to load it if it is an indirect
// object that nothing has read yet. The caller holds the lock of the holder's
// Pdf, which is the Pdf of the value too, unless the holder has no owner: a
// Dictionary built in Python can hold an indirect object of a Pdf. Then the
// value's Pdf is locked here, for the time it takes to look at it.
static bool dict_has_key(
    QPDFObjectHandle &holder, QPDFObjectHandle &dict, std::string const &key)
{
    if (holder.getOwningQPDF())
        return dict.hasKey(key);
    auto value = dict.getKey(key);
    ChildLockGuard value_lock(holder, value);
    return !value.isNull();
}

bool object_has_key(QPDFObjectHandle h, std::string const &key)
{
    ensure_keyed(h, "check existence of", key);
    QPDFObjectHandle dict = h.isStream() ? h.getDict() : h;
    return dict_has_key(h, dict, key);
}

bool array_has_item(QPDFObjectHandle haystack, QPDFObjectHandle needle)
{
    if (!haystack.isArray())
        throw std::logic_error("pikepdf.Object is not an Array"); // LCOV_EXCL_LINE

    for (auto &item : haystack.aitems()) {
        if (objecthandle_equal(item, needle))
            return true;
    }
    return false;
}

// The value of a key of h, which is a Dictionary or Stream, if it has one.
static std::optional<QPDFObjectHandle> find_key_in_keyed(
    QPDFObjectHandle &h, std::string const &key)
{
    QPDFObjectHandle dict = h.isStream() ? h.getDict() : h;
    if (!dict_has_key(h, dict, key))
        return std::nullopt;
    return adopt_key_on_read(h, dict, key, dict.getKey(key));
}

std::optional<QPDFObjectHandle> find_key_locked(
    QPDFObjectHandle &h, std::string const &key)
{
    if (!h.isDictionary() && !h.isStream())
        return std::nullopt;
    return find_key_in_keyed(h, key);
}

QPDFObjectHandle object_get_key_locked(QPDFObjectHandle &h, std::string const &key)
{
    ensure_keyed(h, "get", key);
    auto value = find_key_in_keyed(h, key);
    if (!value)
        throw py::key_error(key.c_str());
    return *value;
}

QPDFObjectHandle object_get_key(QPDFObjectHandle h, std::string const &key)
{
    QpdfLockGuard lock(h);
    return object_get_key_locked(h, key);
}

void object_set_key_locked(
    QPDFObjectHandle &h, std::string const &key, QPDFObjectHandle const &value)
{
    ensure_keyed(h, "set", key);
    if (value.isNull())
        throw py::value_error(
            "PDF Dictionary keys may not be set to None - use 'del' to remove");
    if (!str_startswith(key, "/"))
        throw py::key_error("PDF Dictionary keys must begin with '/'");
    if (h.isStream() && key == "/Length") {
        throw py::key_error("/Length may not be modified");
    }

    // For streams, the actual dictionary is attached to stream object
    QPDFObjectHandle dict = h.isStream() ? h.getDict() : h;

    // A stream dictionary has no owner of its own, so take the owner from the
    // stream object.
    QPDF *owner = live_owner(h);
    auto old_value = dict.hasKey(key) ? dict.getKey(key) : QPDFObjectHandle();
    auto adopted = adopt_into(owner, value);
    dict.replaceKey(key, adopted);
    // Releasing the replaced value's owner lets it be inserted into another
    // Pdf. Assigning a key to the value it already holds must not disconnect
    // the value that is still there.
    if (old_value.isInitialized() && !old_value.isSameObjectAs(adopted))
        disconnect_from_owner(owner, old_value);
}

void object_set_key(QPDFObjectHandle h, std::string const &key, QPDFObjectHandle &value)
{
    QpdfLockGuard lock(h);
    object_set_key_locked(h, key, value);
}

void object_del_key_locked(QPDFObjectHandle &h, std::string const &key)
{
    ensure_keyed(h, "delete", key);
    if (h.isStream() && key == "/Length") {
        throw py::key_error("/Length may not be deleted");
    }

    // For streams, the actual dictionary is attached to stream object
    QPDFObjectHandle dict = h.isStream() ? h.getDict() : h;

    if (!dict.hasKey(key))
        throw py::key_error(key.c_str());

    auto old_value = dict.getKey(key);
    dict.removeKey(key);
    disconnect_from_owner(live_owner(h), old_value);
}

void object_del_key(QPDFObjectHandle h, std::string const &key)
{
    QpdfLockGuard lock(h);
    object_del_key_locked(h, key);
}

namespace {
// Where walk_namepath() stopped short: the component of the path that it could
// not follow, and the object that it could not follow it from.
struct NamePathStop {
    size_t position = 0;
    QPDFObjectHandle at;
};
} // namespace

// Follow the first `end` components of a path. If one of them leads nowhere,
// say which in `stop` and return nothing.
static std::optional<QPDFObjectHandle> walk_namepath(
    QPDFObjectHandle const &h, NamePath const &path, size_t end, NamePathStop &stop)
{
    auto const &components = path.components();
    QPDFObjectHandle current = h;
    for (size_t i = 0; i < end; ++i) {
        stop = {i, current};
        if (std::holds_alternative<std::string>(components[i])) {
            auto const &key = std::get<std::string>(components[i]);
            if (!current.isDictionary() && !current.isStream())
                return std::nullopt;
            QPDFObjectHandle dict = current.isStream() ? current.getDict() : current;
            if (!dict.hasKey(key))
                return std::nullopt;
            current = adopt_key_on_read(current, dict, key, dict.getKey(key));
        } else {
            int index = std::get<int>(components[i]);
            if (!current.isArray())
                return std::nullopt;
            int size = current.getArrayNItems();
            if (index < 0)
                index += size;
            if (index < 0 || index >= size)
                return std::nullopt;
            current = adopt_item_on_read(current, index, current.getArrayItem(index));
        }
    }
    return current;
}

// Raise the Python exception that explains why walk_namepath() stopped.
[[noreturn]] static void throw_namepath_error(NamePath const &path, NamePathStop &stop)
{
    auto const &component = path.components()[stop.position];
    auto where = path.format_path(stop.position);
    if (std::holds_alternative<std::string>(component)) {
        if (!stop.at.isDictionary() && !stop.at.isStream())
            throw py::type_error(("Expected Dictionary or Stream at " + where +
                                  ", got " + stop.at.getTypeName())
                    .c_str());
        throw py::key_error(("Key " + std::get<std::string>(component) +
                             " not found; traversed " + where)
                .c_str());
    }
    if (!stop.at.isArray())
        throw py::type_error(
            ("Expected Array at " + where + ", got " + stop.at.getTypeName()).c_str());
    int index = std::get<int>(component);
    if (index < 0)
        index += stop.at.getArrayNItems();
    throw py::index_error(
        ("Index " + std::to_string(index) + " out of range at " + where).c_str());
}

std::optional<QPDFObjectHandle> find_namepath(
    QPDFObjectHandle const &h, NamePath const &path)
{
    NamePathStop stop;
    return walk_namepath(h, path, path.size(), stop);
}

// Traverse a NamePath, returning the final object or throwing with context
QPDFObjectHandle traverse_namepath(
    QPDFObjectHandle h, NamePath const &path, bool for_set)
{
    NamePathStop stop;
    auto value = walk_namepath(h, path, for_set ? path.size() - 1 : path.size(), stop);
    if (!value)
        throw_namepath_error(path, stop);
    return *value;
}

QPDFObjectHandle copy_object(QPDFObjectHandle &h)
{
    if (h.isStream())
        return h.copyStream();
    return h.shallowCopy();
}

// Find out why decoding a stream failed, from the warnings qpdf issued.
//
// For a stream whose data is read from a file, qpdf traps the exception a
// decode pipeline throws and records it as a warning; the caller is told only
// that the stream is unfilterable. This recovers the pipeline's message from
// the warnings issued since there were `warnings_before` of them.
//
// qpdf exposes its warnings only by handing the whole list over, so they are
// taken and then given back in the same order.
static std::optional<std::string> decode_failure_cause(
    QPDF &q, QpdfEntry *entry, QPDFObjGen og, size_t warnings_before)
{
    if (q.numWarnings() <= warnings_before)
        return std::nullopt;

    const std::string prefix =
        "error decoding stream data for object " + og.unparse(' ') + ": ";
    std::optional<std::string> cause;
    auto warnings = q.getWarnings();
    for (size_t i = warnings_before; i < warnings.size() && !cause; ++i) {
        auto const &detail = warnings[i].getMessageDetail();
        if (detail.starts_with(prefix))
            cause = detail.substr(prefix.size());
    }

    // Giving a warning back would log it a second time if qpdf is logging
    // warnings as they are issued.
    bool logging = entry && !entry->warnings_suppressed.load(std::memory_order_relaxed);
    if (logging)
        q.setSuppressWarnings(true);
    for (auto const &w : warnings)
        q.warn(w);
    if (logging)
        q.setSuppressWarnings(false);
    return cause;
}

std::shared_ptr<Buffer> get_stream_data(
    QPDFObjectHandle &h, qpdf_stream_decode_level_e decode_level)
{
    QPDF *owner = h.getOwningQPDF();
    QpdfLockGuard lock(owner);
    PipelineErrorCapture capture;
    size_t warnings_before = owner ? owner->numWarnings() : 0;
    try {
        return h.getStreamData(decode_level);
    } catch (const QPDFExc &e) {
        capture.rethrow_if_captured();

        // Make a new exception that has the objgen info, since qpdf's
        // will not
        std::optional<std::string> cause;
        if (owner)
            cause = decode_failure_cause(
                *owner, lock.entry(), h.getObjGen(), warnings_before);
        std::string msg = cause ? *cause : e.getMessageDetail();
        str_replace(msg, "getStreamData", "read_bytes");
        QPDFExc located(e.getErrorCode(),
            e.getFilename(),
            std::string("object ") + h.getObjGen().unparse(),
            e.getFilePosition(),
            msg);
        if (cause)
            throw_data_decoding_error(located.what());
        throw located;
    } catch (...) {
        capture.rethrow_if_captured();
        throw;
    }
}

void init_object(py::module_ &m)
{
    py::enum_<qpdf_object_type_e>(m, "ObjectType")
        .value("uninitialized", qpdf_object_type_e::ot_uninitialized)
        .value("reserved", qpdf_object_type_e::ot_reserved)
        .value("null", qpdf_object_type_e::ot_null)
        .value("boolean", qpdf_object_type_e::ot_boolean)
        .value("integer", qpdf_object_type_e::ot_integer)
        .value("real", qpdf_object_type_e::ot_real)
        .value("string", qpdf_object_type_e::ot_string)
        .value("name_", qpdf_object_type_e::ot_name)
        .value("array", qpdf_object_type_e::ot_array)
        .value("dictionary", qpdf_object_type_e::ot_dictionary)
        .value("stream", qpdf_object_type_e::ot_stream)
        .value("operator", qpdf_object_type_e::ot_operator)
        .value("inlineimage", qpdf_object_type_e::ot_inlineimage);

    // Buffer protocol implementation for Buffer class via PyType_Slot.
    // This is needed because nanobind removed py::buffer_protocol().
    static PyType_Slot buffer_slots[] = {
        {Py_tp_traverse,
            (void *)+[](PyObject *self, visitproc visit, void *arg) -> int {
                Py_VISIT(Py_TYPE(self));
                return 0;
            }},
        {Py_tp_clear, (void *)+[](PyObject *) -> int { return 0; }},
        {Py_bf_getbuffer,
            (void *)+[](PyObject *exporter, Py_buffer *view, int flags) -> int {
                // LCOV_EXCL_START - defensive; CPython always passes a valid view
                if (view == nullptr) {
                    PyErr_SetString(PyExc_BufferError, "NULL Py_buffer pointer");
                    return -1;
                }
                // LCOV_EXCL_STOP
                Buffer *b = py::inst_ptr<Buffer>(exporter);
                view->buf = b->getBuffer();
                view->obj = exporter;
                Py_INCREF(exporter);
                view->len = static_cast<Py_ssize_t>(b->getSize());
                view->itemsize = 1;
                view->readonly = 1;
                view->ndim = 1;
                view->format =
                    (flags & PyBUF_FORMAT) ? const_cast<char *>("B") : nullptr;
                view->shape = (flags & PyBUF_ND) ? &view->len : nullptr;
                view->strides = (flags & PyBUF_STRIDES) ? &view->itemsize : nullptr;
                view->suboffsets = nullptr;
                view->internal = nullptr;
                return 0;
            }},
        {Py_bf_releasebuffer,
            (void *)+[](PyObject *, Py_buffer *) -> void {
                // Nothing to release
            }},
        {0, nullptr}};

    locked_class_<Buffer>(m, "Buffer", py::type_slots(buffer_slots))
        .def("__bytes__",
            [](Buffer &b) {
                return py::bytes((const char *)b.getBuffer(), b.getSize());
            })
        .def("__len__", [](Buffer &b) { return b.getSize(); });

    init_object_list(m);
    init_object_map(m);

// MSVC raises a false positive warning here
#if _MSC_VER
#    pragma warning(suppress : 4267)
#endif
    auto object =
        locked_class_<QPDFObjectHandle>(m, "Object", py::type_slots(pikepdf_gc_slots));
    object.def_prop_ro("_type_code", shallow(&QPDFObjectHandle::getTypeCode))
        .def_prop_ro("_type_code_int", shallow([](QPDFObjectHandle &self) {
            return static_cast<int>(self.getTypeCode());
        }))
        .def_prop_ro("_type_name", shallow(&QPDFObjectHandle::getTypeName))
        .def("is_owned_by",
            shallow([](QPDFObjectHandle &h, QPDF &possible_owner) {
                return (live_owner(h) == &possible_owner);
            }),
            py::arg("possible_owner"))
        .def("same_owner_as",
            shallow([](QPDFObjectHandle &self, QPDFObjectHandle &other) {
                return live_owner(self) == live_owner(other);
            }))
        .def("is_same_object_as",
            // A test of identity, which reads neither object, so it takes no
            // lock.
            unlocked([](QPDFObjectHandle &self, py::handle other) {
                if (py::isinstance<QPDFObjectHandle>(other))
                    return self.isSameObjectAs(py::cast<QPDFObjectHandle>(other));
                if (py::isinstance<QPDFObjectHelper>(other))
                    return self.isSameObjectAs(
                        py::cast<QPDFObjectHelper &>(other).getObjectHandle());
                return false;
            }),
            py::arg("other").none())
        .def("with_same_owner_as",
            [](QPDFObjectHandle &self, QPDFObjectHandle &other) {
                QPDF *self_owner = live_owner(self);
                QPDF *other_owner = live_owner(other);

                if (self_owner == other_owner)
                    return self;
                if (!other_owner)
                    throw py::value_error(
                        "with_same_owner_as() called for object that has no owner");
                if (!self.isIndirect()) {
                    refuse_to_steal(self, other_owner);
                    return make_direct_indirect(other_owner, self);
                }

                auto self_in_other = other_owner->copyForeignObject(self);
                adopt_children_into(other_owner, self_in_other);
                return self_in_other;
            })
        .def_prop_ro("is_indirect", shallow(&QPDFObjectHandle::isIndirect))
        .def("__repr__", [](QPDFObjectHandle &self) { return objecthandle_repr(self); })
        .def("__hash__",
            [](QPDFObjectHandle &self) -> py::int_ {
                if (self.isIndirect())
                    throw py::type_error("Can't hash indirect object");

                // Objects which compare equal must have the same hash value
                switch (self.getTypeCode()) {
                case qpdf_object_type_e::ot_string: {
                    // Hash the text as a str: a String equals the str it
                    // decodes to, and any String with the same text.
                    auto v = self.getUTF8Value();
                    return py::int_(py::hash(py::str(v.data(), v.size())));
                }
                case qpdf_object_type_e::ot_name: {
                    // Hash the UTF-8 text as a str, since a Name equals that
                    // str. A name that is not valid UTF-8 equals no str, so
                    // its bytes will do.
                    auto v = self.getName();
                    auto text = py::steal<py::object>(PyUnicode_DecodeUTF8(
                        v.data(), static_cast<Py_ssize_t>(v.size()), "strict"));
                    if (!text.is_valid()) {
                        PyErr_Clear();
                        return py::int_(py::hash(py::bytes(v.data(), v.size())));
                    }
                    return py::int_(py::hash(text));
                }
                case qpdf_object_type_e::ot_operator: {
                    auto v = self.getOperatorValue();
                    return py::int_(py::hash(py::bytes(v.data(), v.size())));
                }
                case qpdf_object_type_e::ot_integer:
                    return py::int_(py::hash(py::int_(self.getIntValue())));
                case qpdf_object_type_e::ot_boolean:
                    return py::int_(py::hash(py::bool_(self.getBoolValue())));
                case qpdf_object_type_e::ot_real:
                    // Hash the Decimal this becomes in implicit mode. Python
                    // guarantees a Decimal and an equal int/float hash alike, so
                    // Real('1.0') and 1 -- which compare equal -- agree here too.
                    return py::int_(py::hash(decimal_from_pdfobject(self)));
                case qpdf_object_type_e::ot_null:
                    return py::int_(py::hash(py::none()));
                case qpdf_object_type_e::ot_array:
                case qpdf_object_type_e::ot_dictionary:
                case qpdf_object_type_e::ot_stream:
                case qpdf_object_type_e::ot_inlineimage:
                    throw py::type_error("Can't hash mutable object");
                default:
                    break;
                }
                throw std::logic_error("don't know how to hash this"); // LCOV_EXCL_LINE
            })
        .def(
            "__eq__",
            [](QPDFObjectHandle &self, QPDFObjectHandle &other) {
                return objecthandle_equal(self, other);
            },
            py::is_operator())
        .def(
            "__eq__",
            [](QPDFObjectHandle &self, py::str other) {
                std::string utf8_other = py::cast<std::string>(other);
                switch (self.getTypeCode()) {
                case qpdf_object_type_e::ot_string:
                    return self.getUTF8Value() == utf8_other;
                case qpdf_object_type_e::ot_name:
                    return self.getName() == utf8_other;
                default:
                    return false;
                }
            },
            py::is_operator())
        .def("__eq__",
            // A String or Name equals the str it decodes to, and must hash
            // like it, so it cannot also equal bytes, which never equal a
            // str. Compare bytes(obj) for the raw data. Without this
            // overload, the one below would convert the bytes to a String
            // and compare by content. It reads nothing, so it takes no lock.
            unlocked([](QPDFObjectHandle &, py::bytes) { return false; }),
            py::is_operator())
        .def(
            "__eq__",
            [](QPDFObjectHandle &self, EncodedObject const &other) -> py::object {
                if (!other.ok())
                    return py::borrow<py::object>(py::handle(Py_NotImplemented));
                bool result = objecthandle_equal(self, other.get());
                return py::bool_(result);
            },
            py::is_operator())
        .def("__copy__", &copy_object)
        .def("__len__", shallow([](QPDFObjectHandle &h) -> size_t {
            if (h.isDictionary()) {
                // getKeys constructs a new object, so this is better
                return static_cast<size_t>(h.getDictAsMap().size());
            } else if (h.isArray()) {
                int nitems = h.getArrayNItems();
                // LCOV_EXCL_START
                if (nitems < 0) {
                    throw std::logic_error("Array items < 0");
                }
                // LCOV_EXCL_STOP
                return static_cast<size_t>(nitems);
            }
            if (h.isStream())
                throw py::type_error(
                    "length not defined for object - "
                    "use len(obj.keys()) for number of dictionary keys, "
                    "or len(bytes(obj)) for length of stream data");
            throw py::type_error("length not defined for object");
        }))
        .def("__bool__", shallow([](QPDFObjectHandle &h) -> bool {
            // Handle boolean objects (in explicit conversion mode)
            if (h.isBool()) {
                return h.getBoolValue();
            }
            if (h.isDictionary()) {
                return h.getDictAsMap().size() > 0;
            } else if (h.isArray()) {
                int nitems = h.getArrayNItems();
                // LCOV_EXCL_START
                if (nitems < 0) {
                    throw std::logic_error("Array items < 0");
                }
                // LCOV_EXCL_STOP
                return nitems > 0;
            } else if (h.isStream()) {
                auto stream_dict = h.getDict();
                auto len = stream_dict.getKey("/Length");
                if (len.isNull() || !len.isInteger() || len.getIntValue() <= 0) {
                    return false;
                }
                return true;
            } else if (h.isString()) {
                return h.getStringValue().size() > 0;
            } else if (h.isName()) {
                // getName() includes the leading '/'
                return h.getName().size() > 1;
            } else if (h.isOperator()) {
                return h.getOperatorValue().size() > 0;
            } else if (h.isInteger()) {
                return h.getIntValue() != 0;
            } else if (h.isReal()) {
                // qpdf accepts real tokens that C++ number parsing rejects;
                // treat anything unparseable or non-finite as false.
                auto value = real_as_double(h);
                return value.has_value() && *value != 0.0;
            } else if (h.isNull()) {
                return false;
            }
            // LCOV_EXCL_START
            PyErr_SetString(PyExc_NotImplementedError, "code is unreachable");
            throw py::python_error();
            // LCOV_EXCL_STOP
        }))
        .def("__format__",
            // Needs the Python object itself, to format a non-numeric Object
            // as str() does, so it has no argument whose Pdf the wrapper
            // could lock. It locks the owner itself while it reads the value.
            unlocked([](py::handle self, py::str format_spec) -> py::object {
                auto &h = py::cast<QPDFObjectHandle &>(self);
                py::object value;
                {
                    QpdfLockGuard lock(h);
                    if (h.isBool())
                        value = py::bool_(h.getBoolValue());
                    else if (h.isInteger() || h.isReal())
                        value = arithmetic_operand(h, false);
                }
                if (!value.is_valid()) {
                    // Any other object formats as object.__format__ would:
                    // str() for an empty spec, and TypeError otherwise.
                    if (PyUnicode_GetLength(format_spec.ptr()) != 0)
                        throw py::type_error("unsupported format string passed to "
                                             "pikepdf.Object.__format__");
                    return py::str(self);
                }
                PyObject *result = PyObject_Format(value.ptr(), format_spec.ptr());
                if (!result)
                    throw py::python_error();
                return py::steal(result);
            }))
        .def("_get_real_value", [](QPDFObjectHandle &h) -> std::string {
            if (!h.isReal())
                throw py::type_error( // LCOV_EXCL_LINE
                    "Object is not a real number");
            return h.getRealValue();
        });

    init_object_arithmetic(object);
    init_object_methods(object);
    init_typed_conversions(m);

    locked_module_ lm(m);
    lm.def("_new_boolean", &QPDFObjectHandle::newBool);
    lm.def("_new_integer", &QPDFObjectHandle::newInteger);
    lm.def("_new_real",
        [](const std::string &value) { return QPDFObjectHandle::newReal(value); });
    lm.def(
        "_new_real",
        [](double value, uint places) {
            return QPDFObjectHandle::newReal(value, places);
        },
        py::arg("value"),
        py::arg("places") = 0);
    lm.def("_new_name", [](const std::string &s) {
        if (s.empty() || s[0] != '/')
            throw py::value_error("Name objects must begin with '/'");
        return QPDFObjectHandle::newName(s);
    });
    // The str or bytes that the string, or the operator, is made of
    lm.def("_new_string", [](OpaqueObject const &s) {
        return QPDFObjectHandle::newString(to_string(s.handle()));
    });
    lm.def("_new_string_utf8", [](const std::string &utf8) {
        return QPDFObjectHandle::newUnicodeString(utf8);
    });
    // A new container refers to its items and reads none of them, so the
    // Pdfs that the items of the iterable or the dict belong to are not
    // locked.
    lm.def("_new_array", [](py::iterable iterable) {
        return QPDFObjectHandle::newArray(array_builder(iterable));
    });
    lm.def("_new_dictionary", [](py::dict dict) {
        return QPDFObjectHandle::newDictionary(dict_builder(dict));
    });
    lm.def("_new_stream", [](QPDF &owner, py::bytes data) {
        // This makes a copy of the data
        return QPDFObjectHandle::newStream(&owner, to_string(data));
    });
    lm.def(
        "_new_operator",
        [](OpaqueObject const &op) {
            return QPDFObjectHandle::newOperator(to_string(op.handle()));
        },
        py::arg("op"));
    lm.def("_Null", &QPDFObjectHandle::newNull);

    locked_class_<QPDFObjectHandle::ParserCallbacks, PyParserCallbacks>(
        m, "StreamParser", py::type_slots(pikepdf_gc_slots))
        .def_trampoline_constructor<>()
        // LCOV_EXCL_START
        // coverage misses the virtual function call ::handleObject here.
        .def("handle_object",
            [](QPDFObjectHandle::ParserCallbacks &parsercallbacks,
                QPDFObjectHandle &h,
                size_t offset,
                size_t length) { parsercallbacks.handleObject(h, offset, length); })
        // LCOV_EXCL_STOP
        .def("handle_eof", &QPDFObjectHandle::ParserCallbacks::handleEOF);

    // Since QPDFEmbeddedFileDocumentHelper::getEmbeddedFiles returns
    // std::map<std::string, std::shared_ptr<QPDFFileSpecObjectHelper>>
    locked_class_<QPDFObjectHelper>(m, "ObjectHelper", py::type_slots(pikepdf_gc_slots))
        .def(
            "__eq__",
            [](QPDFObjectHelper &self, QPDFObjectHelper &other) {
                // Object helpers are equal if their object handles are equal
                return objecthandle_equal(
                    self.getObjectHandle(), other.getObjectHandle());
            },
            py::is_operator())
        .def_prop_ro("obj", [](QPDFObjectHelper &poh) -> QPDFObjectHandle {
            return poh.getObjectHandle();
        });

    lm.def(
        "_encode",
        [](EncodedObject const &handle) { return handle.get(); },
        py::arg("handle").none());
    lm.def("unparse", [](EncodedObject const &obj) -> py::bytes {
        auto s = obj.get().unparseBinary();
        return py::bytes(s.data(), s.size());
    });
} // init_object
