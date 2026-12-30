---
paths:
  - "tests/**"
---

# Tests

## Licensing

Test code and new test resources are CC0-1.0, not MPL-2.0 like the library.
Start each new test file with:

```python
# SPDX-FileCopyrightText: <year> <author>
# SPDX-License-Identifier: CC0-1.0
```

Prefer to generate a test file when the test runs over adding one to
`tests/resources/`. A resource that already has a license keeps it; record its
author, license and source in `REUSE.toml`. Check with `uvx reuse lint`. See
"Licensing" in `CONTRIBUTING.md`.

## Conversion modes

Where pikepdf cannot make implicit and explicit conversion mode behave the
same, test both: parametrize over `pikepdf.implicit_conversion` and
`pikepdf.explicit_conversion`, or write a pair of tests, and assert each
mode's behavior. Where the modes are meant to be equivalent, a test that runs
in both modes and compares the results is the cheapest way to keep them so.

Every test in a `test_pdfa*` module already runs under
`explicit_conversion()` (autouse fixture in `tests/conftest.py`);
`test_pdfa_explicit.py` covers the entry points from implicit mode.

## Leaks and shutdown

nanobind's shutdown leak report is off by default. `tests/test_import_leaks.py`
turns it on with `PIKEPDF_NANOBIND_LEAK_WARNINGS=1` in a subprocess. Run it
after adding bindings, default arguments or module-level state.

## Threading tests

- `tests/test_threading*.py` use pytest-timeout's `thread` method. When it
  fires it calls `os._exit(1)`, and xdist reports "worker crashed" with no
  traceback. That usually means a slow test, not a segfault. Time the test
  under CPU load before hunting for memory corruption.
- Use the `run_threads` helper, which reuses a pool. Starting new threads is
  slow on free-threaded Python under load.
- Free-threaded testing needs Python 3.14t or newer; 3.13t is not supported.
