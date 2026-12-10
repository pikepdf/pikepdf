---
paths:
  - "src/pikepdf/_core/**"
  - "src/core/**"
  - "tests/test_core_stubs.py"
---

# `_core` type stubs

`src/pikepdf/_core/` is a stub-only package containing type hints and API
documentation for functions implemented in C++. It is split to mirror the
translation units: `_core/_matrix.pyi` covers `src/core/matrix.cpp`, and so on.
`_core/__init__.pyi` re-exports everything and documents the layout.

Docstrings for C++ bindings go in these stubs, never in the C++ `.def(...)`
calls; `tests/test_core_stubs.py` enforces this. Keep the stubs in sync when
you change the bindings.
