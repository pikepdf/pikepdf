# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Support functions called by the C++ library binding layer.

Not intended to be called from Python, and subject to change at any time.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING
from warnings import warn

from pikepdf.exceptions import PdfError
from pikepdf.objects import Integer, Name

if TYPE_CHECKING:
    from pikepdf._core import Pdf
    from pikepdf.objects import Dictionary


def update_xmp_pdfversion(pdf: Pdf, version: str) -> None:
    """Update XMP metadata to specified PDF version."""
    if Name.Metadata not in pdf.Root:
        return  # Don't create an empty XMP object just to store the version

    try:
        with pdf.open_metadata(
            set_pikepdf_as_editor=False, update_docinfo=False
        ) as meta:
            if 'pdf:PDFVersion' in meta:
                meta['pdf:PDFVersion'] = version
    except Exception as e:
        raise PdfError("While trying to update XMP metadata, an error occurred") from e


def _alpha(n: int) -> str:
    """Convert integer n to page label letters: A to Z, AA to ZZ, AAA to ZZZ...

    Each range has 26 labels that repeat one letter, so AA is followed by BB.
    See ISO 32000-2, 12.4.2, Table 161.
    """
    # The label gets longer as n grows, and /St can be any integer, so stop
    # where Roman numerals do.
    if not (1 <= n <= 5000):
        raise ValueError(f"Can't represent {n} in alphabetic numbering")
    repeats, letter = divmod(n - 1, 26)
    return chr(ord('A') + letter) * (repeats + 1)


def _roman(n: int) -> str:
    """Convert integer n to Roman numeral representation as a string."""
    if not (1 <= n <= 5000):
        raise ValueError(f"Can't represent {n} in Roman numerals")
    roman_numerals = (
        (1000, 'M'),
        (900, 'CM'),
        (500, 'D'),
        (400, 'CD'),
        (100, 'C'),
        (90, 'XC'),
        (50, 'L'),
        (40, 'XL'),
        (10, 'X'),
        (9, 'IX'),
        (5, 'V'),
        (4, 'IV'),
        (1, 'I'),
    )
    roman = ""
    for value, numeral in roman_numerals:
        while n >= value:
            roman += numeral
            n -= value
    return roman


LABEL_STYLE_MAP: dict[str, Callable[[int], str]] = {
    "D": str,
    "A": _alpha,
    "a": lambda x: _alpha(x).lower(),
    "R": _roman,
    "r": lambda x: _roman(x).lower(),
}


def label_from_label_dict(label_dict: int | Integer | Dictionary) -> str:
    """Convert a label dictionary returned by qpdf into a text string."""
    if isinstance(label_dict, int):
        return str(label_dict)
    if isinstance(label_dict, Integer):
        return str(label_dict.as_int())

    label = ''
    if Name.P in label_dict:
        prefix = label_dict[Name.P]
        label += str(prefix)

    # If there is no S, return only the P portion
    if Name.S in label_dict:
        # St defaults to 1. get_int reads it as a Python int in either
        # conversion mode, and answers None for a value that is not an integer.
        numeric_value = (
            label_dict.get_int(Name.St, None) if Name.St in label_dict else 1
        )
        if numeric_value is None:
            warn(
                "Page label dictionary has invalid non-integer start value",
                UserWarning,
                stacklevel=2,
            )
            numeric_value = 1

        style = label_dict[Name.S]
        style_fn = (
            LABEL_STYLE_MAP.get(str(style)[1:]) if isinstance(style, Name) else None
        )
        if style_fn is not None:
            try:
                label += style_fn(numeric_value)
            except ValueError:
                # Letters and Roman numerals run from 1 to 5000; outside that,
                # keep the number in decimal digits.
                warn(
                    f"Page label number {numeric_value} cannot be represented "
                    f"in page label style {style}",
                    UserWarning,
                    stacklevel=2,
                )
                label += str(numeric_value)
        else:
            warn(
                "Page label dictionary has invalid page label style",
                UserWarning,
                stacklevel=2,
            )

    return label
