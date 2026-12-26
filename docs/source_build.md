---
myst:
  substitutions:
    msvc_zip: qpdf-{{ qpdf_version }}-bin-msvc64.zip
---

(source-build)=

# Building from source

If you are a developer and you want to build from source, follow these steps.

## Requirements

pikepdf requires:

- a C++20 compliant compiler
- [nanobind](https://github.com/wjakob/nanobind) 2.5.0 or higher (fetched
  automatically by the build system)
- libqpdf {{ qpdf_min_version }} or higher from the
  [qpdf](https://qpdf.org) project.

Optional, but recommended:

- [Rust](https://rustup.rs) 1.92 or higher, including `cargo`, for the built-in
  JBIG2 decoder. Without it, pikepdf needs the external program jbig2dec to
  decode JBIG2 images. See {ref}`source-build-rust`.

pikepdf uses [uv](https://docs.astral.sh/uv/) as its package manager. The
commands below use `uv`; install it first if you haven't already. (Plain `pip`
also works, but a recent version is required — see the note in
[CONTRIBUTING.md](https://github.com/pikepdf/pikepdf/blob/main/CONTRIBUTING.md)
about older pip silently reusing stale editable builds.)

On Linux the library and headers for libqpdf must be installed because pikepdf
compiles code against it and links to it.

Check [Repology for qpdf](https://repology.org/project/qpdf/badges) to
see if a recent version of qpdf is available for your platform. Otherwise you
must
[build qpdf from source](https://github.com/qpdf/qpdf?tab=readme-ov-file#building-from-source-distribution-on-unixlinux).
(Consider using the binary wheels, which bundle the required version of
libqpdf.)

:::{note}
pikepdf should be built with the same compiler and linker as libqpdf; to be
precise both **must** use the same C++ ABI. On some platforms, the build may
not pick the correct compiler so one may need to set environment variables
`CC` and `CXX` to redirect it. If the wrong compiler is selected,
`import pikepdf._core` will throw an `ImportError` about a missing
symbol.
:::

(source-build-rust)=

## Rust and the JBIG2 decoder

pikepdf can decode JBIG2 images, which are common in scanned documents, in two
ways:

- The **built-in decoder**, based on
  [hayro-jbig2](https://github.com/LaurenzV/hayro), is written in Rust and
  linked into pikepdf. It is recommended, and the binary wheels include it. It
  needs Rust 1.92 or higher to build, and nothing extra at run time.
- The **legacy decoder** runs the external program
  [jbig2dec](https://github.com/ArtifexSoftware/jbig2dec), version 0.15 or
  higher, which must be installed separately. It needs nothing extra to build.

Everything else in pikepdf works the same without either one.

By default, the build includes the built-in decoder if it can. If it finds no
Rust, or one that is too old, or cannot download the Rust packages it needs from
[crates.io](https://crates.io), it prints a CMake warning and leaves the decoder
out. `pip` and `uv` normally hide that warning. To find out whether an installed
pikepdf has the built-in decoder:

```bash
python -c "from pikepdf.jbig2 import BuiltinJBIG2Decoder as D; print(D().available())"
```

To get an error instead of a pikepdf without the decoder, set the CMake option
`PIKEPDF_RUST` to `ON`:

```bash
uv pip install -C cmake.define.PIKEPDF_RUST=ON .
```

(source-build-jbig2-distributions)=

### For distribution maintainers

We suggest setting `PIKEPDF_RUST` explicitly, so that what the package contains
does not depend on what the build machine has installed.

| `PIKEPDF_RUST` | Result |
| --- | --- |
| `AUTO` (default) | Includes the built-in decoder if possible, and otherwise warns and leaves it out. Always leaves it out on Android, where it has not been tested. |
| `ON` | Includes the built-in decoder, or fails the build. |
| `OFF` | Leaves the built-in decoder out. Does not look for Rust or use the network. |

Any build frontend can set it with `-C cmake.define.PIKEPDF_RUST=ON`, as above.
The environment variable `SKBUILD_CMAKE_DEFINE=PIKEPDF_RUST=ON` does the same;
separate several definitions with semicolons.

**To ship the built-in decoder**, set `PIKEPDF_RUST=ON` and add Rust 1.92 or
higher and cargo to the build dependencies. The package no longer needs to
depend on jbig2dec. The Rust code is linked statically, so the package contains
hayro-jbig2, hayro-ccitt and parts of the Rust standard library; their licenses
are in `third-party-licenses/hayro.txt` and `third-party-licenses/rust-std.txt`.

**To keep using jbig2dec**, set `PIKEPDF_RUST=OFF` and have the package depend
on or recommend jbig2dec 0.15 or higher, as before. Tests that need a decoder
that is not present are skipped.

The choice is made when pikepdf is built. A pikepdf that has the built-in
decoder does not try jbig2dec when an image fails to decode, but an application
can still select jbig2dec:

```python
import pikepdf.jbig2

pikepdf.jbig2.set_decoder(pikepdf.jbig2.JBIG2Decoder())
```

#### Building without network access

The build runs `cargo fetch --locked` and `cargo build --locked` in `src/rust`.
The exact versions of the Rust packages are in `src/rust/Cargo.lock`, and are
not flexible, because hayro-jbig2 changes its API in minor releases. There are
two ways to provide the packages in advance:

- Vendor them. In `src/rust`, run:

  ```bash
  mkdir -p .cargo
  cargo vendor --locked vendor > .cargo/config.toml
  ```

  Then ship the `vendor` and `.cargo` directories with the source. The
  configuration can instead go in `$CARGO_HOME/config.toml`, in which case it
  must give the absolute path of `vendor`.

- Run `cargo fetch --locked` in `src/rust` while there is network access, and
  build with the same `CARGO_HOME`.

#### Selecting the Rust toolchain

The build looks for `cargo` and `rustc` in `$CARGO_HOME/bin`, `~/.cargo/bin` and
`PATH`. These settings change what it uses:

| Setting | Kind | Purpose |
| --- | --- | --- |
| `CARGO_EXECUTABLE`, `RUSTC_EXECUTABLE` | CMake variables | Full paths of `cargo` and `rustc`, for a toolchain in another location or with a versioned name. Set both. Use these rather than the environment variable `RUSTC`, which does not select the compiler for the build. |
| `CARGO_HOME` | Environment | Where cargo keeps its configuration and downloaded packages. |
| `CARGO_BUILD_TARGET` | Environment | The Rust target triple, when cross-compiling. |
| `RUSTFLAGS` | Environment | Extra flags for `rustc`, such as a distribution's hardening flags. For musl targets the build adds `-C target-feature=-crt-static`. |

For example, to use a versioned toolchain:

```bash
python -m build --wheel \
    -C cmake.define.PIKEPDF_RUST=ON \
    -C cmake.define.CARGO_EXECUTABLE=/usr/bin/cargo-1.92 \
    -C cmake.define.RUSTC_EXECUTABLE=/usr/bin/rustc-1.92
```

## {fa}`linux` {fa}`apple` GCC or Clang, linking to system libraries

To link to system libraries (the ones installed by your package manager, such
`apt`, `brew` or `dnf`:

- Clone the pikepdf repository
- Install libjpeg, zlib and libqpdf on your platform, including headers
- If desired, create and activate a virtual environment with `uv venv`
- Run `uv pip install .`

## {fa}`linux` {fa}`apple` GCC or Clang and linking to user libraries

pikepdf's build will check the following locations, in the order given here, for
qpdf's headers and libraries (both of which are required for a build):
1. the paths specified by environment variables `QPDF_SOURCE_TREE` and
   `QPDF_BUILD_LIBDIR`
1. a folder named `qpdf` that is installed parallel to `pikepdf`, e.g. if pikepdf is
   located in `$HOME/src/pikepdf`, then we check `$HOME/src/qpdf` for qpdf
1. the system default's location for these resources

If you wish to link pikepdf against a different version of the qpdf (say,
because pikepdf requires a newer version than your operating system has),
then you might do something like:

- Install the development headers for libjpeg and zlib (e.g. `apt install libjpeg-dev`)

- Build qpdf from source and run `cmake --install` to install it to `/usr/local`

- Clone the pikepdf repository

- From the pikepdf directory, run

  > ```bash
  > env CXXFLAGS=-I/usr/local/include/libqpdf LDFLAGS=-L/usr/local/lib  \
  >     uv pip install .
  > ```

### {fa}`windows` On Windows (requires Visual Studio 2015)

pikepdf requires a C++20 compliant compiler.
See our continuous integration build script in `.appveyor.yml`
for detailed and current instructions. Or use the wheels which save this pain.

These instructions require the precompiled binary `qpdf.dll`. See the qpdf
documentation if you also need to build this DLL from source. Both should be
built with the same compiler. You may not mix and match MinGW and Visual C++
for example.

Running a regular `uv pip install` command will detect the
version of the compiler used to build Python and attempt to build the
extension with it. We must force the use of Visual Studio 2015.

- Clone this repository.

- In a command prompt, run:

  > ```bat
  > %VS140COMNTOOLS%\..\..\VC\vcvarsall.bat" x64
  > set DISTUTILS_USE_SDK=1
  > set MSSdk=1
  > ```

- Download {{ msvc_zip }} from the [qpdf releases page](https://github.com/qpdf/qpdf/releases).

- Extract `bin\*.dll` (all the DLLs, both qpdf's and the Microsoft Visual C++
  Runtime library) from the zip file above, and copy it to the `src/pikepdf`
  folder in the repository.

- Run `uv pip install .` in the root directory of the repository.

:::{note}
The user compiling `pikepdf` to must have registry editing rights on the
machine to be able to run the `vcvarsall.bat` script.
:::

## {fa}`linux` {fa}`apple` Building against a qpdf source tree

Follow these steps to build pikepdf against a different version of qpdf, rather than
the one provided with your operating system. This may be useful if you need a more
recent version of qpdf than your operating system package manager provides, and you
do not want to use Python wheels.

```bash
# Build libqpdf from source
cd $QPDF_SOURCE_TREE
cmake -S . -B build -DCMAKE_BUILD_TYPE=RelWithDebInfo -DBUILD_SHARED_LIBS=ON
cmake --build build --parallel --target libqpdf
QPDF_BUILD_LIBDIR=$PWD/build/libqpdf

# Create a fresh virtual environment
cd $PIKEPDF_SOURCE_TREE
uv venv
source .venv/bin/activate

# Build pikepdf from source
env QPDF_SOURCE_TREE=$QPDF_SOURCE_TREE QPDF_BUILD_LIBDIR=$QPDF_BUILD_LIBDIR \
    uv pip install -e .
```

Note that the Python wheels for pikepdf currently compile their own version of
qpdf and several of its dependencies to ensure the wheels have the latest version.
You can also refer to the GitHub Actions YAML files for build steps.

## {fa}`windows` Building against a qpdf source tree

Using Visual Studio C++:

- `winget install git.git`
- `winget install python.python.3.12`
- `winget install  Microsoft.VisualStudio.2022.BuildTools`
- `winget install kitware.cmake`

Download qpdf external libs and unpack in place.

```powershell
wget https://github.com/qpdf/external-libs/releases/download/release-$version/qpdf-external-libs-bin.zip -Outfile libs.zip
expand-archive -path libs.zip -destinationpath .
```

Download qpdf and build from source using:

```powershell
cd $qpdf
cmake -S . -B build
cmake --build build --config Release
```

Switch to pikepdf source folder. Set up environment variables and build/install:

```powershell
cd $pikepdf
$env:INCLUDE = "$qpdf\include"
$env:LIB = "$qpdf\build\libqpdf\Release\"
cp $LIB\libqpdfXX.dll src\pikepdf  # Help Python loader find libqpdf.dll
uv venv
.venv\scripts\activate
uv pip install -e .
```

## Building the documentation

Documentation is generated using Sphinx and you are currently reading it. To
regenerate it:

```bash
uv pip install -e .
uv pip install --group docs
cd docs
make html
```
