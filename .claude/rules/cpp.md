---
paths:
  - "src/core/**"
  - "CMakeLists.txt"
---

# C++ bindings

## Rebuilding

After changing C++ code, run `uv run make build` to recompile, then **verify
the rebuild took effect** before testing (e.g. check that a new symbol/method
is actually present on the compiled class). Do NOT use bare `pip install -e .`:
the venv ships an old pip that does not reliably recompile the
scikit-build-core editable extension — it reuses a stale build and silently
drops your C++ changes, so tests run against the previous binary. `uv pip`
(and `uv run make build`, which calls it) builds correctly every time.

## Style

- Headers with `-inl.h` suffix contain complete implementations (not split
  .h/.cpp)
- snake_case for variables/methods, CamelCase for classes (closer to nanobind
  than qpdf style)
- Private and protected data members get a trailing underscore (`count_`), and
  are never written `this->count`. Don't write `this->` for method calls
  either. Public data members of struct-like classes, which other code reads as
  `obj.field`, have no underscore. A prek hook rejects `this->`
- Prefer RAII, avoid naked pointers, use STL
- Use `#pragma once` for header guards
- `py::` is our name for the nanobind namespace.

## Targets

- We support free-threading and abi3, so use limited-API-safe Python APIs.
- For free-threading, global variables in C++ need atomic declarations such as
  `constinit std::atomic<T>` and accessor functions.

## Recursion

PDF objects, and objects built in Python one level at a time, can nest
arbitrarily deep. Bound every recursive function with a `StackGuard` (which
raises `RecursionError`) or a depth limit. clang-tidy's `misc-no-recursion`
flags each one; mark it `NOLINTNEXTLINE(misc-no-recursion)` and name the bound.

## Docstrings

Docstrings for C++ bindings go in the `src/pikepdf/_core/*.pyi` stubs, never in
the C++ `.def(...)` calls; `tests/test_core_stubs.py` enforces this. See
`.claude/rules/core-stubs.md`.
