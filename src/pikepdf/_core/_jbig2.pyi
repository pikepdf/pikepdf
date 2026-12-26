# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

# Type stubs for the bindings in src/core/jbig2.cpp.
# See pikepdf/_core/__init__.pyi for how this stub package is laid out.

# pylint: disable=no-method-argument,unused-argument,no-self-use,too-many-public-methods
# mypy: disable-error-code="misc"

from __future__ import annotations

def _jbig2_builtin_available() -> bool:
    """Return True if pikepdf was built with its own JBIG2 decoder."""

def _jbig2_builtin_decode(jbig2: bytes, jbig2_globals: bytes) -> bytes:
    """Decode an embedded JBIG2 page to samples in the layout PDF uses.

    Raises :class:`pikepdf.DataDecodingError` if the data cannot be decoded, or
    ``NotImplementedError`` if pikepdf was built without the decoder.
    """
