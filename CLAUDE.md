# CLAUDE.md

pikepdf is a Python library for reading and writing PDF files, built on top of
[qpdf](https://github.com/qpdf/qpdf). It uses nanobind to create C++ bindings.

Read [CONTRIBUTING.md](CONTRIBUTING.md) first: it covers development setup,
building, testing, linting, and how to submit issues and pull requests,
including our expectations for AI-assisted contributions. Topic-specific rules
live in `.claude/rules/` and load when you work on matching files.

## Build and test

We use a uv-managed virtual environment. Never run `python` naked. Always use
`uv run python`, `uv pip`, `uv run pytest`.

If you change C++ code, see `.claude/rules/cpp.md` for how to rebuild and
verify the rebuild took effect.

## Architecture

1. **C++ layer** (`src/core/*.cpp`): nanobind bindings to libqpdf, compiled to
   `pikepdf._core`
2. **Python layer** (`src/pikepdf/`): high-level Pythonic API that wraps and
   extends `_core`

Prefer implementing features in Python unless qpdf provides them or it's a hot
path that could benefit from C++.

We support free-threaded Python and the stable ABI (abi3).

## The PDF specification

Obtain a copy of the PDF 2.0 reference manual (ISO 32000-2, available at no
cost from the PDF Association) and consult it when working on PDF features.
Before filing an issue or opening a PR that claims pikepdf mishandles a PDF,
confirm against the specification what the correct behavior is, and cite the
relevant section. Many PDFs in the wild are malformed; tolerating them may be
reasonable, but say so rather than claiming the spec requires it.

## Documentation and release notes

- Documentation is in `docs/`, with auto-generated API signatures.
- Release notes are in `docs/releasenotes/versionXX.md` where XX is the major
  version. Update them when a feature or fix is completed, following the
  existing structure.

## Git

- Don't commit planning docs (e.g. `docs/superpowers`) unless directed.
