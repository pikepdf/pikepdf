#!/bin/bash -eu
# SPDX-FileCopyrightText: 2024 ennamarie19
# SPDX-License-Identifier: MIT

# Run by OSS-Fuzz and CIFuzz inside the image defined at
# https://github.com/google/oss-fuzz/tree/master/projects/pikepdf
# CC, CXX, CFLAGS and CXXFLAGS are exported by the caller.

export QPDF_SOURCE_TREE="$SRC"/qpdf
export QPDF_BUILD_LIBDIR="$QPDF_SOURCE_TREE"/build/libqpdf

STUB=
if [ "$SANITIZER" = "address" ]; then
    STUB="$WORK"/asan_deque_stub.o
    $CC $CFLAGS -fPIC -c "$SRC"/pikepdf/fuzzing/asan_deque_stub.c -o "$STUB"
fi

# Build qpdf dependency
cd "$QPDF_SOURCE_TREE"
cmake -S . -B build \
    -DOSS_FUZZ=ON \
    -DBUILD_SHARED_LIBS=ON \
    -DCMAKE_BUILD_TYPE=Debug \
    -DCMAKE_SHARED_LINKER_FLAGS="$STUB"
cmake --build build --parallel --target libqpdf

# Build pikepdf. The image has no clang-scan-deps, which CMake needs to scan
# C++20 sources for modules. We don't use modules, so turn scanning off.
cd "$SRC"/pikepdf
pip3 install --verbose \
    -C cmake.define.CMAKE_CXX_SCAN_FOR_MODULES=OFF \
    -C cmake.define.CMAKE_MODULE_LINKER_FLAGS="$STUB" \
    -C cmake.define.PIKEPDF_LTO=OFF \
    -C cmake.define.PIKEPDF_RUST=OFF \
    .

# The number in the library's name changes with qpdf's major version
libqpdf=$(find "$QPDF_BUILD_LIBDIR" -regex '.*/libqpdf\.so\.[0-9]+')

# Build fuzzers in $OUT
for fuzzer in fuzzing/*_fuzzer.py; do
  compile_python_fuzzer "$fuzzer" \
      --add-binary="$libqpdf:." \
      --add-binary="/lib/x86_64-linux-gnu/libz.so.1:." \
      --add-binary="/lib/x86_64-linux-gnu/libjpeg.so.8:."
done
zip -q -j "$OUT"/pikepdf_fuzzer_seed_corpus.zip fuzzing/corpus/*
