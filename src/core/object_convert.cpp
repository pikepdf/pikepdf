// SPDX-FileCopyrightText: 2022 James R. Barlow
// SPDX-License-Identifier: MPL-2.0

/*
 * Convert Python types <-> QPDFObjectHandle types
 */

#include "pikepdf.h"

#include <cmath>
#include <map>
#include <vector>

#include <qpdf/Constants.h>
#include <qpdf/DLL.h>
#include <qpdf/QPDF.hh>
#include <qpdf/QPDFExc.hh>
#include <qpdf/QPDFObjGen.hh>
#include <qpdf/QPDFObjectHandle.hh>
#include <qpdf/QPDFWriter.hh>
#include <qpdf/Types.h>

// NOLINTNEXTLINE(misc-no-recursion): bounded by StackGuard
std::map<std::string, QPDFObjectHandle> dict_builder(const py::dict dict)
{
    StackGuard sg(" dict_builder");
    std::map<std::string, QPDFObjectHandle> result;

    for (const auto &item : dict) {
        result.emplace(to_string(item.first), objecthandle_encode(item.second));
    }
    return result;
}

// NOLINTNEXTLINE(misc-no-recursion): bounded by StackGuard
std::vector<QPDFObjectHandle> array_builder(const py::iterable iter)
{
    StackGuard sg(" array_builder");
    std::vector<QPDFObjectHandle> result;

    // If it's a list/tuple, pre-allocate memory
    if (py::isinstance<py::list>(iter) || py::isinstance<py::tuple>(iter)) {
        result.reserve(py::len(iter));
    }

    for (const auto &item : iter) {
        result.emplace_back(objecthandle_encode(item));
    }
    return result;
}

namespace {

class DecimalPrecision {
public:
    DecimalPrecision(uint calc_precision)
    {
        decimal_context = py::module_::import_("decimal").attr("getcontext")();
        saved_precision = py::cast<uint>(decimal_context.attr("prec"));
        decimal_context.attr("prec") = calc_precision;
    }
    ~DecimalPrecision()
    {
        // Restoring the precision calls back into Python, which can throw. This
        // guard is destroyed while unwinding from conversion errors (e.g. a
        // Decimal NaN/Infinity), so a thrown exception must not escape the
        // destructor and call std::terminate. error_scope preserves any in-flight
        // Python error across the restore. (Same hazard as the input source
        // destructors, issue #732.)
        try {
            py::error_scope save_in_flight_error;
            decimal_context.attr("prec") = saved_precision;
        } catch (...) {
            // A destructor must never let an exception escape.
        }
    }
    DecimalPrecision(const DecimalPrecision &other) = delete;
    DecimalPrecision(DecimalPrecision &&other) = delete;
    DecimalPrecision &operator=(const DecimalPrecision &other) = delete;
    DecimalPrecision &operator=(DecimalPrecision &&other) = delete;

private:
    py::object decimal_context;
    uint saved_precision;
};

} // namespace

long long pdf_integer_from_pylong(const py::handle handle)
{
    int overflow = 0;
    long long value = PyLong_AsLongLongAndOverflow(handle.ptr(), &overflow);
    if (overflow != 0) {
        PyErr_SetString(
            PyExc_OverflowError, "value is out of range for a 64-bit PDF integer");
        throw py::python_error();
    }
    if (value == -1 && PyErr_Occurred())
        throw py::python_error();
    return value;
}

// NOLINTNEXTLINE(misc-no-recursion): bounded by StackGuard in the builders
QPDFObjectHandle objecthandle_encode(const py::handle handle)
{
    if (handle.is_none())
        return QPDFObjectHandle::newNull();

    if (py::isinstance<QPDFObjectHandle>(handle)) {
        return py::cast<QPDFObjectHandle>(handle);
    }

    auto *type_ptr = Py_TYPE(handle.ptr());

    if (type_ptr == &PyUnicode_Type) {
        Py_ssize_t size;
        const char *ptr = PyUnicode_AsUTF8AndSize(handle.ptr(), &size);

        if (!ptr) {
            throw py::python_error();
        }
        return QPDFObjectHandle::newUnicodeString(std::string(ptr, size));
    }
    if (type_ptr == &PyLong_Type) {
        return QPDFObjectHandle::newInteger(pdf_integer_from_pylong(handle));
    }
    if (type_ptr == &PyBool_Type) {
        return QPDFObjectHandle::newBool(py::cast<bool>(handle));
    }
    if (type_ptr == &PyFloat_Type) {
        double val = py::cast<double>(handle);
        if (!std::isfinite(val))
            throw py::value_error("Can't convert NaN or Infinity to PDF real number");
        return QPDFObjectHandle::newReal(val);
    }
    if (type_ptr == &PyBytes_Type) {
        Py_ssize_t size;
        char *ptr;
        if (PyBytes_AsStringAndSize(handle.ptr(), &ptr, &size) != 0) {
            throw py::python_error();
        }
        return QPDFObjectHandle::newString(std::string(ptr, size));
    }

    if (py::isinstance<QPDFObjectHelper>(handle)) {
        throw py::type_error("Can't convert ObjectHelper implicitly. Use .obj");
    }
    if (py::isinstance<QPDFObjectHandle::Rectangle>(handle)) {
        return QPDFObjectHandle::newFromRectangle(
            py::cast<QPDFObjectHandle::Rectangle>(handle));
    }

    auto Decimal = get_decimal_type();
    if (py::isinstance(handle, Decimal)) {
        DecimalPrecision dp(get_decimal_precision());
        auto rounded = py::steal<py::object>(PyNumber_Positive(handle.ptr()));
        if (!py::cast<bool>(rounded.attr("is_finite")()))
            throw py::value_error("Can't convert NaN or Infinity to PDF real number");

        auto as_decimal_string = py::cast<std::string>(py::str(rounded));
        if (as_decimal_string.find_first_of("Ee") != std::string::npos) {
            return QPDFObjectHandle::newReal(
                py::cast<double>(rounded.attr("__float__")()));
        }
        return QPDFObjectHandle::newReal(as_decimal_string);
    }

    // Containers (recursive calls)
    if (py::hasattr(handle, "__iter__")) {
        if (py::hasattr(handle, "keys")) {
            return QPDFObjectHandle::newDictionary(
                dict_builder(py::cast<py::dict>(handle)));
        }
        if (PySequence_Check(handle.ptr())) {
            return QPDFObjectHandle::newArray(
                array_builder(py::cast<py::iterable>(handle)));
        }
    }

    throw std::runtime_error(std::string("don't know how to encode value ") +
                             py::cast<std::string>(py::repr(handle)));
}

py::object decimal_from_pdfobject(QPDFObjectHandle h)
{
    auto Decimal = get_decimal_type();

    if (h.getTypeCode() == qpdf_object_type_e::ot_integer) {
        auto value = h.getIntValue();
        return Decimal(py::cast(value));
    } else if (h.getTypeCode() == qpdf_object_type_e::ot_real) {
        auto value = h.getRealValue();
        return Decimal(py::cast(value));
    } else if (h.getTypeCode() == qpdf_object_type_e::ot_boolean) {
        auto value = h.getBoolValue();
        return Decimal(py::cast(value));
    }
    throw py::type_error("object has no Decimal() representation");
}

// Encode a Python value to a PDF object, returning false if it has no PDF
// representation. Used by the read-only operations (__eq__, __contains__,
// count), which must report "not equal"/"not found" for a foreign value rather
// than raise, the same way list.__contains__ does.
bool pdfobject_try_encode(py::handle value, QPDFObjectHandle &out)
{
    try {
        out = objecthandle_encode(value);
        return true;
    } catch (const std::exception &) {
        // objecthandle_encode() raises py::python_error for a failed Python
        // call and std::runtime_error for a type it cannot represent; both
        // derive from std::exception and neither leaves the Python error
        // indicator set.
        return false;
    }
}
