// SPDX-FileCopyrightText: 2026 James R. Barlow
// SPDX-License-Identifier: MPL-2.0

// Bindings for the built-in JBIG2 decoder, which is written in Rust. See
// src/rust/src/lib.rs. jbig2-inl.h connects JBIG2 decoders to qpdf.

#include "pikepdf.h"

#ifdef PIKEPDF_HAVE_RUST

#    include <cstddef>
#    include <cstdint>
#    include <string>

extern "C" {
struct PikepdfRustBuffer {
    uint8_t *data;
    size_t len;
};

bool pikepdf_rust_jbig2_decode(const uint8_t *data,
    size_t data_len,
    const uint8_t *globals,
    size_t globals_len,
    PikepdfRustBuffer *out) noexcept;
void pikepdf_rust_buffer_free(PikepdfRustBuffer buffer) noexcept;
}

namespace {

class RustBufferOwner {
public:
    explicit RustBufferOwner(PikepdfRustBuffer buffer) : buffer_(buffer) {}
    ~RustBufferOwner() { pikepdf_rust_buffer_free(buffer_); }
    RustBufferOwner(const RustBufferOwner &) = delete;
    RustBufferOwner &operator=(const RustBufferOwner &) = delete;
    RustBufferOwner(RustBufferOwner &&) = delete;
    RustBufferOwner &operator=(RustBufferOwner &&) = delete;

    const char *data() const { return reinterpret_cast<const char *>(buffer_.data); }
    size_t size() const { return buffer_.len; }

private:
    PikepdfRustBuffer buffer_;
};

py::bytes jbig2_decode(py::bytes data, py::bytes globals)
{
    PikepdfRustBuffer out{};
    bool ok = false;
    {
        // bytes are immutable, and our arguments hold references to them
        py::gil_scoped_release release;
        ok = pikepdf_rust_jbig2_decode(static_cast<const uint8_t *>(data.data()),
            data.size(),
            static_cast<const uint8_t *>(globals.data()),
            globals.size(),
            &out);
    }
    RustBufferOwner result(out);
    if (!ok) {
        std::string msg = "failed to decode JBIG2 image data: ";
        msg.append(result.data(), result.size());
        PyErr_SetString(get_data_decoding_error_type(), msg.c_str());
        throw py::python_error();
    }
    return py::bytes(result.data(), result.size());
}

} // namespace

#else

namespace {

py::bytes jbig2_decode(py::bytes, py::bytes)
{
    PyErr_SetString(
        PyExc_NotImplementedError, "pikepdf was built without its JBIG2 decoder");
    throw py::python_error();
}

} // namespace

#endif

void init_jbig2(py::module_ &m)
{
    m.def("_jbig2_builtin_available", []() {
#ifdef PIKEPDF_HAVE_RUST
        return true;
#else
        return false;
#endif
    });
    m.def("_jbig2_builtin_decode",
        &jbig2_decode,
        py::arg("jbig2"),
        py::arg("jbig2_globals"));
}
