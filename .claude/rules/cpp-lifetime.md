---
paths:
  - "src/core/**"
---

# C++: object lifetime, destructors and shutdown

Python objects held by C++, and C++ objects destroyed from Python, are the
main source of crashes in pikepdf. qpdf destroys objects whenever it likes,
possibly without the GIL, during exception unwinding, or after the interpreter
has started to shut down.

## Destructors

- A destructor must never let an exception escape: that calls
  `std::terminate`. A destructor that calls into Python wraps the call in
  `try { ... } catch (...) {}`. The same goes for `noexcept` functions such as
  type casters. `make tidy` (clang-tidy's `bugprone-exception-escape`, also
  run in CI) catches escapes it can see; it cannot see into compiled qpdf
  functions.
- Acquire the GIL (`py::gil_scoped_acquire`) before touching any `py::object`
  in a destructor.
- Declare `py::error_scope` at function scope before calling into Python. The
  object may be destroyed while a Python exception is propagating (issue
  #732); without it the call sees the in-flight error, and the error is lost.
  Report failures with `PyErr_WriteUnraisable`, not by throwing. See
  `close_owned_stream` in `qpdf_inputsource-inl.h` and `~DecimalPrecision` in
  `object_convert.cpp`.
- Prefer not to store `py::object` members in C++ objects that qpdf owns and
  may destroy on any thread or at any time. Copy what you need into C++ types
  instead.

## Shutdown

- A strong reference to a module-lifetime Python object, such as a type looked
  up once at import, may be deliberately leaked: store it in a
  `constinit std::atomic<PyObject *>` and never release it. Releasing it in a
  static destructor or during finalization races module teardown and can
  segfault. Comment why the leak is deliberate (see `decimal_type` in
  `pikepdf.cpp`).
- A qpdf global that holds Python-aware objects, such as the logger's
  pipelines, must be detached in an `atexit` handler, while the interpreter is
  still alive. See `logger.cpp`.
- Don't give a binding a default argument that is a live pikepdf object
  (`py::arg("m") = QPDFMatrix()`): nanobind keeps it until shutdown and
  reports a leak. Default to `py::none()` and build the value in the lambda.
  `tests/test_import_leaks.py` catches this.
- Register every bound class with `py::type_slots(pikepdf_gc_slots)`, so
  Python's cyclic GC can break type-level reference cycles at shutdown.
  `tests/test_import_leaks.py` checks this.

## Converting to Python runs Python code

Allocating a Python object can run the garbage collector and any finalizer.
Waiting for a lock releases the GIL. Either can mutate a container or destroy
a `Pdf`. So:

- Copy a `QPDFObjectHandle` (or any element) out of a container before doing
  anything that can allocate, lock, or call Python. The `QPDFObjectHandle`
  type caster does this for by-value policies; custom code must do it itself.
- Objects do not keep their `Pdf` alive. Another thread may be tearing it
  down; use the lock guards in `qpdf_lock.h`, which wait for teardown.

## Locking

Bindings that touch a `Pdf` go through `locked_class_` / `locked_module_`
(`locked_bindings.h`), which take the right locks. A prek hook keeps
`py::class_` out of converted files. Read `docs/references/locking.md` before
changing locks or adding a binding that reads more than one `Pdf`.
