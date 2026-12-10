// SPDX-FileCopyrightText: 2022 James R. Barlow
// SPDX-License-Identifier: MPL-2.0

// Second half of the QPDFObjectHandle ("Object") binding, split out of
// object.cpp so each translation unit's nanobind template instantiation uses
// less peak compiler memory (see the x86_64 CI build notes in pyproject.toml).

#include "locked_bindings.h"
#include "pikepdf.h"
#include "qpdf_lock.h"
#include "utils.h"

#include "namepath.h"
#include "parsers.h"

#include <algorithm>
#include <cctype>
#include <cerrno>
#include <charconv>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <optional>
#include <set>
#include <string>
#include <system_error>
#include <vector>

#include "numeric-inl.h"
#include "object.h"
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

// The helpers in this file take no lock. The bindings that call them hold the
// lock of the Pdf that owns the object, and take the lock of a value they read
// out of a container that has no owner with ChildLockGuard.

// Convert QPDF Dictionary/Stream to temporary Python dict, or throw
static py::dict pydict_from_object(QPDFObjectHandle h, const char *method_name)
{
    auto holder = h;
    if (h.isStream())
        h = h.getDict();

    if (!h.isDictionary()) {
        std::string msg = std::string(method_name) + "() not available on this type";
        throw py::type_error(msg.c_str());
    }

    adopt_children_on_read(holder, h);
    auto dict_map = h.getDictAsMap();
    py::dict pydict;
    for (auto const &item : dict_map) {
        pydict[safe_decode(item.first)] = py::cast(item.second);
    }
    return pydict;
}

// as_int()/as_bool()/as_decimal() insist on an exact PDF type, so that a value
// the caller believes is one type is never silently read as another, unless
// the caller opts in with coerce=True.
[[noreturn]] static void raise_overflow()
{
    PyErr_SetString(
        PyExc_OverflowError, "value is out of range for a 64-bit PDF integer");
    throw py::python_error();
}

// Parse the whole string as an integer. Returns nullopt if the text is not an
// integer at all; raises OverflowError if it is an integer that does not fit.
static std::optional<long long> parse_ll(std::string const &s)
{
    char const *begin = s.data();
    char const *end = s.data() + s.size();
    if (begin != end && *begin == '+')
        ++begin; // std::from_chars does not accept a leading '+'
    if (begin == end)
        return std::nullopt;
    long long value = 0;
    auto result = std::from_chars(begin, end, value);
    if (result.ec == std::errc::result_out_of_range)
        raise_overflow();
    if (result.ec != std::errc() || result.ptr != end)
        return std::nullopt;
    return value;
}

// Truncate toward zero, raising OverflowError rather than invoking undefined
// behaviour when the value does not fit in long long.
static long long double_to_ll_trunc(double value)
{
    double t = std::trunc(value);
    // -2^63 is exactly representable; 2^63 is the first double above the range.
    if (!(t >= -9223372036854775808.0) || !(t < 9223372036854775808.0))
        raise_overflow();
    return static_cast<long long>(t);
}

static std::optional<long long> try_as_int(QPDFObjectHandle &h, bool coerce)
{
    if (h.isInteger())
        return h.getIntValue();
    if (!coerce)
        return std::nullopt;
    if (h.isReal()) {
        auto value = real_as_double(h);
        if (!value)
            return std::nullopt;
        return double_to_ll_trunc(*value);
    }
    if (h.isString()) {
        auto text = trimmed(h.getUTF8Value());
        // Integer text is converted exactly; anything else goes through double.
        if (auto exact = parse_ll(text))
            return exact;
        auto value = parse_double(text);
        if (!value)
            return std::nullopt;
        return double_to_ll_trunc(*value);
    }
    return std::nullopt;
}

static std::optional<bool> try_as_bool(QPDFObjectHandle &h, bool coerce)
{
    if (h.isBool())
        return h.getBoolValue();
    if (!coerce)
        return std::nullopt;
    if (h.isInteger())
        return h.getIntValue() != 0;
    if (h.isReal()) {
        auto value = real_as_double(h);
        if (!value)
            return std::nullopt;
        return *value != 0.0;
    }
    return std::nullopt;
}

static std::optional<double> try_as_double(QPDFObjectHandle &h, bool coerce)
{
    if (h.isInteger())
        return static_cast<double>(h.getIntValue());
    if (h.isReal())
        return real_as_double(h);
    if (!coerce)
        return std::nullopt;
    if (h.isString())
        return parse_double(trimmed(h.getUTF8Value()));
    return std::nullopt;
}

static std::optional<py::object> try_as_decimal(QPDFObjectHandle &h, bool coerce)
{
    if (h.isReal()) {
        // Validate the token text the same way try_as_double() does, so that a
        // Real holding "nan"/"inf" cannot become Decimal('NaN')/Decimal('Infinity').
        if (!real_as_double(h))
            return std::nullopt;
        return decimal_from_pdfobject(h);
    }
    if (!coerce)
        return std::nullopt;
    if (h.isInteger())
        return decimal_from_pdfobject(h);
    if (h.isString()) {
        auto text = trimmed(h.getUTF8Value());
        // Validate as a double so that Decimal('Infinity') and Decimal('NaN')
        // cannot be constructed, but build from the text to keep every digit.
        if (!parse_double(text))
            return std::nullopt;
        auto Decimal = get_decimal_type();
        return py::object(Decimal(py::cast(text)));
    }
    return std::nullopt;
}

[[noreturn]] static void raise_expected(QPDFObjectHandle &h, char const *expected)
{
    throw py::type_error(
        (std::string("Expected ") + expected + ", got " + h.getTypeName()).c_str());
}

// The as_*(default) conversions, shared with the get_*() typed getters.
static py::object int_or_default(QPDFObjectHandle &h, py::handle default_, bool coerce)
{
    std::optional<long long> value;
    try {
        value = try_as_int(h, coerce);
    } catch (py::python_error &e) {
        // A value out of range for a 64-bit PDF integer is a value the caller
        // cannot use, so a supplied default answers the question just as well
        // as it does for a type mismatch. The no-default overload of as_int()
        // still raises OverflowError.
        if (!e.matches(PyExc_OverflowError))
            throw;
        e.restore();
        PyErr_Clear();
        return py::borrow<py::object>(default_);
    }
    if (!value)
        return py::borrow<py::object>(default_);
    return py::cast(*value);
}

static py::object bool_or_default(QPDFObjectHandle &h, py::handle default_, bool coerce)
{
    auto value = try_as_bool(h, coerce);
    if (!value)
        return py::borrow<py::object>(default_);
    return py::cast(*value);
}

static py::object float_or_default(
    QPDFObjectHandle &h, py::handle default_, bool coerce)
{
    auto value = try_as_double(h, coerce);
    if (!value)
        return py::borrow<py::object>(default_);
    return py::cast(*value);
}

static py::object decimal_or_default(
    QPDFObjectHandle &h, py::handle default_, bool coerce)
{
    auto value = try_as_decimal(h, coerce);
    if (!value)
        return py::borrow<py::object>(default_);
    return *value;
}

static py::object dict_or_default(QPDFObjectHandle &h, py::handle default_)
{
    if (!h.isDictionary())
        return py::borrow<py::object>(default_);
    adopt_children_on_read(h, h);
    return py::cast(h.getDictAsMap());
}

static py::object list_or_default(QPDFObjectHandle &h, py::handle default_)
{
    if (!h.isArray())
        return py::borrow<py::object>(default_);
    adopt_children_on_read(h, h);
    return py::cast(h.getArrayAsVector());
}

static py::object str_or_default(QPDFObjectHandle &h, py::handle default_)
{
    if (!h.isString())
        return py::borrow<py::object>(default_);
    auto v = h.getUTF8Value();
    return py::str(v.data(), v.size());
}

static py::object bytes_or_default(QPDFObjectHandle &h, py::handle default_)
{
    if (!h.isString())
        return py::borrow<py::object>(default_);
    auto v = h.getStringValue();
    return py::bytes(v.data(), v.size());
}

// Convert a QPDFObjectHandle to a pikepdf.Object, bypassing the conversion
// mode entirely: scalars are never converted to Python int/bool/Decimal, and
// a Null comes back as a pikepdf.Object of type Null rather than None.
static py::object cast_raw(QPDFObjectHandle const &h)
{
    QPDFObjectHandle handle = h;
    QpdfLockGuard qpdf_lock(
        handle.getOwningQPDF(), QpdfLockGuard::AfterUnowned{}, std::nothrow);
    py::handle result = py::detail::type_caster_base<QPDFObjectHandle>::from_cpp(
        handle, py::rv_policy::copy, nullptr);
    if (!result.is_valid()) {
        if (PyErr_Occurred())         // LCOV_EXCL_LINE
            throw py::python_error(); // LCOV_EXCL_LINE
        throw py::cast_error();       // LCOV_EXCL_LINE
    }
    return py::steal(result);
}

// Look up a key or NamePath, returning nullopt wherever get_raw() returns its
// default: the key or path is absent, or the receiver cannot be indexed that way.
static std::optional<QPDFObjectHandle> lookup_key(
    QPDFObjectHandle &h, std::string const &key)
{
    try {
        return object_get_key_locked(h, key);
    } catch (const py::builtin_exception &) {
        return std::nullopt;
    }
}

static std::optional<QPDFObjectHandle> lookup_path(
    QPDFObjectHandle &h, NamePath const &path)
{
    if (path.empty())
        return h;
    try {
        return traverse_namepath(h, path);
    } catch (const py::builtin_exception &) {
        return std::nullopt;
    }
}

using CoercingConversion = py::object (*)(QPDFObjectHandle &, py::handle, bool);
using Conversion = py::object (*)(QPDFObjectHandle &, py::handle);

// Register a get_int()-style typed getter: look up a str, Name or NamePath key
// and convert the value, returning default if it is absent or the wrong type.
template <CoercingConversion convert>
static void def_typed_getter(locked_class_<QPDFObjectHandle> &object, char const *name)
{
    object
        .def(name,
            shallow([](QPDFObjectHandle &h,
                        std::string const &key,
                        OpaqueObject const &default_,
                        bool coerce) -> py::object {
                auto value = lookup_key(h, key);
                if (!value)
                    return default_.object();
                ChildLockGuard value_lock(h, *value);
                return convert(*value, default_.handle(), coerce);
            }),
            py::arg("key"),
            py::arg("default").none() = py::none(),
            py::kw_only(),
            py::arg("coerce") = false)
        .def(name,
            shallow([](QPDFObjectHandle &h,
                        QPDFObjectHandle &key,
                        OpaqueObject const &default_,
                        bool coerce) -> py::object {
                auto value = lookup_key(h, key.getName());
                if (!value)
                    return default_.object();
                ChildLockGuard value_lock(h, *value);
                return convert(*value, default_.handle(), coerce);
            }),
            py::arg("key"),
            py::arg("default").none() = py::none(),
            py::kw_only(),
            py::arg("coerce") = false)
        .def(
            name,
            [](QPDFObjectHandle &h,
                NamePath const &key,
                OpaqueObject const &default_,
                bool coerce) -> py::object {
                auto value = lookup_path(h, key);
                if (!value)
                    return default_.object();
                ChildLockGuard value_lock(h, *value);
                return convert(*value, default_.handle(), coerce);
            },
            py::arg("key"),
            py::arg("default").none() = py::none(),
            py::kw_only(),
            py::arg("coerce") = false);
}

// As def_typed_getter(), for conversions that take no coerce argument.
template <Conversion convert>
static void def_typed_getter(locked_class_<QPDFObjectHandle> &object, char const *name)
{
    object
        .def(name,
            shallow([](QPDFObjectHandle &h,
                        std::string const &key,
                        OpaqueObject const &default_) -> py::object {
                auto value = lookup_key(h, key);
                if (!value)
                    return default_.object();
                ChildLockGuard value_lock(h, *value);
                return convert(*value, default_.handle());
            }),
            py::arg("key"),
            py::arg("default").none() = py::none())
        .def(name,
            shallow([](QPDFObjectHandle &h,
                        QPDFObjectHandle &key,
                        OpaqueObject const &default_) -> py::object {
                auto value = lookup_key(h, key.getName());
                if (!value)
                    return default_.object();
                ChildLockGuard value_lock(h, *value);
                return convert(*value, default_.handle());
            }),
            py::arg("key"),
            py::arg("default").none() = py::none())
        .def(
            name,
            [](QPDFObjectHandle &h,
                NamePath const &key,
                OpaqueObject const &default_) -> py::object {
                auto value = lookup_path(h, key);
                if (!value)
                    return default_.object();
                ChildLockGuard value_lock(h, *value);
                return convert(*value, default_.handle());
            },
            py::arg("key"),
            py::arg("default").none() = py::none());
}

// The PDF scalar a native Python value stands for, so that the module-level
// as_int() and friends apply exactly the rules of the Object methods to it:
// bool is a Boolean, int an Integer, float and Decimal a Real, str and bytes a
// String. nullopt for anything else, and for an int out of range for a PDF
// Integer or a str that cannot be encoded as UTF-8.
static std::optional<QPDFObjectHandle> scalar_from_native(py::handle value)
{
    PyObject *p = value.ptr();
    if (PyBool_Check(p))
        return QPDFObjectHandle::newBool(p == Py_True);
    if (PyLong_Check(p)) {
        int overflow = 0;
        long long v = PyLong_AsLongLongAndOverflow(p, &overflow);
        if (overflow)
            return std::nullopt;
        if (v == -1 && PyErr_Occurred())
            throw py::python_error(); // LCOV_EXCL_LINE
        return QPDFObjectHandle::newInteger(v);
    }
    if (PyFloat_Check(p)) {
        // repr() is the shortest text that round-trips; "nan" and "inf" are
        // rejected later, exactly as for a Real holding that text.
        return QPDFObjectHandle::newReal(py::cast<std::string>(py::repr(value)));
    }
    if (PyUnicode_Check(p)) {
        Py_ssize_t size = 0;
        const char *utf8 = PyUnicode_AsUTF8AndSize(p, &size);
        if (!utf8) {
            PyErr_Clear();
            return std::nullopt;
        }
        return QPDFObjectHandle::newUnicodeString(std::string(utf8, size));
    }
    if (PyBytes_Check(p))
        return QPDFObjectHandle::newString(to_string(value));
    auto Decimal = get_decimal_type();
    if (py::isinstance(value, Decimal)) {
        // str() of a Decimal is exact, so as_decimal() gets back an equal
        // Decimal with every digit; "NaN" and "Infinity" are rejected later.
        return QPDFObjectHandle::newReal(py::cast<std::string>(py::str(value)));
    }
    return std::nullopt;
}

namespace {

// The answer for a native int or Decimal, without building the PDF scalar it
// stands for. These are what implicit mode gives for PDF numbers, so they are
// the common case. Exactly the result scalar_from_native() and *convert* would
// give: an int is returned as is when it fits a PDF Integer, and a Decimal is
// validated from its str() just as a Real holding that text would be, which
// str() reproduces digit for digit. nullopt defers to the general path, which
// also handles subclasses.
enum class NumberKind { integer, boolean, real_float, real_decimal };

} // namespace

template <NumberKind kind>
static std::optional<py::object> convert_native_number(
    py::handle value, py::handle default_, bool coerce)
{
    PyObject *p = value.ptr();
    if (PyLong_CheckExact(p)) {
        if constexpr (kind != NumberKind::integer) {
            return std::nullopt;
        } else {
            int overflow = 0;
            long long v = PyLong_AsLongLongAndOverflow(p, &overflow);
            if (v == -1 && PyErr_Occurred())
                throw py::python_error(); // LCOV_EXCL_LINE
            if (overflow)
                return py::borrow<py::object>(default_);
            return py::borrow<py::object>(value);
        }
    }
    if (Py_TYPE(p) != reinterpret_cast<PyTypeObject *>(get_decimal_type().ptr()))
        return std::nullopt;
    if constexpr (kind == NumberKind::integer || kind == NumberKind::boolean) {
        if (coerce)
            return std::nullopt;
        return py::borrow<py::object>(default_);
    } else {
        auto value_as_double =
            parse_double(trimmed(py::cast<std::string>(py::str(value))));
        if (!value_as_double)
            return py::borrow<py::object>(default_);
        if constexpr (kind == NumberKind::real_float)
            return py::cast(*value_as_double);
        else
            return py::borrow<py::object>(value);
    }
}

// Register pikepdf.as_int()-style module functions: the conversions of the
// Object.as_int(default) methods, applied to any Python value, so that a value
// read in implicit mode (a native int, bool or Decimal) and the same value
// read in explicit mode (an Object) give the same answer.
template <CoercingConversion convert, NumberKind kind>
static void def_typed_conversion(locked_module_ &m, char const *name)
{
    m.def(
        name,
        [](ObjectOrValue const &value,
            OpaqueObject const &default_,
            bool coerce) -> py::object {
            if (auto *object = value.pdf_object())
                return convert(*object, default_.handle(), coerce);
            if (auto result = convert_native_number<kind>(
                    value.handle(), default_.handle(), coerce))
                return *result;
            auto h = scalar_from_native(value.handle());
            if (!h)
                return default_.object();
            return convert(*h, default_.handle(), coerce);
        },
        py::arg("value").none(),
        py::arg("default").none() = py::none(),
        py::kw_only(),
        py::arg("coerce") = false);
}

using NativeCheck = bool (*)(py::handle);

static bool is_native_str(py::handle value)
{
    return PyUnicode_Check(value.ptr());
}
static bool is_native_bytes(py::handle value)
{
    return PyBytes_Check(value.ptr());
}
static bool is_nothing(py::handle)
{
    return false;
}

// As def_typed_conversion(), for conversions that take no coerce argument. A
// native value that passes *native* is already the result and is returned as
// is; any other native value gives default.
template <Conversion convert, NativeCheck native>
static void def_typed_conversion(locked_module_ &m, char const *name)
{
    m.def(
        name,
        [](ObjectOrValue const &value, OpaqueObject const &default_) -> py::object {
            if (auto *object = value.pdf_object())
                return convert(*object, default_.handle());
            if (native(value.handle()))
                return value.object();
            return default_.object();
        },
        py::arg("value").none(),
        py::arg("default").none() = py::none());
}

void init_typed_conversions(py::module_ &module)
{
    locked_module_ m(module);
    m.def(
        "unbox",
        [](ObjectOrValue const &value) -> py::object {
            if (!value.pdf_object())
                return value.object();
            auto &h = *value.pdf_object();
            switch (h.getTypeCode()) {
            case qpdf_object_type_e::ot_integer:
                return py::cast(h.getIntValue());
            case qpdf_object_type_e::ot_boolean:
                return py::cast(h.getBoolValue());
            case qpdf_object_type_e::ot_real:
                // As implicit mode converts it, even when its digits overflow
                // a double, which as_decimal() would refuse.
                return decimal_from_pdfobject(h);
            default:
                return value.object();
            }
        },
        py::arg("value").none());
    def_typed_conversion<int_or_default, NumberKind::integer>(m, "as_int");
    def_typed_conversion<bool_or_default, NumberKind::boolean>(m, "as_bool");
    def_typed_conversion<float_or_default, NumberKind::real_float>(m, "as_float");
    def_typed_conversion<decimal_or_default, NumberKind::real_decimal>(m, "as_decimal");
    def_typed_conversion<dict_or_default, is_nothing>(m, "as_dict");
    def_typed_conversion<list_or_default, is_nothing>(m, "as_list");
    def_typed_conversion<str_or_default, is_native_str>(m, "as_str");
    def_typed_conversion<bytes_or_default, is_native_bytes>(m, "as_bytes");
}

// Resolve a NamePath to the container that holds its last component, along
// with that component. The caller decides what to do with the component
// (set, delete, ...); *action* names the operation in the empty-path error.
static std::pair<QPDFObjectHandle, PathComponent> namepath_parent_and_last(
    QPDFObjectHandle &h, NamePath const &path, char const *action)
{
    if (path.empty()) {
        throw py::value_error(
            (std::string("Cannot ") + action + " empty NamePath").c_str());
    }
    return {traverse_namepath(h, path, true), path.components().back()};
}

static void set_at_namepath(
    QPDFObjectHandle &h, NamePath const &path, QPDFObjectHandle const &value)
{
    auto [parent, last] = namepath_parent_and_last(h, path, "assign to");
    ChildLockGuard parent_lock(h, parent);
    if (std::holds_alternative<std::string>(last)) {
        auto const &key = std::get<std::string>(last);
        object_set_key_locked(parent, key, value);
    } else {
        int index = std::get<int>(last);
        if (!parent.isArray()) {
            throw py::type_error("Cannot use integer index on non-Array");
        }
        int size = parent.getArrayNItems();
        if (index < 0)
            index += size;
        if (index < 0 || index >= size) {
            throw py::index_error("Index out of range");
        }
        auto old_value = parent.getArrayItem(index);
        auto adopted = adopt_into(live_owner(parent), value);
        parent.setArrayItem(static_cast<size_t>(index), adopted);
        if (!old_value.isSameObjectAs(adopted))
            disconnect_detached(parent, old_value);
    }
}

static std::pair<int, int> object_objgen(QPDFObjectHandle &h)
{
    auto objgen = h.getObjGen();
    return std::pair<int, int>(objgen.getObj(), objgen.getGen());
}

void init_object_methods(locked_class_<QPDFObjectHandle> &object)
{
    object
        .def("__getitem__", shallow([](QPDFObjectHandle &h, int index) {
            auto u_index = list_range_check(h, index);
            return adopt_item_on_read(
                h, static_cast<int>(u_index), h.getArrayItem(u_index));
        }))
        .def("__getitem__", shallow([](QPDFObjectHandle &h, QPDFObjectHandle &name) {
            return object_get_key_locked(h, name.getName());
        }))
        .def("__getitem__",
            [](QPDFObjectHandle &h, NamePath const &path) {
                if (path.empty()) {
                    return h; // Empty path returns self
                }
                return traverse_namepath(h, path);
            })
        .def("__getitem__",
            [](QPDFObjectHandle &h, py::slice slice) {
                ensure_array(h, "slice");
                auto [start, stop, step, slicelength] =
                    slice.compute(h.getArrayNItems());
                std::vector<QPDFObjectHandle> items;
                items.reserve(slicelength);
                Py_ssize_t idx = start;
                for (size_t i = 0; i < slicelength; ++i) {
                    items.push_back(adopt_item_on_read(h,
                        static_cast<int>(idx),
                        h.getArrayItem(static_cast<int>(idx))));
                    idx += step;
                }
                return QPDFObjectHandle::newArray(items);
            })
        .def("__getitem__",
            shallow(
                [](QPDFObjectHandle &h, OpaqueObject const &key) -> QPDFObjectHandle {
                    // A str or bytes key
                    std::string k = string_from_key(key.handle());
                    return object_get_key_locked(h, k);
                }))
        .def("__setitem__",
            shallow([](QPDFObjectHandle &h,
                        QPDFObjectHandle &name,
                        QPDFObjectHandle &value) {
                object_set_key_locked(h, name.getName(), value);
            }))
        .def("__setitem__",
            shallow([](QPDFObjectHandle &h,
                        QPDFObjectHandle &name,
                        EncodedObject const &value) {
                object_set_key_locked(h, name.getName(), value.get());
            }),
            py::arg("name"),
            py::arg("value").none())
        .def("copy",
            [](QPDFObjectHandle &h) {
                if (!h.isDictionary() && !h.isStream() && !h.isArray()) {
                    throw py::type_error(
                        (std::string(
                             "pikepdf.Object is not an Array, Dictionary or Stream: ") +
                            "cannot copy an object of type " + h.getTypeName())
                            .c_str());
                }
                return copy_object(h);
            })
        .def(
            "_emplace",
            // One locked call, so that another thread sees the object as it
            // was or as it ends up, even when it belongs to no Pdf.
            [](QPDFObjectHandle &h,
                QPDFObjectHandle &other,
                std::vector<std::string> const &retain) {
                if (live_owner(h) != live_owner(other))
                    throw py::type_error(
                        "Objects must have the same owner for emplace()");
                std::set<std::string> keep(retain.begin(), retain.end());
                auto keys_of = [](QPDFObjectHandle &o) {
                    return o.isStream() ? o.getDict().getKeys() : o.getKeys();
                };
                auto own_keys = keys_of(h);
                auto other_keys = keys_of(other);
                for (auto const &key : other_keys) {
                    if (!keep.contains(key))
                        object_set_key_locked(
                            h, key, object_get_key_locked(other, key));
                }
                for (auto const &key : own_keys) {
                    if (!other_keys.contains(key) && !keep.contains(key))
                        object_del_key_locked(h, key);
                }
            },
            py::arg("other"),
            py::arg("retain"))
        .def("update",
            [](QPDFObjectHandle &h, py::dict other) {
                // object_set_key handles the check if 'h' is a dictionary
                for (auto item : other) {
                    std::string key = py::cast<std::string>(py::str(item.first));
                    auto value = objecthandle_encode(item.second);
                    object_set_key_locked(h, key, value);
                }
            })
        .def("update",
            [](QPDFObjectHandle &h, QPDFObjectHandle &other) {
                if (other.isStream()) {
                    throw py::type_error("update(): cannot update from a Stream; use "
                                         ".update(other.stream_dict()) instead");
                }
                if (!other.isDictionary()) {
                    throw py::type_error("update() argument must be a dictionary");
                }
                // Efficient C++-to-C++ merge without Python overhead
                for (auto &[key, val] : other.ditems())
                    object_set_key_locked(h, key, val);
            })
        .def("__setitem__",
            [](QPDFObjectHandle &h, NamePath const &path, QPDFObjectHandle &value) {
                set_at_namepath(h, path, value);
            })
        .def("__setitem__",
            [](QPDFObjectHandle &h, NamePath const &path, EncodedObject const &value) {
                set_at_namepath(h, path, value.get());
            })
        .def("__delitem__",
            [](QPDFObjectHandle &h, NamePath const &path) {
                auto [parent, last] = namepath_parent_and_last(h, path, "delete");
                ChildLockGuard parent_lock(h, parent);
                if (std::holds_alternative<std::string>(last)) {
                    object_del_key_locked(parent, std::get<std::string>(last));
                } else {
                    auto u_index = list_range_check(parent, std::get<int>(last));
                    auto old_value = parent.getArrayItem(static_cast<int>(u_index));
                    parent.eraseItem(u_index);
                    disconnect_detached(parent, old_value);
                }
            })
        .def("__delitem__", shallow([](QPDFObjectHandle &h, int index) {
            auto u_index = list_range_check(h, index);
            auto old_value = h.getArrayItem(static_cast<int>(u_index));
            h.eraseItem(u_index);
            disconnect_detached(h, old_value);
        }))
        .def("__delitem__", shallow([](QPDFObjectHandle &h, QPDFObjectHandle &name) {
            object_del_key_locked(h, name.getName());
        }))
        .def("__delitem__",
            [](QPDFObjectHandle &h, py::slice slice) {
                ensure_array(h, "delete slice");
                auto [start, stop, step, slicelength] =
                    slice.compute(h.getArrayNItems());
                std::vector<int> indices;
                indices.reserve(slicelength);
                Py_ssize_t idx = start;
                for (size_t i = 0; i < slicelength; ++i) {
                    indices.push_back(static_cast<int>(idx));
                    idx += step;
                }
                // Delete from highest index to lowest so earlier indices
                // remain valid as items are erased.
                std::sort(indices.begin(), indices.end(), std::greater<int>());
                std::vector<QPDFObjectHandle> removed;
                removed.reserve(indices.size());
                for (int i : indices) {
                    removed.push_back(h.getArrayItem(i));
                    h.eraseItem(i);
                }
                for (auto &old_value : removed)
                    disconnect_detached(h, old_value);
            })
        .def("__delitem__", shallow([](QPDFObjectHandle &h, OpaqueObject const &key) {
            // A str or bytes key
            std::string k = string_from_key(key.handle());
            object_del_key_locked(h, k);
        }))
        .def("__getattr__", shallow([](QPDFObjectHandle &h, std::string const &name) {
            QPDFObjectHandle value;
            std::string key = "/" + name;
            try {
                value = object_get_key_locked(h, key);
            } catch (const py::builtin_exception &e) {
                if (e.type() == py::exception_type::key_error) {
                    if (std::isupper(name[0]))
                        throw py::attribute_error(e.what());
                    else
                        throw py::attribute_error(name.c_str());
                } else if (e.type() == py::exception_type::value_error) {
                    if (name == std::string("__name__"))
                        throw py::attribute_error(name.c_str());
                    throw; // LCOV_EXCL_LINE
                } else {
                    throw; // LCOV_EXCL_LINE
                }
            }
            return value;
        }))
        .def_prop_rw(
            "stream_dict",
            &QPDFObjectHandle::getDict,
            [](QPDFObjectHandle &h, QPDFObjectHandle &dict) {
                // Adopt the dictionary's children but not the dictionary
                // itself: qpdf labels a stream dictionary through
                // QPDF_Stream::setDictDescription, which only acts on a
                // dictionary that has no description of its own.
                refuse_mixed_owners(live_owner(h), dict);
                adopt_children_into(live_owner(h), dict);
                h.replaceDict(dict);
            },
            py::rv_policy::reference_internal)
        .def("__setattr__",
            // The value is converted for a Dictionary or a Stream, and passed
            // on as it is for any other object, so it cannot be an
            // EncodedObject. An Object is by far the usual value that
            // belongs to a Pdf, and that Pdf is locked.
            shallow([](QPDFObjectHandle &h,
                        std::string const &name,
                        ObjectOrValue const &pyvalue) {
                if (h.isDictionary() || (h.isStream() && name != "stream_dict")) {
                    // Map attribute assignment to setting dictionary key
                    std::string key = "/" + name;
                    auto value = pyvalue.pdf_object()
                                     ? *pyvalue.pdf_object()
                                     : objecthandle_encode(pyvalue.handle());
                    object_set_key_locked(h, key, value);
                    return;
                }

                // If we don't have a special rule, do object.__setattr__()
                py::object baseobj = py::module_::import_("builtins").attr("object");
                baseobj.attr("__setattr__")(
                    py::cast(h), py::str(name.c_str()), pyvalue.object());
            }),
            py::arg("name"),
            py::arg("value").none())
        .def("__delattr__", shallow([](QPDFObjectHandle &h, std::string const &name) {
            std::string key = "/" + name;
            object_del_key_locked(h, key);
        }))
        .def("__dir__",
            [](QPDFObjectHandle &h) {
                py::list result;
                py::object obj = py::cast(h);
                py::object class_keys =
                    obj.attr("__class__").attr("__dict__").attr("keys")();
                for (auto attr : class_keys) {
                    result.append(attr);
                }
                if (h.isDictionary() || h.isStream()) {
                    for (auto key_attr : h.getKeys()) {
                        std::string s = key_attr.substr(1);
                        if (!s.empty())
                            result.append(py::str(s.c_str()));
                    }
                }
                return result;
            })
        .def("get",
            shallow([](QPDFObjectHandle &h,
                        std::string const &key,
                        OpaqueObject const &default_) {
                QPDFObjectHandle value;
                try {
                    value = object_get_key_locked(h, key);
                } catch (const py::builtin_exception &) {
                    return default_.object();
                }
                return py::cast(value);
            }),
            py::arg("key"),
            py::arg("default") = py::none())
        .def("get",
            shallow([](QPDFObjectHandle &h,
                        QPDFObjectHandle &name,
                        OpaqueObject const &default_) {
                QPDFObjectHandle value;
                try {
                    value = object_get_key_locked(h, name.getName());
                } catch (const py::builtin_exception &) {
                    return default_.object();
                }
                return py::cast(value);
            }),
            py::arg("key"),
            py::arg("default") = py::none())
        .def(
            "get",
            [](QPDFObjectHandle &h,
                NamePath const &path,
                OpaqueObject const &default_) {
                if (path.empty()) {
                    return py::cast(h);
                }
                try {
                    return py::cast(traverse_namepath(h, path));
                } catch (const py::builtin_exception &) {
                    return default_.object();
                }
            },
            py::arg("path"),
            py::arg("default") = py::none())
        .def("get_raw",
            shallow([](QPDFObjectHandle &h,
                        std::string const &key,
                        OpaqueObject const &default_) {
                auto value = lookup_key(h, key);
                return value ? cast_raw(*value) : default_.object();
            }),
            py::arg("key"),
            py::arg("default") = py::none())
        .def("get_raw",
            shallow([](QPDFObjectHandle &h,
                        QPDFObjectHandle &name,
                        OpaqueObject const &default_) {
                auto value = lookup_key(h, name.getName());
                return value ? cast_raw(*value) : default_.object();
            }),
            py::arg("key"),
            py::arg("default") = py::none())
        .def(
            "get_raw",
            [](QPDFObjectHandle &h,
                NamePath const &path,
                OpaqueObject const &default_) {
                auto value = lookup_path(h, path);
                return value ? cast_raw(*value) : default_.object();
            },
            py::arg("path"),
            py::arg("default") = py::none())
        .def("keys", shallow([](QPDFObjectHandle &h) {
            std::set<std::string> keys =
                h.isStream() ? h.getDict().getKeys() : h.getKeys();
            py::set result;
            for (auto const &k : keys) {
                result.add(safe_decode(k));
            }
            return result;
        }))
        .def("__contains__",
            [](QPDFObjectHandle &h, NamePath const &path) {
                if (path.empty())
                    return true; // The object always contains itself
                try {
                    traverse_namepath(h, path);
                    return true;
                } catch (py::builtin_exception &e) {
                    auto type = e.type();
                    if (type == py::exception_type::key_error ||
                        type == py::exception_type::index_error ||
                        type == py::exception_type::type_error)
                        return false;
                    throw; // LCOV_EXCL_LINE
                }
            })
        .def("__contains__",
            [](QPDFObjectHandle &h, QPDFObjectHandle &key) {
                if (h.isArray()) {
                    return array_has_item(h, key);
                }
                if (!key.isName())
                    throw py::type_error("Dictionaries can only contain Names");
                return object_has_key(h, key.getName());
            })
        .def(
            "__contains__",
            // An Object is tested by the overload above. What reaches this
            // one is a str or bytes key of a Dictionary, or a native value
            // to look for in an Array, which is converted here so that a str
            // key is not converted to a String it has no use for.
            [](QPDFObjectHandle &h, OpaqueObject const &opaque_key) {
                py::handle key = opaque_key.handle();
                if (h.isArray()) {
                    if (py::isinstance<py::str>(key) ||
                        py::isinstance<py::bytes>(key)) {
                        throw py::type_error(
                            "Testing `str in pikepdf.Array` is not supported due to "
                            "ambiguity. Use `pikepdf.String('...') in pikepdf.Array`.");
                    }
                    return array_has_item(h, objecthandle_encode(key));
                }
                try {
                    return object_has_key(h, string_from_key(key));
                } catch (py::builtin_exception &e) {
                    if (e.type() == py::exception_type::type_error)
                        return false;
                    throw;
                }
            },
            py::arg("key").none())
        .def("as_list",
            [](QPDFObjectHandle &h) {
                if (!h.isArray())
                    raise_expected(h, "array");
                adopt_children_on_read(h, h);
                return py::cast(h.getArrayAsVector());
            })
        .def(
            "as_list",
            [](QPDFObjectHandle &h, OpaqueObject const &default_) {
                return list_or_default(h, default_.handle());
            },
            py::arg("default").none())
        .def("as_dict",
            [](QPDFObjectHandle &h) {
                if (!h.isDictionary())
                    raise_expected(h, "dictionary");
                adopt_children_on_read(h, h);
                return py::cast(h.getDictAsMap());
            })
        .def(
            "as_dict",
            [](QPDFObjectHandle &h, OpaqueObject const &default_) {
                return dict_or_default(h, default_.handle());
            },
            py::arg("default").none())
        .def(
            "as_int",
            [](QPDFObjectHandle &h, bool coerce) -> long long {
                auto value = try_as_int(h, coerce);
                if (!value)
                    raise_expected(h, "integer");
                return *value;
            },
            py::kw_only(),
            py::arg("coerce") = false)
        .def(
            "as_int",
            [](QPDFObjectHandle &h, OpaqueObject const &default_, bool coerce) {
                return int_or_default(h, default_.handle(), coerce);
            },
            py::arg("default").none(),
            py::kw_only(),
            py::arg("coerce") = false)
        .def(
            "as_bool",
            [](QPDFObjectHandle &h, bool coerce) -> bool {
                auto value = try_as_bool(h, coerce);
                if (!value)
                    raise_expected(h, "boolean");
                return *value;
            },
            py::kw_only(),
            py::arg("coerce") = false)
        .def(
            "as_bool",
            [](QPDFObjectHandle &h, OpaqueObject const &default_, bool coerce) {
                return bool_or_default(h, default_.handle(), coerce);
            },
            py::arg("default").none(),
            py::kw_only(),
            py::arg("coerce") = false)
        .def(
            "as_float",
            [](QPDFObjectHandle &h, bool coerce) -> double {
                auto value = try_as_double(h, coerce);
                if (!value)
                    raise_expected(h, "numeric");
                return *value;
            },
            py::kw_only(),
            py::arg("coerce") = false)
        .def(
            "as_float",
            [](QPDFObjectHandle &h, OpaqueObject const &default_, bool coerce) {
                return float_or_default(h, default_.handle(), coerce);
            },
            py::arg("default").none(),
            py::kw_only(),
            py::arg("coerce") = false)
        .def(
            "as_decimal",
            [](QPDFObjectHandle &h, bool coerce) -> py::object {
                auto value = try_as_decimal(h, coerce);
                if (!value)
                    raise_expected(h, "real");
                return *value;
            },
            py::kw_only(),
            py::arg("coerce") = false)
        .def(
            "as_decimal",
            [](QPDFObjectHandle &h, OpaqueObject const &default_, bool coerce) {
                return decimal_or_default(h, default_.handle(), coerce);
            },
            py::arg("default").none(),
            py::kw_only(),
            py::arg("coerce") = false)
        .def("as_str",
            [](QPDFObjectHandle &h) {
                if (!h.isString())
                    raise_expected(h, "string");
                return str_or_default(h, py::none());
            })
        .def(
            "as_str",
            [](QPDFObjectHandle &h, OpaqueObject const &default_) {
                return str_or_default(h, default_.handle());
            },
            py::arg("default").none())
        .def("as_bytes",
            [](QPDFObjectHandle &h) {
                if (!h.isString())
                    raise_expected(h, "string");
                return bytes_or_default(h, py::none());
            })
        .def(
            "as_bytes",
            [](QPDFObjectHandle &h, OpaqueObject const &default_) {
                return bytes_or_default(h, default_.handle());
            },
            py::arg("default").none())
        .def("_ipython_key_completions_",
            [](QPDFObjectHandle &h) -> py::object {
                if (!h.isDictionary() && !h.isStream())
                    return py::none();
                return py::cast(h).attr("keys")();
            })
        .def(
            "__iter__",
            [](QPDFObjectHandle h) -> py::object {
                if (h.isArray()) {
                    adopt_children_on_read(h, h);
                    auto vec = h.getArrayAsVector();
                    auto pyvec = py::cast(vec);
                    return pyvec.attr("__iter__")();
                } else if (h.isDictionary() || h.isStream()) {
                    if (h.isStream())
                        h = h.getDict();

                    // Manually build safe list to iterate over
                    auto keys = h.getKeys();
                    py::list result;
                    for (auto const &k : keys) {
                        result.append(safe_decode(k));
                    }
                    return result.attr("__iter__")();
                } else {
                    throw py::type_error("__iter__ not available on this type");
                }
            },
            py::rv_policy::reference_internal)
        .def(
            "items",
            [](QPDFObjectHandle h) {
                return pydict_from_object(h, "items").attr("items")();
            },
            py::rv_policy::reference_internal)
        .def(
            "values",
            [](QPDFObjectHandle h) {
                return pydict_from_object(h, "values").attr("values")();
            },
            py::rv_policy::reference_internal)
        .def("__str__",
            [](QPDFObjectHandle &h) -> py::str {
                std::string s;
                if (h.isName())
                    s = h.getName();
                else if (h.isOperator())
                    s = h.getOperatorValue();
                else if (h.isString())
                    s = h.getUTF8Value();
                else if (h.isInteger())
                    s = std::to_string(h.getIntValue());
                else if (h.isBool())
                    // Match str() of the Python bool this becomes in implicit mode
                    s = h.getBoolValue() ? "True" : "False";
                else if (h.isReal())
                    // The stored decimal string, trailing zeros and all, which is
                    // what str() of the equivalent Decimal produces
                    s = h.getRealValue();
                else
                    // Python's default __str__ calls __repr__
                    s = objecthandle_repr(h);
                return py::steal<py::str>(
                    PyUnicode_FromStringAndSize(s.data(), s.size()));
            })
        .def("__bytes__",
            [](QPDFObjectHandle &h) {
                if (h.isName()) {
                    auto v = h.getName();
                    return py::bytes(v.data(), v.size());
                }
                if (h.isStream()) {
                    auto buf = h.getStreamData();
                    // py::bytes will make a copy of the buffer, so releasing is fine
                    return py::bytes((const char *)buf->getBuffer(), buf->getSize());
                }
                if (h.isOperator()) {
                    auto v = h.getOperatorValue();
                    return py::bytes(v.data(), v.size());
                }
                auto v = h.getStringValue();
                return py::bytes(v.data(), v.size());
            })
        .def("__setitem__",
            shallow([](QPDFObjectHandle &h, int index, QPDFObjectHandle &value) {
                auto u_index = list_range_check(h, index);
                auto old_value = h.getArrayItem(static_cast<int>(u_index));
                auto adopted = adopt_into(live_owner(h), value);
                h.setArrayItem(u_index, adopted);
                if (!old_value.isSameObjectAs(adopted))
                    disconnect_detached(h, old_value);
            }))
        .def("__setitem__",
            shallow([](QPDFObjectHandle &h, int index, EncodedObject const &pyvalue) {
                auto u_index = list_range_check(h, index);
                auto const &value = pyvalue.get();
                auto old_value = h.getArrayItem(static_cast<int>(u_index));
                auto adopted = adopt_into(live_owner(h), value);
                h.setArrayItem(u_index, adopted);
                if (!old_value.isSameObjectAs(adopted))
                    disconnect_detached(h, old_value);
            }),
            py::arg("index"),
            py::arg("value").none())
        .def(
            "__setitem__",
            [](QPDFObjectHandle &h, py::slice slice, ObjectOrValue const &val) {
                ensure_array(h, "set slice");

                // Validate iterability and obtain an iterator. Typing the
                // value as any object (not py::iterable) lets us emit the
                // list-compatible message for non-iterables like int. If it
                // is an Array, its Pdf is locked along with this one.
                PyObject *iter_raw = PyObject_GetIter(val.handle().ptr());
                if (!iter_raw) {
                    PyErr_Clear();
                    throw py::type_error("can only assign an iterable");
                }
                py::object iterator = py::steal(iter_raw);

                auto [start, stop, step, slicelength] =
                    slice.compute(h.getArrayNItems());

                std::vector<QPDFObjectHandle> new_vals;
                PyObject *item;
                while ((item = PyIter_Next(iterator.ptr())) != nullptr) {
                    py::object o = py::steal(item);
                    new_vals.push_back(objecthandle_encode(o));
                }
                if (PyErr_Occurred())
                    throw py::python_error();
                for (auto const &value : new_vals)
                    refuse_mixed_owners(live_owner(h), value);

                std::vector<QPDFObjectHandle> replaced;
                if (step != 1) {
                    if (new_vals.size() != slicelength)
                        throw py::value_error(("attempt to assign sequence of size " +
                                               std::to_string(new_vals.size()) +
                                               " to extended slice of size " +
                                               std::to_string(slicelength))
                                .c_str());
                    Py_ssize_t idx = start;
                    for (size_t i = 0; i < new_vals.size(); ++i) {
                        replaced.push_back(h.getArrayItem(static_cast<int>(idx)));
                        h.setArrayItem(static_cast<int>(idx),
                            adopt_into(live_owner(h), new_vals[i]));
                        idx += step;
                    }
                } else {
                    for (size_t i = 0; i < slicelength; ++i) {
                        replaced.push_back(h.getArrayItem(static_cast<int>(start)));
                        h.eraseItem(static_cast<int>(start));
                    }
                    int insert_at = static_cast<int>(start);
                    for (auto const &obj : new_vals)
                        h.insertItem(insert_at++, adopt_into(live_owner(h), obj));
                }
                // Values pushed out of the array lose their claim on the
                // document, unless the same object was assigned back in.
                for (auto &old_value : replaced) {
                    bool reinserted = false;
                    for (auto const &obj : new_vals) {
                        if (old_value.isSameObjectAs(obj)) {
                            reinserted = true;
                            break;
                        }
                    }
                    if (!reinserted)
                        disconnect_detached(h, old_value);
                }
            },
            py::arg("slice"),
            py::arg("value"))
        .def("__setitem__",
            shallow([](QPDFObjectHandle &h,
                        OpaqueObject const &key,
                        EncodedObject const &value) {
                // A str or bytes key
                std::string k = string_from_key(key.handle());
                object_set_key_locked(h, k, value.get());
            }),
            py::arg("key"),
            py::arg("value").none())
        .def("wrap_in_array", [](QPDFObjectHandle &h) { return h.wrapInArray(); })
        .def("append",
            shallow([](QPDFObjectHandle &h, EncodedObject const &pyitem) {
                auto const &item = pyitem.get();
                return h.appendItem(adopt_into(live_owner(h), item));
            }),
            py::arg("pyitem").none())
        .def("extend",
            [](QPDFObjectHandle &h, py::iterable iter) {
                // Every item is checked before any is appended, so a value
                // from another Pdf leaves the array as it was.
                std::vector<QPDFObjectHandle> values;
                for (auto item : iter)
                    values.push_back(objecthandle_encode(item));
                for (auto const &value : values)
                    refuse_mixed_owners(live_owner(h), value);
                for (auto const &value : values)
                    h.appendItem(adopt_into(live_owner(h), value));
            })
        .def("clear",
            [](QPDFObjectHandle &h) {
                ensure_array(h, "clear");
                std::vector<QPDFObjectHandle> removed;
                for (int i = h.getArrayNItems() - 1; i >= 0; --i) {
                    removed.push_back(h.getArrayItem(i));
                    h.eraseItem(i);
                }
                for (auto &old_value : removed)
                    disconnect_detached(h, old_value);
            })
        .def("reverse",
            [](QPDFObjectHandle &h) {
                ensure_array(h, "reverse");
                int n = h.getArrayNItems();
                for (int i = 0; i < n / 2; ++i) {
                    auto left = h.getArrayItem(i);
                    auto right = h.getArrayItem(n - 1 - i);
                    h.setArrayItem(i, right);
                    h.setArrayItem(n - 1 - i, left);
                }
            })
        .def(
            "insert",
            [](QPDFObjectHandle &h, int index, EncodedObject const &value) {
                ensure_array(h, "insert");
                int nitems = h.getArrayNItems();
                if (index < 0)
                    index += nitems;
                if (index < 0)
                    index = 0;
                if (index > nitems)
                    index = nitems;
                auto const &item = value.get();
                h.insertItem(index, adopt_into(live_owner(h), item));
            },
            py::arg("index"),
            py::arg("value").none())
        .def(
            "pop",
            [](QPDFObjectHandle &h, int index) {
                ensure_array(h, "pop");
                auto u_index = list_range_check(h, index);
                auto item = h.getArrayItem(static_cast<int>(u_index));
                h.eraseItem(static_cast<int>(u_index));
                disconnect_detached(h, item);
                return item;
            },
            py::arg("index") = -1)
        .def(
            "remove",
            [](QPDFObjectHandle &h, EncodedObject const &value) {
                ensure_array(h, "remove");
                auto const &needle = value.get();
                int n = h.getArrayNItems();
                for (int i = 0; i < n; ++i) {
                    if (objecthandle_equal(h.getArrayItem(i), needle)) {
                        auto old_value = h.getArrayItem(i);
                        h.eraseItem(i);
                        disconnect_detached(h, old_value);
                        return;
                    }
                }
                throw py::value_error("item not in array");
            },
            py::arg("value"))
        .def(
            "index",
            [](QPDFObjectHandle &h, EncodedObject const &value) {
                ensure_array(h, "index");
                auto const &needle = value.get();
                int n = h.getArrayNItems();
                for (int i = 0; i < n; ++i) {
                    if (objecthandle_equal(h.getArrayItem(i), needle))
                        return i;
                }
                throw py::value_error("item not in array");
            },
            py::arg("value"))
        .def(
            "count",
            [](QPDFObjectHandle &h, EncodedObject const &value) {
                ensure_array(h, "count");
                auto const &needle = value.get();
                int count = 0;
                for (auto const &item : h.aitems()) {
                    if (objecthandle_equal(item, needle))
                        ++count;
                }
                return count;
            },
            py::arg("value"))
        .def_prop_ro("is_rectangle",
            &QPDFObjectHandle::isRectangle // LCOV_EXCL_LINE
            )
        .def(
            "get_stream_buffer",
            [](QPDFObjectHandle &h, qpdf_stream_decode_level_e decode_level) {
                return get_stream_data(h, decode_level);
            },
            py::arg("decode_level") = qpdf_dl_generalized)
        .def("get_raw_stream_buffer",
            [](QPDFObjectHandle &h) { return h.getRawStreamData(); })
        .def(
            "read_bytes",
            [](QPDFObjectHandle &h, qpdf_stream_decode_level_e decode_level) {
                auto buf = get_stream_data(h, decode_level);
                return py::bytes((const char *)buf->getBuffer(), buf->getSize());
            },
            py::arg("decode_level") = qpdf_dl_generalized)
        .def("read_raw_bytes",
            [](QPDFObjectHandle &h) {
                auto buf = h.getRawStreamData();
                // py::bytes will make a copy of the buffer, so releasing is fine
                return py::bytes((const char *)buf->getBuffer(), buf->getSize());
            })
        .def(
            "_write",
            [](QPDFObjectHandle &h,
                py::bytes data,
                EncodedObject const &filter,
                EncodedObject const &decode_parms) {
                std::string sdata = to_string(data);
                QPDFObjectHandle h_filter = filter.get();
                QPDFObjectHandle h_decode_parms = decode_parms.get();
                h.replaceStreamData(sdata, h_filter, h_decode_parms);
            },
            py::arg("data"),
            py::arg("filter").none(),
            py::arg("decode_parms").none())
        .def("_inline_image_raw_bytes",
            [](QPDFObjectHandle &h) {
                auto v = h.getInlineImageValue();
                return py::bytes(v.data(), v.size());
            })
        .def_prop_ro("_objgen", shallow(&object_objgen))
        .def_prop_ro("objgen", shallow(&object_objgen))
        .def_static(
            "parse",
            [](py::bytes stream, py::str description) {
                return QPDFObjectHandle::parse(
                    to_string(stream), py::cast<std::string>(description));
            },
            py::arg("stream"),
            py::arg("description") = "")
        .def("_parse_page_contents_grouped",
            [](QPDFObjectHandle &h, std::string const &whitelist) {
                OperandGrouper og(whitelist, h.getKey("/Resources"));
                h.parsePageContents(&og);
                return og.getInstructions();
            })
        .def_static("_parse_stream",
            [](QPDFObjectHandle &h, QPDFObjectHandle::ParserCallbacks *callbacks) {
                // Parsing reads the stream's data from the Pdf's input source,
                // and calls back into Python with that Pdf locked.
                QPDFObjectHandle::parseContentStream(h, callbacks);
            })
        .def_static("_parse_stream_grouped",
            [](QPDFObjectHandle &h, std::string const &whitelist) {
                // A content stream (e.g. a Form XObject) may carry its own
                // /Resources, used to resolve inline images' named colour spaces.
                QPDFObjectHandle resources;
                if (h.isStream())
                    resources = h.getDict().getKey("/Resources");
                OperandGrouper og(whitelist, resources);
                QPDFObjectHandle::parseContentStream(h, &og);
                // LCOV_EXCL_START - warning path depends on qpdf internals
                if (!og.getWarning().empty()) {
                    python_warning(og.getWarning().c_str());
                }
                // LCOV_EXCL_STOP
                return og.getInstructions();
            })
        .def(
            "_get_unique_resource_name",
            [](QPDFObjectHandle &h, std::string const &prefix, int min_suffix) {
                auto name = h.getUniqueResourceName(prefix, min_suffix);
                return std::pair(name, min_suffix);
            },
            py::arg("prefix") = "", // LCOV_EXCL_LINE
            py::arg("min_suffix") = 0)
        .def("_get_resource_names",
            [](QPDFObjectHandle &h) { return h.getResourceNames(); })
        .def(
            "unparse",
            [](QPDFObjectHandle &h, bool resolved) -> py::bytes {
                auto s = resolved ? h.unparseResolved() : h.unparse();
                return py::bytes(s.data(), s.size());
            },
            py::arg("resolved") = false)
        .def(
            "to_json",
            [](QPDFObjectHandle &h,
                bool dereference = false,
                int schema_version = 2) -> py::bytes {
                std::string result;
                Pl_String p("json", nullptr, result);
                h.writeJSON(schema_version, &p, dereference);
                return py::bytes(result.data(), result.size());
            },
            py::arg("dereference") = false,
            py::arg("schema_version") = 2); // end of QPDFObjectHandle bindings

    def_typed_getter<int_or_default>(object, "get_int");
    def_typed_getter<bool_or_default>(object, "get_bool");
    def_typed_getter<float_or_default>(object, "get_float");
    def_typed_getter<decimal_or_default>(object, "get_decimal");
    def_typed_getter<dict_or_default>(object, "get_dict");
    def_typed_getter<list_or_default>(object, "get_list");
    def_typed_getter<str_or_default>(object, "get_str");
    def_typed_getter<bytes_or_default>(object, "get_bytes");
}
