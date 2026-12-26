// SPDX-FileCopyrightText: 2026 James R. Barlow
// SPDX-License-Identifier: MPL-2.0

//! C ABI over the Rust libraries that pikepdf uses. The matching C++
//! declarations are in `src/core/jbig2.cpp`.

use std::panic::catch_unwind;
use std::slice;

use hayro_jbig2::{DecodeSettings, Globals, Page, PageBitmap};

/// A byte buffer owned by Rust. Release it with [`pikepdf_rust_buffer_free`].
#[repr(C)]
pub struct RustBuffer {
    data: *mut u8,
    len: usize,
}

impl From<Vec<u8>> for RustBuffer {
    fn from(bytes: Vec<u8>) -> Self {
        let bytes = Box::leak(bytes.into_boxed_slice());
        Self {
            data: bytes.as_mut_ptr(),
            len: bytes.len(),
        }
    }
}

/// Convert to the samples that a PDF `/JBIG2Decode` filter produces: 1 bit per
/// pixel, first pixel in the high bit, 0 for black, rows padded to a byte with
/// zeros.
fn pdf_samples(bitmap: &PageBitmap) -> Vec<u8> {
    let width = bitmap.width() as usize;
    let row_bytes = width.div_ceil(8);
    let last_mask = 0xFF_u8 << (row_bytes * 8 - width);
    let mut out = Vec::with_capacity(row_bytes * bitmap.height() as usize);
    for row in bitmap.rows() {
        out.extend(
            row.iter()
                .flat_map(|word| (!word).to_be_bytes())
                .take(row_bytes),
        );
        if let Some(last) = out.last_mut() {
            *last &= last_mask;
        }
    }
    out
}

fn decode(data: &[u8], globals: &[u8]) -> Result<Vec<u8>, String> {
    // The default settings are lenient: segments that cannot be decoded are left
    // out of the page. jbig2dec does the same.
    let settings = DecodeSettings::default();
    let globals = if globals.is_empty() {
        None
    } else {
        Some(Globals::new(globals, &settings).map_err(|e| format!("in globals: {e}"))?)
    };
    let bitmap = Page::new_embedded(data, globals.as_ref(), &settings)
        .and_then(|page| page.decode())
        .map_err(|e| e.to_string())?;
    Ok(pdf_samples(&bitmap))
}

/// Make a slice from a C pointer and length, where the pointer may be null if
/// the length is zero.
///
/// # Safety
///
/// If `len` is not zero, `data` must point to `len` bytes that stay valid and
/// unmodified for `'a`.
unsafe fn as_slice<'a>(data: *const u8, len: usize) -> &'a [u8] {
    if len == 0 {
        &[]
    } else {
        unsafe { slice::from_raw_parts(data, len) }
    }
}

/// Decode an embedded JBIG2 page. Returns true and sets `out` to the samples,
/// or returns false and sets `out` to an error message in UTF-8. Either way the
/// caller must free `out`.
///
/// # Safety
///
/// `data` and `globals` must point to as many bytes as their lengths say, and
/// may be null if the length is zero. `out` must be valid for writes.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn pikepdf_rust_jbig2_decode(
    data: *const u8,
    data_len: usize,
    globals: *const u8,
    globals_len: usize,
    out: *mut RustBuffer,
) -> bool {
    let (data, globals) = unsafe { (as_slice(data, data_len), as_slice(globals, globals_len)) };
    // A panic must not unwind into C++.
    let result = catch_unwind(|| decode(data, globals))
        .unwrap_or_else(|_| Err("internal error in the decoder".to_owned()));
    let (ok, bytes) = match result {
        Ok(samples) => (true, samples),
        Err(message) => (false, message.into_bytes()),
    };
    unsafe { out.write(bytes.into()) };
    ok
}

/// Free a buffer.
///
/// # Safety
///
/// `buffer` must come from this library and must not be used again.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn pikepdf_rust_buffer_free(buffer: RustBuffer) {
    drop(unsafe { Box::from_raw(std::ptr::slice_from_raw_parts_mut(buffer.data, buffer.len)) });
}
