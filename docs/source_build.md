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
- [Rust](https://rustup.rs) 1.92 or higher, including `cargo`, for the built-in
  JBIG2 decoder. This is optional: see {ref}`below <source-build-rust>`.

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

pikepdf's built-in decoder for JBIG2 images is written in Rust. If the build
finds no Rust, or one that is too old, or cannot download the Rust packages it
needs from [crates.io](https://crates.io), it leaves the decoder out. pikepdf
then decodes JBIG2 images by running
[jbig2dec](https://github.com/ArtifexSoftware/jbig2dec), if that is installed.

The CMake option `PIKEPDF_RUST` controls this. `AUTO`, the default, behaves as
above. `ON` makes the build fail if the decoder cannot be included, and `OFF`
always leaves it out. For example:

```bash
uv pip install -C cmake.define.PIKEPDF_RUST=ON .
```

To build without network access, run `cargo fetch --locked` in `src/rust`
beforehand, or configure cargo to use
[vendored sources](https://doc.rust-lang.org/cargo/commands/cargo-vendor.html).

To find out whether an installed pikepdf has the decoder:

```bash
python -c "from pikepdf.jbig2 import BuiltinJBIG2Decoder as D; print(D().available())"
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
