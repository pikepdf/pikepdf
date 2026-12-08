---
paths:
  - "src/pikepdf/**/*.py"
---

# Python layer

## Augmenting C++ classes

The `_augments.py` module provides the `@augments` decorator, used in
`_methods.py` to monkey-patch Python methods onto C++ classes defined in
`_core`. This allows implementing features in Python while maintaining a
unified API:

```python
@augments(Pdf)
class Extend_Pdf:
    def save(self, ...):  # Adds .save() to the C++ Pdf class
```

## Reading values out of PDF objects

pikepdf's own code must behave the same in implicit and explicit conversion
mode (see `docs/topics/type_safety.md`). Under explicit mode a scalar read from
a PDF arrives as `pikepdf.Integer`, `Real` or `Boolean`, not `int`, `Decimal`
or `bool`, and code written for implicit mode fails, often quietly: a flag
reads as 0, `isinstance(x, int)` is false, `x is True` is false.

- Read through accessors that give the same native value in either mode:
  `obj.get_int()`, `get_bool()`, `get_decimal()` and the other typed getters
  for a value found by key; `pikepdf.as_int()`, `as_bool()`, `as_decimal()`,
  `as_dict()`, ... for a value already in hand; `pikepdf.unbox()` when the type
  is not known ahead of time.
- Don't pass a raw value to `int()`, `bool()`, `Decimal()`, `json`, or an
  `isinstance` check against a native type. Unbox first, then dispatch on
  native types.
- A `cast()` to a native type on a value read from a PDF marks a hidden mode
  boundary; replace it with an accessor.
- PDFs are often malformed. Fail closed on a value of the wrong type: skip,
  drop or report it, rather than let an `AttributeError` or `TypeError` escape
  from deep inside.
- A public entry point that must see PDF types, such as a validator or
  sanitizer, may run its body under `pikepdf.explicit_conversion()`. Don't wrap
  code in `implicit_conversion()` to make it work; fix the reads.

Where implicit and explicit mode cannot give the same result, tests must
exercise both (see `.claude/rules/tests.md`).

## Walking the object graph

Don't write object-graph traversals (form XObjects, action chains, reachable
objects, inherited attributes) as Python loops. Use the C++ tools
(`pikepdf.ObjectSet`, `Page.form_xobjects`, ...) or add a new one to
`src/core/traversal.cpp` that dedupes by object identity, not by depth cap or
objgen. Where Python must walk, track visited objects with `ObjectSet.add()`.
In docs, lead with the provided tool.

## Default arguments

Don't use a pikepdf object (`Name.X`, `Dictionary()`, ...) as a default
argument value or a module-level constant: it is created at import, held until
shutdown, and reported as a leak by `tests/test_import_leaks.py`. Default to
`None` and build the value inside the function.
