// SPDX-FileCopyrightText: 2022 James R. Barlow
// SPDX-License-Identifier: MPL-2.0

#pragma once

// nanobind/nanobind.h includes Python.h, which must be included before any
// standard library headers because it defines feature-test macros (such as
// _POSIX_C_SOURCE and _XOPEN_SOURCE) that affect stdlib behavior.
// See: https://docs.python.org/3/c-api/intro.html#include-files
#include <nanobind/nanobind.h>
#include <nanobind/stl/bind_map.h>
#include <nanobind/stl/bind_vector.h>
#include <nanobind/stl/map.h>
#include <nanobind/stl/pair.h>
#include <nanobind/stl/set.h>
#include <nanobind/stl/shared_ptr.h>
#include <nanobind/stl/string.h>
#include <nanobind/stl/vector.h>

#include <exception>
#include <map>
#include <optional>
#include <string>
#include <vector>

#include <qpdf/Constants.h>
#include <qpdf/QPDF.hh>
#include <qpdf/QPDFObjectHandle.hh>
#include <qpdf/QPDFPageObjectHelper.hh>

#include "qpdf_lock.h"

using uint = unsigned int;

// Use 'py' as alias for nanobind to minimize diff across all binding files.
// Most nanobind types share names with pybind11 (py::object, py::str, etc.).
namespace py = nanobind;

// GC traversal slots for all nanobind-bound types. Enables Py_TPFLAGS_HAVE_GC
// so Python's cyclic GC can break type-level reference cycles (type -> method
// descriptors -> type) at shutdown. See nanobind refleaks docs.
// Constant initialization; nothing here can throw.
// NOLINTNEXTLINE(bugprone-throwing-static-initialization)
inline PyType_Slot pikepdf_gc_slots[] = {
    {Py_tp_traverse,
        (void *)+[](PyObject *self, visitproc visit, void *arg) -> int {
            Py_VISIT(Py_TYPE(self));
            return 0;
        }},
    {Py_tp_clear, (void *)+[](PyObject *) -> int { return 0; }},
    {0, nullptr}};

// From object_convert.cpp
py::object decimal_from_pdfobject(QPDFObjectHandle h);

// From pikepdf.cpp - forward declarations for type_caster.
// Resolution order: thread-local override > per-Pdf mode > global setting.
bool get_explicit_conversion_mode(QpdfEntry const *owner) noexcept;
bool get_explicit_conversion_mode() noexcept;

// Sentinel prefix that carries a JBIG2 decode failure across qpdf's C++ frames.
//
// A Python exception raised by the JBIG2 decoder cannot travel through libqpdf,
// which only understands std::exception. Pl_JBIG2 (jbig2-inl.h) therefore
// re-throws the failure as a std::runtime_error whose message begins with this
// prefix, and is_data_decoding_error() (pikepdf.cpp) matches the prefix so the
// exception translator turns it back into pikepdf.DataDecodingError. The same
// convention is what libqpdf itself uses for "Pl_Flate:", "Pl_DCT:", etc., so
// pikepdf's own pipeline reports errors the way qpdf's pipelines do.
//
// Both ends of this contract live in C++; nothing in the Python layer should
// match on the prefix.
inline constexpr const char *JBIG2_DECODE_ERROR_PREFIX = "Pl_JBIG2:";

// From pikepdf.cpp - the pikepdf.DataDecodingError class object (borrowed).
PyObject *get_data_decoding_error_type();
// decimal.Decimal, cached at module initialization.
py::handle get_decimal_type();

// Raise pikepdf.ForeignObjectError with the given message.
[[noreturn]] void throw_foreign_object_error(std::string const &msg);
// Raise pikepdf.DataDecodingError with the given message.
[[noreturn]] void throw_data_decoding_error(std::string const &msg);

// Carries a Python exception raised inside a qpdf pipeline back to the caller.
//
// When a stream's data is read from a file, libqpdf traps whatever a decode
// pipeline throws, records a warning and reports only that the stream is
// unfilterable. A Python exception raised by a pipeline pikepdf supplies (the
// JBIG2 decoder) would lose its type, message and traceback that way. Code
// that calls into libqpdf to decode a stream declares one of these on the
// stack; the pipeline hands its exception to record(), and once libqpdf has
// returned or thrown, the caller uses rethrow_if_captured() to raise the
// original.
//
// The exception is owned by the scope object, not by thread-local storage, so
// no Python reference outlives the call that produced it.
class PipelineErrorCapture {
public:
    PipelineErrorCapture() : previous_(active_) { active_ = this; }
    ~PipelineErrorCapture() { active_ = previous_; }

    PipelineErrorCapture(const PipelineErrorCapture &) = delete;
    PipelineErrorCapture &operator=(const PipelineErrorCapture &) = delete;

    // Keep a copy of e for the innermost active scope on this thread. Does
    // nothing if there is none. Must be called with the GIL held.
    static void record(const py::python_error &e)
    {
        if (active_ && !active_->error_)
            active_->error_.emplace(e);
    }

    void rethrow_if_captured()
    {
        if (!error_)
            return;
        py::python_error e(std::move(*error_));
        error_.reset();
        throw e;
    }

private:
    static inline thread_local PipelineErrorCapture *active_ = nullptr;
    PipelineErrorCapture *previous_;
    std::optional<py::python_error> error_;
};

namespace nanobind {
namespace detail {
template <>
struct type_caster<QPDFObjectHandle> : public type_caster_base<QPDFObjectHandle> {
    using base = type_caster_base<QPDFObjectHandle>;

    NB_INLINE bool from_python(
        handle src, uint8_t flags, cleanup_list *cleanup) noexcept
    {
        return base::from_python(src, flags, cleanup);
    }

    template <typename T>
    NB_INLINE static handle from_cpp(
        T &&value, rv_policy policy, cleanup_list *cleanup) noexcept
    {
        // A reference may point into a container, such as a std::vector or
        // std::map that nanobind's bind_vector and bind_map expose. Converting
        // can run Python code: allocating the result may run the garbage
        // collector and a finalizer, and waiting for a lock gives up the GIL.
        // That code may change the container and free the element. So when the
        // result is to be a copy anyway, copy the handle first, before anything
        // else runs, and convert the copy.
        if constexpr (!is_pointer_v<T>) {
            if (policy == rv_policy::automatic ||
                policy == rv_policy::automatic_reference || policy == rv_policy::copy ||
                policy == rv_policy::move) {
                QPDFObjectHandle copy(std::forward<T>(value));
                return convert(copy, rv_policy::move, cleanup);
            }
        }
        return convert(std::forward<T>(value), policy, cleanup);
    }

private:
    template <typename T>
    NB_INLINE static handle convert(
        T &&value, rv_policy policy, cleanup_list *cleanup) noexcept
    {
        QPDFObjectHandle *src;
        if constexpr (is_pointer_v<T>)
            src = (QPDFObjectHandle *)value;
        else
            src = (QPDFObjectHandle *)&value;

        if (!src)
            return handle(Py_None).inc_ref();

        // Adjust automatic policies to copy
        if (policy == rv_policy::automatic || policy == rv_policy::automatic_reference)
            policy = rv_policy::copy;

        // Lock the owning QPDF while resolving indirect objects during
        // type conversion. The lock is re-entrant so this is safe even
        // when the caller already holds the lock. This function cannot
        // throw, so it waits without the check for a deadlock; the binding
        // whose result this is has just held the same lock, with the check.
        // A binding that converts the children of a container that belongs
        // to no Pdf holds unowned_mutex() here, so the lock is taken as
        // AfterUnowned. Such bindings convert a copy of the children, never
        // while iterating the container itself.
        QpdfLockGuard qpdf_lock(
            src->getOwningQPDF(), QpdfLockGuard::AfterUnowned{}, std::nothrow);

        // In explicit conversion mode, return scalars as pikepdf.Object
        // so that Integer/Boolean/Real types are preserved.
        // In implicit mode (default), auto-convert to native Python types.
        if (!get_explicit_conversion_mode(qpdf_lock.entry())) {
            switch (src->getTypeCode()) {
            case qpdf_object_type_e::ot_null:
                return handle(Py_None).inc_ref();
            case qpdf_object_type_e::ot_integer:
                // Not py::int_, which throws if allocation fails; this
                // function is noexcept. A null result with the Python error
                // set is how a caster reports failure.
                return handle(PyLong_FromLongLong(src->getIntValue()));
            case qpdf_object_type_e::ot_boolean:
                return nanobind::bool_(src->getBoolValue()).release();
            case qpdf_object_type_e::ot_real:
                try {
                    return decimal_from_pdfobject(*src).release();
                } catch (...) {
                    return handle(); // noexcept: return null on failure
                }
            default:
                break;
            }
        } else {
            // Explicit mode: still convert null to None (no value in pikepdf.Null)
            if (src->getTypeCode() == qpdf_object_type_e::ot_null) {
                return handle(Py_None).inc_ref();
            }
        }
        return base::from_cpp(std::forward<T>(value), policy, cleanup);
    }
};

} // namespace detail
} // namespace nanobind

using ObjectList = std::vector<QPDFObjectHandle>;
NB_MAKE_OPAQUE(ObjectList);

using ObjectMap = std::map<std::string, QPDFObjectHandle>;
NB_MAKE_OPAQUE(ObjectMap);

// From qpdf.cpp
void init_qpdf(py::module_ &m);

// From object.cpp
size_t list_range_check(QPDFObjectHandle h, int index);
void init_object(py::module_ &m);

// From object_construct.cpp
void init_object_construct(py::module_ &m);

// From object_equality.cpp
bool objecthandle_equal(QPDFObjectHandle self, QPDFObjectHandle other);
bool pdfobject_equal_locked(QPDFObjectHandle a, QPDFObjectHandle b);

// From object_repr.cpp
std::string objecthandle_scalar_value(QPDFObjectHandle h, bool explicit_mode);
std::string objecthandle_pythonic_typename(QPDFObjectHandle h, bool explicit_mode);
std::string objecthandle_repr_typename_and_value(
    QPDFObjectHandle h, bool explicit_mode);
std::string objecthandle_repr(QPDFObjectHandle h);

// From object_convert.cpp
py::object decimal_from_pdfobject(QPDFObjectHandle h);
// Raises OverflowError if the value does not fit in a PDF integer.
long long pdf_integer_from_pylong(const py::handle handle);
QPDFObjectHandle objecthandle_encode(const py::handle handle);
bool pdfobject_try_encode(py::handle value, QPDFObjectHandle &out);
std::vector<QPDFObjectHandle> array_builder(const py::iterable iter);
std::map<std::string, QPDFObjectHandle> dict_builder(const py::dict dict);

// A binding parameter that accepts a pikepdf Object or any Python value that
// objecthandle_encode() can turn into one, and arrives already converted.
//
// Declaring a parameter as EncodedObject, where it used to be py::object and
// was converted inside the binding, moves the conversion into the argument's
// type caster. That matters for locking: the conversion may run arbitrary
// Python code, and now does so before the binding takes any lock; and the
// result is a qpdf object whose owner is known when the locks are taken.
//
// A value that cannot be converted is not a failed overload match: get()
// raises the error that the conversion raised, so the caller sees the same
// exception as before.
class EncodedObject {
public:
    EncodedObject() = default;
    explicit EncodedObject(QPDFObjectHandle h) : h_(std::move(h)) {}
    explicit EncodedObject(std::exception_ptr error) : error_(std::move(error)) {}

    QPDFObjectHandle const &get() const
    {
        if (error_)
            std::rethrow_exception(error_);
        return h_;
    }

    // False if the value has no PDF representation. For a comparison or a
    // membership test, which answer "no" for such a value where get() would
    // raise.
    bool ok() const { return !error_; }

    // The Pdf to lock (see lock_target()), or nullptr for an unconvertible
    // value
    QPDF *owner() const { return error_ ? nullptr : lock_target(h_); }

private:
    QPDFObjectHandle h_;
    std::exception_ptr error_;
};

// A binding parameter for a Python object that the binding does not treat as
// something a Pdf owns: a value handed back unchanged, such as the default of
// a get(), a Python file object, or a key that the body tells apart by type.
//
// A locked binding cannot declare py::object or py::handle, because the code
// that takes the locks could not tell what such a parameter refers to. Using
// OpaqueObject says that it does not need to. If the body does turn the
// object into a qpdf object of some Pdf, that Pdf is not locked: use
// EncodedObject or the object's own type instead.
//
// It borrows the argument, which the caller keeps alive for the call, so it
// costs nothing to pass and must not be kept after the binding returns.
class OpaqueObject {
public:
    OpaqueObject() = default;
    explicit OpaqueObject(py::handle handle) : handle_(handle) {}

    py::object object() const { return py::borrow<py::object>(handle_); }
    py::handle handle() const { return handle_; }
    bool is_none() const { return handle_.is_none(); }

private:
    py::handle handle_;
};

namespace nanobind {
namespace detail {
template <>
struct type_caster<OpaqueObject> {
    NB_TYPE_CASTER(OpaqueObject, const_name("object"))

    bool from_python(handle src, uint8_t, cleanup_list *) noexcept
    {
        value = OpaqueObject(src);
        return true;
    }
};

template <>
struct type_caster<EncodedObject> {
    NB_TYPE_CASTER(EncodedObject, const_name("object"))

    bool from_python(handle src, uint8_t, cleanup_list *) noexcept
    {
        try {
            value = EncodedObject(objecthandle_encode(src));
        } catch (...) {
            value = EncodedObject(std::current_exception());
        }
        return true;
    }
};
} // namespace detail
} // namespace nanobind

// From acroform.cpp
void init_acroform(py::module_ &m);
// From annotation.cpp
void init_annotation(py::module_ &m);
// From embeddedfiles.cpp
void init_embeddedfiles(py::module_ &m);
// From job.cpp
void init_jbig2(py::module_ &m);
void init_job(py::module_ &m);
// From logger.cpp
void init_logger(py::module_ &m);
std::shared_ptr<QPDFLogger> get_pikepdf_logger();
// From matrix.cpp
void init_matrix(py::module_ &m);
// From nametree.cpp
void init_nametree(py::module_ &m);
// From numbertree.cpp
void init_numbertree(py::module_ &m);
// From page.cpp
void init_page(py::module_ &m);
size_t page_index(QPDF &owner, QPDFObjectHandle page);
// From parsers.cpp
void init_parsers(py::module_ &m);
// From rectangle.cpp
void init_rectangle(py::module_ &m);
// From tokenfilter.cpp
void init_tokenfilter(py::module_ &m);
// From transcoding.cpp
void init_transcoding(py::module_ &m);

// pikepdf.cpp
uint get_decimal_precision();
bool get_mmap_default();

inline void python_warning(
    const char *msg, PyObject *category = PyExc_UserWarning, Py_ssize_t stacklevel = 1)
{
    // A warning filter may turn this warning into an exception, in which case
    // PyErr_WarnEx() returns -1 with the error indicator set. Ignoring that would
    // let the caller continue running with an exception pending.
    if (PyErr_WarnEx(category, msg, stacklevel) < 0)
        throw py::python_error();
}

inline void deprecation_warning(const char *msg)
{
    python_warning(msg, PyExc_DeprecationWarning);
}

// Helper: convert a py::bytes or py::str to std::string.
// Nanobind's std::string type_caster only accepts py::str, unlike pybind11
// which also accepts py::bytes. This helper handles both.
inline std::string to_string(py::handle src)
{
    if (py::isinstance<py::bytes>(src)) {
        py::bytes b = py::borrow<py::bytes>(src);
        return std::string(static_cast<const char *>(b.data()), b.size());
    }
    if (py::isinstance<py::str>(src)) {
        return py::cast<std::string>(src);
    }
    throw py::type_error("expected str or bytes");
}

// Support for recursion checks
class StackGuard {
public:
    StackGuard(const char *where)
    {
        if (Py_EnterRecursiveCall(where) != 0) {
            throw py::python_error();
        }
    }
    StackGuard(const StackGuard &) = delete;
    StackGuard &operator=(const StackGuard &) = delete;
    StackGuard(StackGuard &&) = delete;
    StackGuard &operator=(StackGuard &&) = delete;
    ~StackGuard() { Py_LeaveRecursiveCall(); }
};
