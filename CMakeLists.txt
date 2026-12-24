# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

cmake_minimum_required(VERSION 3.15...3.30)
project(pikepdf LANGUAGES CXX)

find_package(Python 3.11
    REQUIRED COMPONENTS Interpreter Development.Module
    OPTIONAL_COMPONENTS Development.SABIModule)

# Detect nanobind: either from pip install or find_package
execute_process(
    COMMAND "${Python_EXECUTABLE}" -m nanobind --cmake_dir
    OUTPUT_STRIP_TRAILING_WHITESPACE OUTPUT_VARIABLE nanobind_ROOT)
find_package(nanobind CONFIG REQUIRED)

# -- Collect sources --
file(GLOB PIKEPDF_SOURCES src/core/*.cpp)

# -- Optional: local qpdf source tree --
set(EXTRA_INCLUDES "")
set(EXTRA_LIBDIRS "")

if(DEFINED ENV{QPDF_SOURCE_TREE} OR EXISTS "${CMAKE_SOURCE_DIR}/../qpdf")
    if(DEFINED ENV{QPDF_SOURCE_TREE})
        set(QPDF_SOURCE_TREE "$ENV{QPDF_SOURCE_TREE}")
    else()
        get_filename_component(QPDF_SOURCE_TREE "${CMAKE_SOURCE_DIR}/../qpdf" ABSOLUTE)
        message(STATUS "Using local qpdf source tree at '${QPDF_SOURCE_TREE}'")
    endif()

    list(APPEND EXTRA_INCLUDES "${QPDF_SOURCE_TREE}/include")

    if(DEFINED ENV{QPDF_BUILD_LIBDIR})
        list(APPEND EXTRA_LIBDIRS "$ENV{QPDF_BUILD_LIBDIR}")
    else()
        list(APPEND EXTRA_LIBDIRS "${QPDF_SOURCE_TREE}/build/libqpdf")
    endif()
endif()

# -- Platform shims for finding qpdf --
if(NOT QPDF_SOURCE_TREE)
    if(CMAKE_SYSTEM_NAME STREQUAL "FreeBSD" OR CMAKE_SYSTEM_NAME STREQUAL "OpenBSD")
        list(APPEND EXTRA_INCLUDES "/usr/local/include")
    elseif(APPLE AND CMAKE_SYSTEM_PROCESSOR STREQUAL "arm64")
        foreach(prefix /opt/homebrew /opt/local)
            if(EXISTS "${prefix}/include")
                list(APPEND EXTRA_INCLUDES "${prefix}/include")
            endif()
            if(EXISTS "${prefix}/lib")
                list(APPEND EXTRA_LIBDIRS "${prefix}/lib")
            endif()
        endforeach()
    endif()
endif()

# -- Build the extension module --
# NB_DOMAIN scopes nanobind's leak warnings to pikepdf's own extension so they
# don't commingle with any other nanobind modules loaded in the same interpreter.
# STABLE_ABI is gated on SKBUILD_SABI_COMPONENT, which scikit-build-core sets
# only when an abi3 build is actually possible. The abi3 floor is configured
# via wheel.py-api in pyproject.toml; we target cp314+ because nanobind's
# stable-ABI metaclass setup violates Python's HAVE_VECTORCALL / tp_call
# invariant on 3.12 and 3.13 (nanobind issue #1286).
set(_pikepdf_nb_flags "")
if(SKBUILD_SABI_COMPONENT)
    list(APPEND _pikepdf_nb_flags STABLE_ABI)
endif()

# Link-time optimization, in Release builds only. It makes _core about 14%
# smaller and a little faster. A toolchain that cannot do it, such as a linker
# without the LTO plugin, gets an ordinary build. Coverage builds turn it off,
# since inlining across files blurs line coverage.
option(PIKEPDF_LTO "Use link-time optimization in Release builds" ON)
set(_pikepdf_lto_supported OFF)
if(PIKEPDF_LTO)
    include(CheckIPOSupported)
    check_ipo_supported(RESULT _pikepdf_lto_supported OUTPUT _pikepdf_lto_error
        LANGUAGES CXX)
    if(_pikepdf_lto_supported)
        list(APPEND _pikepdf_nb_flags LTO)
    else()
        message(STATUS "Link-time optimization not available: ${_pikepdf_lto_error}")
    endif()
endif()

# -- Rust: the built-in JBIG2 decoder --
# src/rust is built by cargo as a static library and linked into _core. Without
# it pikepdf still works, but decodes JBIG2 images by running jbig2dec, which
# users must install themselves.
set(PIKEPDF_RUST "AUTO" CACHE STRING
    "Build the parts written in Rust: ON, OFF, or AUTO to skip them if Rust is missing or too old")
set_property(CACHE PIKEPDF_RUST PROPERTY STRINGS AUTO ON OFF)
set(_pikepdf_rust_dir "${CMAKE_SOURCE_DIR}/src/rust")
set(_pikepdf_have_rust OFF)

if(PIKEPDF_RUST)
    set(_pikepdf_rust_problem "")
    file(STRINGS "${_pikepdf_rust_dir}/Cargo.toml" _pikepdf_rust_min REGEX "^rust-version")
    string(REGEX REPLACE ".*\"(.*)\".*" "\\1" _pikepdf_rust_min "${_pikepdf_rust_min}")

    # rustup installs here, and may not have been added to PATH
    set(_pikepdf_rust_hints "$ENV{CARGO_HOME}/bin" "$ENV{HOME}/.cargo/bin"
        "$ENV{USERPROFILE}/.cargo/bin")
    find_program(CARGO_EXECUTABLE cargo HINTS ${_pikepdf_rust_hints})
    find_program(RUSTC_EXECUTABLE rustc HINTS ${_pikepdf_rust_hints})
    if(NOT CARGO_EXECUTABLE OR NOT RUSTC_EXECUTABLE)
        set(_pikepdf_rust_problem "cargo and rustc were not found")
    else()
        execute_process(
            COMMAND "${RUSTC_EXECUTABLE}" -vV
            WORKING_DIRECTORY "${_pikepdf_rust_dir}"
            OUTPUT_VARIABLE _pikepdf_rustc_info ERROR_VARIABLE _pikepdf_rustc_error)
        if(_pikepdf_rustc_info MATCHES "release: ([0-9.]+)")
            set(_pikepdf_rust_version "${CMAKE_MATCH_1}")
            if(_pikepdf_rust_version VERSION_LESS _pikepdf_rust_min)
                set(_pikepdf_rust_problem
                    "Rust ${_pikepdf_rust_version} is older than ${_pikepdf_rust_min}")
            elseif(PIKEPDF_RUST STREQUAL "AUTO" AND _pikepdf_rustc_info MATCHES "host: [^\r\n]*android")
                set(_pikepdf_rust_problem "it has not been tested on Android")
            endif()
        else()
            set(_pikepdf_rust_problem "rustc does not work: ${_pikepdf_rustc_error}")
        endif()
    endif()

    # Get the dependencies now, so that AUTO can still do without them
    if(NOT _pikepdf_rust_problem)
        execute_process(
            COMMAND "${CARGO_EXECUTABLE}" fetch --locked
            WORKING_DIRECTORY "${_pikepdf_rust_dir}"
            RESULT_VARIABLE _pikepdf_cargo_result ERROR_VARIABLE _pikepdf_cargo_error)
        if(NOT _pikepdf_cargo_result EQUAL 0)
            set(_pikepdf_rust_problem
                "cargo could not fetch the dependencies: ${_pikepdf_cargo_error}")
        endif()
    endif()

    if(NOT _pikepdf_rust_problem)
        set(_pikepdf_have_rust ON)
    elseif(PIKEPDF_RUST STREQUAL "AUTO")
        message(WARNING
            "Building without the built-in JBIG2 decoder: ${_pikepdf_rust_problem}. "
            "pikepdf will need jbig2dec to decode JBIG2 images. To include the "
            "decoder, install Rust ${_pikepdf_rust_min} or newer.")
    else()
        message(FATAL_ERROR "PIKEPDF_RUST is ${PIKEPDF_RUST}, but ${_pikepdf_rust_problem}")
    endif()
endif()

nanobind_add_module(_core
    NB_DOMAIN pikepdf
    FREE_THREADED
    ${_pikepdf_nb_flags}
    ${PIKEPDF_SOURCES}
)

target_compile_features(_core PRIVATE cxx_std_20)

# A one-definition rule violation: two classes or functions with external
# linkage and the same name, defined differently in two source files. The
# linker keeps one copy of their inline members and every file uses it.
# Whether that crashes depends on what the compiler inlined, so it can pass
# every test on one platform and crash on another. Of the compilers we use,
# only GCC's link-time optimizer reports it, as a warning. CI turns that
# warning into an error, which source builds must not do: a newer GCC could
# warn about something new and break an install.
option(PIKEPDF_ODR_CHECK
    "Fail the build on a one-definition rule violation (needs GCC)" OFF)
if(PIKEPDF_ODR_CHECK)
    if(NOT CMAKE_CXX_COMPILER_ID STREQUAL "GNU")
        message(FATAL_ERROR "PIKEPDF_ODR_CHECK requires GCC")
    endif()
    if(NOT _pikepdf_lto_supported)
        message(FATAL_ERROR "PIKEPDF_ODR_CHECK requires link-time optimization")
    endif()
    # Whatever the build type, not only the Release builds that LTO covers
    set_target_properties(_core PROPERTIES INTERPROCEDURAL_OPTIMIZATION ON)
    target_link_options(_core PRIVATE -Werror=odr -Werror=lto-type-mismatch)
endif()

target_include_directories(_core PRIVATE
    ${EXTRA_INCLUDES}
)

target_link_directories(_core PRIVATE
    ${EXTRA_LIBDIRS}
)

target_link_libraries(_core PRIVATE qpdf)

if(_pikepdf_have_rust)
    # Normally cargo builds for rustc's host. Cargo's own environment variable
    # selects another target when cross-compiling.
    string(REGEX MATCH "host: ([^\r\n]+)" _ "${_pikepdf_rustc_info}")
    set(_pikepdf_rust_target "${CMAKE_MATCH_1}")
    set(_pikepdf_cargo_dir "${CMAKE_BINARY_DIR}/cargo")
    set(_pikepdf_rust_lib_dir "${_pikepdf_cargo_dir}/release")
    if(DEFINED ENV{CARGO_BUILD_TARGET})
        set(_pikepdf_rust_target "$ENV{CARGO_BUILD_TARGET}")
        set(_pikepdf_rust_lib_dir "${_pikepdf_cargo_dir}/${_pikepdf_rust_target}/release")
    endif()

    set(_pikepdf_cargo_env "RUSTC=${RUSTC_EXECUTABLE}")
    if(_pikepdf_rust_target MATCHES "musl")
        # By default Rust puts a copy of musl itself in static libraries
        list(APPEND _pikepdf_cargo_env
            "RUSTFLAGS=$ENV{RUSTFLAGS} -C target-feature=-crt-static")
    endif()

    set(_pikepdf_rust_lib "${_pikepdf_rust_lib_dir}/${CMAKE_STATIC_LIBRARY_PREFIX}pikepdf_rust${CMAKE_STATIC_LIBRARY_SUFFIX}")
    # Always run cargo, which knows whether there is anything to do
    add_custom_target(pikepdf_rust_build
        COMMAND "${CMAKE_COMMAND}" -E env ${_pikepdf_cargo_env}
            "${CARGO_EXECUTABLE}" build --release --locked --lib
            --target-dir "${_pikepdf_cargo_dir}"
        WORKING_DIRECTORY "${_pikepdf_rust_dir}"
        BYPRODUCTS "${_pikepdf_rust_lib}"
        COMMENT "Building the Rust library"
        VERBATIM)
    add_library(pikepdf_rust STATIC IMPORTED)
    set_target_properties(pikepdf_rust PROPERTIES IMPORTED_LOCATION "${_pikepdf_rust_lib}")
    add_dependencies(pikepdf_rust pikepdf_rust_build)
    add_dependencies(_core pikepdf_rust_build)

    # What Rust's standard library needs, from
    # rustc --print native-static-libs --crate-type staticlib
    if(WIN32)
        set(_pikepdf_rust_system_libs kernel32 ntdll userenv ws2_32 dbghelp synchronization)
    elseif(APPLE)
        set(_pikepdf_rust_system_libs "")
    else()
        find_package(Threads REQUIRED)
        set(_pikepdf_rust_system_libs Threads::Threads ${CMAKE_DL_LIBS} m)
        if(NOT CMAKE_SYSTEM_NAME MATCHES "BSD")
            list(APPEND _pikepdf_rust_system_libs gcc_s)
        endif()
    endif()
    target_link_libraries(_core PRIVATE pikepdf_rust ${_pikepdf_rust_system_libs})
    target_compile_definitions(_core PRIVATE PIKEPDF_HAVE_RUST)
    if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
        # Keep the library's symbols out of the module's symbol table
        target_link_options(_core PRIVATE "LINKER:--exclude-libs,libpikepdf_rust.a")
    endif()
endif()

# -- Android: link libpython explicitly --
# Android's loader resolves an extension module's symbols only against the
# libraries the module itself depends on, never against the libpython already
# loaded into the process (PEP 738). nanobind links libpython only on Windows,
# so do it here. We ask the interpreter rather than CMake which platform this
# is: it is the interpreter's loader that matters, and a CMake running on the
# device (Termux) may describe the system as Linux. sys.getandroidapilevel
# covers Python older than 3.13, where sys.platform is still "linux".
execute_process(
    COMMAND "${Python_EXECUTABLE}" -c
        "import sys; print(int(sys.platform == 'android' or hasattr(sys, 'getandroidapilevel')))"
    OUTPUT_STRIP_TRAILING_WHITESPACE OUTPUT_VARIABLE _pikepdf_python_is_android)
if(_pikepdf_python_is_android STREQUAL "1")
    set(_pikepdf_link_libpython_default ON)
else()
    set(_pikepdf_link_libpython_default OFF)
endif()
option(PIKEPDF_LINK_LIBPYTHON
    "Link the extension module against libpython (required on Android)"
    ${_pikepdf_link_libpython_default})

if(PIKEPDF_LINK_LIBPYTHON)
    execute_process(
        COMMAND "${Python_EXECUTABLE}" -c
            "import sysconfig; print(sysconfig.get_config_var('LIBDIR') or '', sysconfig.get_config_var('LDLIBRARY') or '', sep=';')"
        OUTPUT_STRIP_TRAILING_WHITESPACE OUTPUT_VARIABLE _pikepdf_libpython)
    list(GET _pikepdf_libpython 0 _pikepdf_libpython_dir)
    list(GET _pikepdf_libpython 1 _pikepdf_libpython_name)
    set(_pikepdf_libpython_path "${_pikepdf_libpython_dir}/${_pikepdf_libpython_name}")
    if(NOT _pikepdf_libpython_name MATCHES "\\.so$"
            OR NOT EXISTS "${_pikepdf_libpython_path}")
        message(FATAL_ERROR
            "PIKEPDF_LINK_LIBPYTHON is set, but ${Python_EXECUTABLE} does not "
            "report a shared libpython (found '${_pikepdf_libpython_path}').")
    endif()
    message(STATUS "Linking pikepdf._core against ${_pikepdf_libpython_path}")
    target_link_libraries(_core PRIVATE "${_pikepdf_libpython_path}")
endif()

# -- RPATH for local qpdf builds --
if(EXTRA_LIBDIRS AND NOT WIN32)
    set_target_properties(_core PROPERTIES
        BUILD_RPATH "${EXTRA_LIBDIRS}"
        INSTALL_RPATH "${EXTRA_LIBDIRS}"
    )
endif()

# -- Compile definitions --
if(DEFINED ENV{QPDF_FUTURE})
    target_compile_definitions(_core PRIVATE QPDF_FUTURE=True)
endif()

# Suppress GCC note about C++17 ABI change for std::pair
if(NOT WIN32)
    target_compile_options(_core PRIVATE -Wno-psabi)
endif()

# -- Install --
install(TARGETS _core LIBRARY DESTINATION pikepdf)
