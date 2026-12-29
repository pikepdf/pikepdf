// SPDX-FileCopyrightText: 2026 James R. Barlow
// SPDX-License-Identifier: MIT

// OSS-Fuzz runs Python fuzzers against the AddressSanitizer runtime bundled in
// the atheris wheel, which is older than the clang that compiles our code. The
// newer libc++ reports the bounds of every std::deque to the sanitizer through
// the functions below, which the older runtime lacks, so libqpdf fails to load
// with "undefined symbol: __sanitizer_annotate_double_ended_contiguous_container".
//
// Define them to do nothing. All we lose is detection of accesses to the unused
// capacity of a std::deque. The runtime is preloaded, so if it has its own
// definitions they take precedence over these.
//
// See https://github.com/google/oss-fuzz/issues/12839

__attribute__((weak)) void __sanitizer_annotate_double_ended_contiguous_container(
    const void *storage_beg,
    const void *storage_end,
    const void *old_container_beg,
    const void *old_container_end,
    const void *new_container_beg,
    const void *new_container_end)
{
}

__attribute__((weak)) int __sanitizer_verify_double_ended_contiguous_container(
    const void *storage_beg,
    const void *container_beg,
    const void *container_end,
    const void *storage_end)
{
    return 1; // consistent
}
