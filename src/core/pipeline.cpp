// SPDX-FileCopyrightText: 2022 James R. Barlow
// SPDX-License-Identifier: MPL-2.0

#include "pipeline.h"
#include "pikepdf.h"
#include "utils.h"

#include <qpdf/Constants.h>
#include <qpdf/DLL.h>
#include <qpdf/Pipeline.hh>
#include <qpdf/QPDF.hh>
#include <qpdf/QPDFExc.hh>
#include <qpdf/QUtil.hh>
#include <qpdf/Types.h>

#include <algorithm>
#include <cerrno>
#include <climits>
#include <exception>

#ifdef _WIN32
#    include <io.h>
#else
#    include <unistd.h>
#endif

void Pl_PythonOutput::write(const unsigned char *buf, size_t len)
{
    py::gil_scoped_acquire gil;
    py::ssize_t so_far = 0;
    while (len > 0) {
        auto view_buffer = py::steal<py::object>(py::handle(PyMemoryView_FromMemory(
            const_cast<char *>(reinterpret_cast<const char *>(buf)), len, PyBUF_READ)));
        py::object result = stream_.attr("write")(view_buffer);
        try {
            so_far = py::cast<py::ssize_t>(result);
        } catch (const py::cast_error &) {
            throw py::type_error("Unexpected return type of write()");
        }
        if (so_far <= 0) {
            QUtil::throw_system_error(identifier);
        } else {
            auto diff = len - so_far;
            if (diff > len)
                throw py::value_error("Wrote more bytes than requested");
            buf += so_far;
            len -= so_far;
        }
    }
}

// qpdf may finish an output pipeline from a destructor while a write error
// unwinds, as QPDFWriter does when it computes a deterministic ID. A second
// error thrown there would call std::terminate. The error already propagating
// reports the failure, so flushing is best-effort in that case.
static bool unwinding()
{
    return std::uncaught_exceptions() > 0;
}

void Pl_PythonOutput::finish()
{
    py::gil_scoped_acquire gil;
    if (unwinding()) {
        py::error_scope scope;
        try {
            stream_.attr("flush")();
        } catch (...) {
        }
        return;
    }
    stream_.attr("flush")();
}

void Pl_FdOutput::write(const unsigned char *buf, size_t len)
{
    if (buffer.size() + len > buffer_size) {
        flush_buffer();
        if (len >= buffer_size) {
            write_fully(buf, len);
            return;
        }
    }
    buffer.insert(buffer.end(), buf, buf + len);
}

void Pl_FdOutput::finish()
{
    if (unwinding()) {
        try {
            flush_buffer();
        } catch (...) {
        }
        return;
    }
    flush_buffer();
}

void Pl_FdOutput::flush_buffer()
{
    if (buffer.empty())
        return;
    write_fully(buffer.data(), buffer.size());
    buffer.clear();
}

void Pl_FdOutput::write_fully(const unsigned char *buf, size_t len)
{
    while (len > 0) {
        // A single write accepts a limited length: Windows takes an int, and
        // macOS fails with EINVAL rather than writing short when given more
        // than INT_MAX.
        auto chunk = std::min<size_t>(len, INT_MAX);
#ifdef _WIN32
        auto written = ::_write(fd_, buf, static_cast<unsigned int>(chunk));
#else
        auto written = ::write(fd_, buf, chunk);
#endif
        if (written < 0) {
            if (errno == EINTR)
                continue;
            QUtil::throw_system_error(identifier);
        }
        if (written == 0) {
            errno = EIO;
            QUtil::throw_system_error(identifier);
        }
        buf += written;
        len -= static_cast<size_t>(written);
    }
}
