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
