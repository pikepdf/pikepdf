# SPDX-FileCopyrightText: 2023 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Low-level module for generating PDF content streams.

Most users should use another library such as reportlab for a more intuitive
interface. In particular, it does not have a text layout engine and only has
rudimentary font management.

This module is useful if you need full manual control over how
content streams are generated. OCRmyPDF, for example, uses this module to
to generate OCR text with precise text positioning on the page in a way that
isn't possible (or desirable) with reportlab or other libraries.
"""

from __future__ import annotations

import logging
import warnings
from abc import ABC, abstractmethod
from collections import namedtuple
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any, NewType, Self

from pikepdf._core import ContentStreamInstruction, Matrix, Pdf, unbox
from pikepdf._data import CHARNAMES_TO_UNICODE
from pikepdf._font_metrics import is_standard_latin_font, standard_font_width
from pikepdf.models import unparse_content_stream
from pikepdf.objects import Array, Dictionary, Name, Operator, Stream, String

if TYPE_CHECKING:
    from PIL import Image


log = logging.getLogger(__name__)

# Characters that may be drawn with the glyph of another one that looks alike. Fonts
# commonly name the glyph of the first one's code after the second.
_LOOKALIKES = {
    '\u00a0': ' ',  # no-break space
    '\u00ad': '-',  # soft hyphen
    '\u00b5': '\u03bc',  # micro sign, Greek mu
    '\u2206': '\u0394',  # increment, Greek Delta
    "'": '\u2019',  # right single quotation mark
    '`': '\u2018',  # left single quotation mark
    '-': '\u2212',  # minus sign
}

_ENCODING_CODECS = {
    '/WinAnsiEncoding': 'cp1252',
    '/MacRomanEncoding': 'mac_roman',
    '/PDFDocEncoding': 'pdfdoc_pikepdf',
}

# StandardEncoding (D.2). It is ASCII with other quotes, and these codes from 0xA1. A
# space stands for a code that is not used. Control characters stand for themselves, as
# in Python's codecs for the other encodings.
_STANDARD_ENCODING = {code: chr(code) for code in range(0x7F)}
_STANDARD_ENCODING |= {ord("'"): '\u2019', ord('`'): '\u2018'}
_STANDARD_ENCODING |= {
    code: char
    for code, char in enumerate(
        "\u00a1\u00a2\u00a3\u2044\u00a5\u0192\u00a7\u00a4'\u201c\u00ab\u2039\u203a"
        '\ufb01\ufb02 \u2013\u2020\u2021\u00b7 \u00b6\u2022\u201a\u201e\u201d\u00bb'
        '\u2026\u2030 \u00bf `\u00b4\u02c6\u02dc\u00af\u02d8\u02d9\u00a8 \u02da\u00b8'
        ' \u02dd\u02db\u02c7\u2014                \u00c6 \u00aa    \u0141\u00d8\u0152'
        '\u00ba     \u00e6   \u0131  \u0142\u00f8\u0153\u00df',
        start=0xA1,
    )
    if char != ' '
}
_STANDARD_ENCODING_CODES = {char: code for code, char in _STANDARD_ENCODING.items()}

_REPLACEMENT = '\ufffd'

FontBytes = NewType('FontBytes', bytes)
"""Text encoded for one particular font, as a string of character codes.

These are the bytes that text-showing operators such as ``Tj`` take. They only have
a meaning together with the font that is selected when they are shown: its encoding
says which glyph each code draws. They are not Unicode, not glyph IDs, and not CIDs.
Bytes that were encoded for one font may show different text in another.

.. versionadded:: 10.22
"""


Color = namedtuple('Color', ['red', 'green', 'blue', 'alpha'])

BLACK = Color(0, 0, 0, 1)
WHITE = Color(1, 1, 1, 1)
BLUE = Color(0, 0, 1, 1)
CYAN = Color(0, 1, 1, 1)
GREEN = Color(0, 1, 0, 1)
DARKGREEN = Color(0, 0.5, 0, 1)
MAGENTA = Color(1, 0, 1, 1)
RED = Color(1, 0, 0, 1)


class TextDirection(Enum):
    """Enumeration for text direction."""

    LTR = 1
    """Left to right, the default."""
    RTL = 2
    """Right to left, Arabic, Hebrew, Persian, etc."""


class Font(ABC):
    """Base class for fonts."""

    @abstractmethod
    def text_width(
        self,
        text: str | bytes,
        fontsize: float | int | Decimal = 1,
        *,
        char_spacing: int | Decimal = 0,
        word_spacing: int | Decimal = 0,
    ) -> float | int | Decimal:
        """Estimate the width of a text string when rendered with the given font."""

    @abstractmethod
    def register(self, pdf: Pdf) -> Dictionary:
        """Register the font.

        Create several data structures in the Pdf to describe the font.

        After registering the font, the returned object should be added to the
        /Resources dictionary of any page or Form XObject that uses the font. For
        example one might write:

        ```python
        page.Resources.Font[Name.Arial] = font.register(pdf)
        ```

        The same object can be used for multiple pages or Form XObjects, since it is
        an indirect object.

        Returns a Dictionary suitable for insertion into a /Resources /Font dictionary.
        """


class DimensionedFont(Font):
    """Base class for fonts that have dimensional information.

    Specifically, these fonts can provide leading and ascent/descent values, and
    encode strings to the encoding used by the font.

    .. versionadded:: 9.8.1
    """

    @property
    @abstractmethod
    def leading(self) -> Decimal | int:
        """Default leading (line spacing) value for this font; 0 if not applicable."""

    @property
    @abstractmethod
    def ascent(self) -> Decimal | int | None:
        """The max height of the font above the baseline."""

    @property
    @abstractmethod
    def descent(self) -> Decimal | int | None:
        """The max height of the font below the baseline."""

    @abstractmethod
    def encode(self, text: str) -> FontBytes:
        """Encode text as character codes of this font.

        The result is only meaningful for showing text with this font. See
        :data:`FontBytes`.
        """

    def decode(self, encoded: bytes) -> str:
        """Decode character codes of this font to text; the inverse of encode().

        .. versionadded:: 10.22
        """
        raise NotImplementedError()


class Helvetica(Font):
    """Helvetica font.

    Helvetica is one of the 14 PDF standard fonts that can typically be counted on being
    present even if not embedded in the PDF document. However, starting with PDF 2.0,
    PDF processors are no longer guaranteed to have these fonts. See 9.6.2.2.
    """

    def text_width(
        self,
        text: str | bytes,
        fontsize: float | int | Decimal = 1,
        *,
        char_spacing: int | Decimal = 0,
        word_spacing: int | Decimal = 0,
    ) -> float | int | Decimal:
        """Estimate the width of a text string when rendered with the given font."""
        raise NotImplementedError()

    def register(self, pdf: Pdf) -> Dictionary:
        """Register the font."""
        return pdf.make_indirect(
            Dictionary(
                BaseFont=Name.Helvetica,
                Type=Name.Font,
                Subtype=Name.Type1,
            )
        )


def _number(obj: Any) -> int | Decimal | None:
    """Return a PDF number as an int or Decimal, or None if it is not a number.

    Works in either conversion mode, and treats a missing value (None) or an
    object of the wrong type in a malformed font dictionary as absent.
    """
    if obj is None:
        return None
    value = unbox(obj)
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        return None
    return value


class SimpleFont(DimensionedFont):
    """Font implementation designed to work with Type 1 Fonts and TrueType fonts.

    As described in section 9.6 of the PDF spec.

    See also section 9.8: Font Descriptors.

    The PDF spec also considers Type3 fonts to be "Simple Fonts", but Type3 fonts are
    not implemented here.
    """

    data: Dictionary

    _diffmap_cache: dict[str, int] | None = None
    _diffmap_names: dict[int, Name] | None = None

    def __init__(self, data: Dictionary):
        """Create a SimpleFont instance from a font resource dictionary."""
        if Name.Subtype not in data or data.Subtype not in (
            Name.Type1,
            Name.MMType1,
            Name.TrueType,
        ):
            raise ValueError(
                'Font resource dictionary does not describe a Type1 or TrueType font:',
                data,
            )
        self.data = data

    @classmethod
    def load(cls, name: Name, resource_dict: Dictionary) -> SimpleFont:
        """Load a font from the specified resource dictionary."""
        fonts = resource_dict.get(Name.Font)
        if not isinstance(fonts, Dictionary):
            raise LookupError(
                f'Cannot find font information for {name} '
                '(resource dictionary has no /Font dictionary)'
            )
        if name not in fonts:
            raise LookupError(
                f'Cannot find font information for {name} '
                f'(Available fonts: {", ".join(fonts.keys())})'
            )
        font_data = fonts[name]
        if not isinstance(font_data, Dictionary):
            raise TypeError(
                f'Font data for {name} is not a dictionary, but a {type(font_data)}'
            )
        return cls(font_data)

    def register(self, pdf: Pdf) -> Dictionary:
        """Register the font."""
        return pdf.make_indirect(self.data)

    def _descriptor_number(self, key: Name) -> int | Decimal | None:
        """Return a numeric /FontDescriptor entry, or None if it is unusable.

        The standard 14 fonts may omit /FontDescriptor entirely, so a missing
        descriptor, a missing key, or a non-numeric value all give None.
        """
        descriptor = self.data.get(Name.FontDescriptor)
        if not isinstance(descriptor, Dictionary):
            return None
        return _number(descriptor.get(key))

    @property
    def leading(self) -> int | Decimal:
        """Returns leading for a SimpleFont, or 0 if not specified."""
        leading = self._descriptor_number(Name.Leading)
        return leading if leading is not None else 0

    @property
    def ascent(self) -> Decimal | None:
        """Returns ascent for a SimpleFont, or None if not specified."""
        ascent = self._descriptor_number(Name.Ascent)
        return Decimal(ascent) if ascent is not None else None

    @property
    def descent(self) -> Decimal | None:
        """Returns descent for a SimpleFont, or None if not specified."""
        descent = self._descriptor_number(Name.Descent)
        return Decimal(descent) if descent is not None else None

    def unscaled_char_width(self, char: int | bytes | str) -> Decimal:
        """Get the (unscaled) width of the character, in glyph-space units.

        Args:
            char: The character to check. May be a char code, or a string containing a
                single character.
        """
        if isinstance(char, str):
            char = self.encode(char)
        if isinstance(char, (bytes, bytearray, memoryview)):
            if len(char) == 0:
                # encode() skips characters with no mapping in the encoding,
                # so such a character contributes no width, as in text_width().
                return Decimal(0)
            # Simple fonts always use single-byte encodings, so this is safe
            char = int(char[0])
        width = self._widths_entry(char)
        if width is None and Name.Widths not in self.data:
            width = self._standard_width(char)
        if width is None:
            width = self._descriptor_number(Name.MissingWidth)
        return Decimal(width) if width is not None else Decimal(0)

    def _widths_entry(self, char: int) -> int | Decimal | None:
        """Return /Widths entry for char, or None if char is not covered by it."""
        widths = self.data.get(Name.Widths)
        if not isinstance(widths, Array):
            return None
        first_char: int | Decimal | None = 0
        if Name.FirstChar in self.data:
            first_char = _number(self.data.FirstChar)
        if not isinstance(first_char, int):
            return None
        last_char = _number(self.data.get(Name.LastChar))
        if isinstance(last_char, int) and char > last_char:
            return None
        index = char - first_char
        if not 0 <= index < len(widths):
            return None
        return _number(widths[index])

    def _standard_width(self, char: int) -> int | None:
        """Return the width of char in a standard 14 font, which may omit /Widths."""
        base_font = self.data.get(Name.BaseFont)
        if not isinstance(base_font, Name):
            return None
        if not 0 <= char <= 255:
            return None
        name = self._differences.get(char)
        if name is not None and str(name) not in CHARNAMES_TO_UNICODE:
            return None  # decode() would guess, but the font may not have the glyph
        try:
            text = self.decode(bytes([char]))
        except (NotImplementedError, TypeError, ValueError):
            return None
        return standard_font_width(str(base_font)[1:], text)

    def _base_encoding(self) -> str | None:
        """Return the name of the encoding that /Differences, if any, modifies.

        If the font does not name one, this is its default base encoding (Table 112).
        That is StandardEncoding for a nonsymbolic font that is not embedded. For other
        fonts it is built into the font program, which we don't read; returns None.
        """
        encoding = self.data.get(Name.Encoding)
        if isinstance(encoding, Dictionary):
            encoding = encoding.get(Name.BaseEncoding)
        elif encoding is not None and not isinstance(encoding, Name):
            raise TypeError(f'Unsupported encoding type: {type(encoding)}')
        if isinstance(encoding, Name):
            return str(encoding)
        descriptor = self.data.get(Name.FontDescriptor)
        if isinstance(descriptor, Dictionary) and any(
            key in descriptor for key in (Name.FontFile, Name.FontFile2, Name.FontFile3)
        ):
            return None
        base_font = self.data.get(Name.BaseFont)
        if isinstance(base_font, Name) and is_standard_latin_font(str(base_font)[1:]):
            return '/StandardEncoding'
        flags = self._descriptor_number(Name.Flags)
        nonsymbolic = 1 << 5  # Table 121
        if isinstance(flags, int) and flags & nonsymbolic:
            return '/StandardEncoding'
        return None

    @property
    def _differences(self) -> dict[int, Name]:
        """The glyph names by code of the /Differences of the encoding."""
        if self._diffmap_names is None:
            encoding = self.data.get(Name.Encoding)
            differences = (
                encoding.get(Name.Differences)
                if isinstance(encoding, Dictionary)
                else None
            )
            # If a code is listed more than once, its last name counts
            self._diffmap_names = (
                dict(_parse_differences_map(differences))
                if isinstance(differences, Array)
                else {}
            )
        return self._diffmap_names

    def convert_width(
        self, width: int | Decimal, fontsize: int | Decimal = 1
    ) -> int | Decimal:
        """Convert width from glyph space to text space, scaling by font size.

        Scaling based on the nominal height (see 9.2.2):

        "This standard is arranged so that the nominal height of tightly spaced lines of
        text is 1 unit. ... The standard-size font shall then be scaled to be usable."

        This means, essentially, that a font size of 1 means a character is 1 text-space
        unit high, and a font size of 12 is 12 text-space units high. Assuming no text
        scaling is in place (such as via the text matrix), and the PDF has not set a
        user-defined unit in the page dictionary, then text space units will be points
        (defined as 1/72 of an inch).
        """
        # For all but Type3 fonts, the ratio of text-space units to glyph-space units is
        # a fixed ratio of 1 to 1000 (See 9.2.4: Glyph Positioning and Metrics)
        glyph_space_ratio = Decimal(1000)
        return (width / glyph_space_ratio) * fontsize

    def convert_width_reverse(
        self, width: int | Decimal, fontsize: int | Decimal = 1
    ) -> int | Decimal:
        """Convert width from text space back to glyph space, scaling by font size."""
        # For all but Type3 fonts, the ratio of text-space units to glyph-space units is
        # a fixed ratio of 1 to 1000 (See 9.2.4: Glyph Positioning and Metrics)
        glyph_space_ratio = Decimal(1000)
        return (width * glyph_space_ratio) / fontsize

    def encode(self, text: str) -> FontBytes:
        """Encode text as character codes of this font.

        Each byte of the result is a character code: an index into the encoding of
        this font, which gives the name of the glyph to draw (9.6.5). The bytes are
        meant for showing text while this font is selected, for example with
        :meth:`ContentStreamBuilder.show_text`, and have no meaning without it. They
        are neither glyph IDs, nor CIDs, nor text in a general-purpose encoding, even
        if they often resemble ASCII or Windows-1252.

        Fonts that use WinAnsiEncoding, MacRomanEncoding, StandardEncoding or
        PDFDocEncoding are supported, as are Differences arrays, though with a limited
        set of recognized character names. If the font does not name its base encoding,
        its default is used, which is StandardEncoding for a nonsymbolic font that is
        not embedded. The encoding built into a font program is not read. With
        a Differences array it is assumed to include ASCII.

        A character that a Differences array leaves without a code is skipped, with a
        logged warning.

        Raises:
            UnicodeEncodeError: The named encoding does not have the character.
            NotImplementedError: The encoding is unknown or not supported.
        """
        base = self._base_encoding()
        if self._differences:
            return self._encode_diffmap(text, base)
        if base is None:
            raise NotImplementedError('Cannot encode with the built-in encoding')
        return FontBytes(self._encode_named(text, base))

    def decode(self, encoded: bytes) -> str:
        """Decode character codes of this font to text.

        This is the inverse of :meth:`encode`, and handles the encoding of the font in
        the same way. A code that does not stand for a known character is decoded as
        U+FFFD, the replacement character. Since a font may draw several characters
        with one glyph, such as a hyphen and a soft hyphen, the result can differ from
        the text that was encoded.

        This only considers /Encoding. To extract text from a PDF, /ToUnicode should
        take precedence (9.10.2).

        Raises:
            NotImplementedError: The encoding is unknown or not supported.

        .. versionadded:: 10.22
        """
        base = self._base_encoding()
        names = self._differences
        if base is None and not names:
            raise NotImplementedError('Cannot decode with the built-in encoding')
        result = []
        for code in encoded:
            name = names.get(code)
            if name is not None:
                if name == Name('/.notdef'):
                    result.append(_REPLACEMENT)
                    continue
                if (char := CHARNAMES_TO_UNICODE.get(str(name))) is not None:
                    result.append(char)
                    continue
                # Names such as /g65 don't tell the character, see _may_draw()
            result.append(self._decode_named(code, base))
        return ''.join(result)

    def _encode_named(self, text: str, encoding: str) -> bytes:
        if encoding == '/StandardEncoding':
            return self._encode_standard(text)
        if encoding == '/MacRomanEncoding':
            # PDF keeps the currency sign where Mac OS now has the Euro sign (D.2)
            if '\u20ac' in text:
                index = text.index('\u20ac')
                raise UnicodeEncodeError(
                    'MacRomanEncoding', text, index, index + 1, 'character not encoded'
                )
            return text.replace('\u00a4', '\u20ac').encode('mac_roman')
        return text.encode(self._codec(encoding))

    def _encode_standard(self, text: str) -> bytes:
        try:
            return bytes(_STANDARD_ENCODING_CODES[char] for char in text)
        except KeyError as e:
            index = text.index(e.args[0])
            raise UnicodeEncodeError(
                'StandardEncoding', text, index, index + 1, 'character not encoded'
            ) from None

    def _decode_named(self, code: int, encoding: str | None) -> str:
        """Return the character of a code in a base encoding, or U+FFFD."""
        if encoding is None:
            # As when encoding, assume that a built-in encoding includes ASCII
            return chr(code) if code < 128 else _REPLACEMENT
        if encoding == '/StandardEncoding':
            return _STANDARD_ENCODING.get(code, _REPLACEMENT)
        if encoding == '/MacRomanEncoding' and code == 0xDB:
            return '\u00a4'
        char = bytes([code]).decode(self._codec(encoding), errors='replace')
        if encoding == '/WinAnsiEncoding' and (code == 0x7F or char == _REPLACEMENT):
            return '\u2022'  # Unused codes are bullets (D.2)
        return char

    @staticmethod
    def _codec(encoding: str) -> str:
        if encoding == '/MacExpertEncoding':
            # D.4 describes this character set if we want to implement a codec. However,
            # it doesn't seem actually useful to me.
            raise NotImplementedError('MacExpertEncoding is not supported')
        try:
            return _ENCODING_CODECS[encoding]
        except KeyError:
            raise ValueError('Unknown encoding:', encoding) from None

    def _encode_diffmap(self, text: str, base_encoding: str | None) -> FontBytes:
        names = self._differences
        if self._diffmap_cache is None:
            self._diffmap_cache = _differences_map_lookup(names.items())
        encoding = self.data.Encoding
        explicit_base = isinstance(encoding, Dictionary) and (
            Name.BaseEncoding in encoding
        )
        result = bytearray()
        for char in text:
            if char in self._diffmap_cache:
                result.append(self._diffmap_cache[char])
                continue
            error = None
            encoded = b''
            if base_encoding is None:
                if char.isascii():
                    encoded = bytes([ord(char)])
            else:
                try:
                    encoded = self._encode_named(char, base_encoding)
                except UnicodeEncodeError as e:
                    error = e
            if encoded and _may_draw(names.get(encoded[0]), char):
                result.extend(encoded)
            elif _LOOKALIKES.get(char) in self._diffmap_cache:
                result.append(self._diffmap_cache[_LOOKALIKES[char]])
            elif error is not None and explicit_base:
                raise error
            else:
                # Can't map character
                log.warning(f"No mapping for {char!r} in current encoding; skipped")
        return FontBytes(bytes(result))

    def text_width(
        self,
        text: str | bytes,
        fontsize: float | int | Decimal = 1,
        *,
        char_spacing: int | Decimal = 0,
        word_spacing: int | Decimal = 0,
    ) -> float | int | Decimal:
        """Get the width of the string.

        This is the width of the string when rendered with the current font, scaled by
        the given font size.

        Args:
            text: The string to check
            fontsize: The target font size in text-space units. (Assuming text space
                isn't being scaled, this means the font size in points.)
            char_spacing: Character spacing (Tc), in unscaled text space units,
                added after every character including the last. May be negative.
            word_spacing: Word spacing (Tw), in unscaled text space units, added
                after each ASCII space character (' '). May be negative.
        """
        width: int | Decimal = 0
        chars = 0
        spaces = 0
        ascii_space = ord(' ')
        if isinstance(text, str):
            text = self.encode(text)
        for byte in text:
            # It may seem like we are ignoring the possibility for multi-byte encodings
            # here. However, Simple Fonts are explicitly defined as using only
            # single-byte encodings (See 9.2.2), so this is safe. Composite fonts will
            # obviously require a more sophisticated implementation.
            width += self.unscaled_char_width(byte)
            chars += 1
            if byte == ascii_space:
                spaces += 1
        if isinstance(fontsize, float):
            fontsize = Decimal(fontsize)
        # Only the glyph widths are in glyph space and scale with the font size.
        # Character and word spacing are in unscaled text space (9.3.2, 9.3.3) and
        # join the displacement after that scaling, per 9.4.4:
        #   tx = ((w0 - Tj / 1000) * Tfs + Tc + Tw) * Th
        return (
            self.convert_width(width, fontsize)
            + chars * char_spacing
            + spaces * word_spacing
        )


def _parse_differences_map(diffmap: Array) -> Iterator[tuple[int, Name]]:
    """Parses a Differences map to ``(char_code, char_name)`` pairs.

    This procedure is as described in 9.6.5.1.

    Here, ``char_code`` refers to the byte value of the character as it would appear in
    a text content stream using this font; it is the PDF encoding, not the true unicode
    character code. The corresponding ``char_name`` refers to the name of the glyph. The
    name is used by Type1 and Type3 fonts to look up the actual glyph used from the
    font.

    A partial mapping of glyph names to true unicode characters is available at
    pikepdf._data.CHARNAMES_TO_UNICODE`.
    """
    counter: int = 0
    for value in diffmap:
        if isinstance(value, Name):
            yield counter, value
            counter += 1
        elif isinstance(code := _number(value), int):
            counter = code
        else:
            log.warning(f"Skipping invalid entry in Differences map: {value!r}")


def _may_draw(name: Name | None, char: str) -> bool:
    """Return False if a code with this name in /Differences does not draw char.

    ``char`` is what the code means in the base encoding, which /Differences overrides
    (9.6.5.1). ``name`` is None if /Differences does not list the code. A name that is
    not recognized, such as the /g65 of a font subsetter, says nothing about the
    character, so the base encoding is the best guess.
    """
    if name is None:
        return True
    if name == Name('/.notdef'):
        return False
    named = CHARNAMES_TO_UNICODE.get(str(name))
    return named is None or named in (char, _LOOKALIKES.get(char))


# pdfminer.six has a some closely related code:
# https://github.com/pdfminer/pdfminer.six/blob/master/pdfminer/encodingdb.py
# It works exactly opposite of what we would need here, but still could be interesting
# to adapt.
def _differences_map_lookup(entries: Iterable[tuple[int, Name]]) -> dict[str, int]:
    """Convert parsed Differences map entries (See 9.6.5.1) to a Python dict.

    The Python dict maps unicode characters to the character index value.

    The character index values are the byte values used in actual text content streams.

    If the difference map encodes characters whose names aren't recognized, they will be
    omitted from the final map, and a warning emitted.
    """
    diff = {}
    for index, name in entries:
        try:
            diff[CHARNAMES_TO_UNICODE[str(name)]] = index
        except KeyError:
            log.warning(f"Unknown character name in difference map: {name!s}")
    return diff


def _warn_if_str(*encoded: object) -> None:
    """Warn if text to show is a str, which no font can be expected to decode."""
    if any(isinstance(item, str) for item in encoded):
        warnings.warn(
            "Showing text from a str is deprecated and will be an error in pikepdf 11. "
            "The font would interpret it as character codes, so it may show the wrong "
            "text. Pass bytes, such as those returned by SimpleFont.encode().",
            DeprecationWarning,
            stacklevel=3,
        )


class ContentStreamBuilder:
    """Content stream builder."""

    def __init__(self) -> None:
        """Initialize."""
        self._stream = bytearray()

    def _append(self, inst: ContentStreamInstruction) -> None:
        self._stream += unparse_content_stream([inst]) + b"\n"

    def extend(self, other: ContentStreamBuilder | bytes) -> None:
        """Append another content stream."""
        if isinstance(other, ContentStreamBuilder):
            self._stream += other._stream
        else:
            self._stream += other + b"\n"

    def push(self) -> Self:
        """Save the graphics state."""
        inst = ContentStreamInstruction([], Operator("q"))
        self._append(inst)
        return self

    def pop(self) -> Self:
        """Restore the graphics state."""
        inst = ContentStreamInstruction([], Operator("Q"))
        self._append(inst)
        return self

    def cm(self, matrix: Matrix) -> Self:
        """Concatenate matrix."""
        inst = ContentStreamInstruction(matrix.shorthand, Operator("cm"))
        self._append(inst)
        return self

    def begin_text(self) -> Self:
        """Begin text object.

        All text operations must be contained within a text object, and are invalid
        otherwise. The text matrix and font are reset for each text object. Text objects
        may not be nested.
        """
        inst = ContentStreamInstruction([], Operator("BT"))
        self._append(inst)
        return self

    def end_text(self) -> Self:
        """End text object."""
        inst = ContentStreamInstruction([], Operator("ET"))
        self._append(inst)
        return self

    def begin_marked_content_proplist(self, mctype: Name, mcid: int) -> Self:
        """Begin marked content sequence."""
        inst = ContentStreamInstruction(
            [mctype, Dictionary(MCID=mcid)], Operator("BDC")
        )
        self._append(inst)
        return self

    def begin_marked_content(self, mctype: Name) -> Self:
        """Begin marked content sequence."""
        inst = ContentStreamInstruction([mctype], Operator("BMC"))
        self._append(inst)
        return self

    def end_marked_content(self) -> Self:
        """End marked content sequence."""
        inst = ContentStreamInstruction([], Operator("EMC"))
        self._append(inst)
        return self

    def set_text_font(self, font: Name, size: int | float | Decimal) -> Self:
        """Set text font and size.

        This operator is mandatory in order to show text. Any text object which attempts
        to show text without first calling this operator is invalid.

        The font name must match an entry in the current resources dictionary. The font
        size is expressed in text-space units. Assuming no text scaling is in place, and
        the PDF has not set a user-defined unit in the page dictionary, then text space
        units will be points (defined as 1/72 of an inch).
        """
        inst = ContentStreamInstruction([font, size], Operator("Tf"))
        self._append(inst)
        return self

    def set_text_char_spacing(self, size: int | float | Decimal) -> Self:
        """Set the character spacing (Tc) for future text operations.

        This is a value, measured in unscaled text-space units, which will be used to
        adjust the spacing between characters. A value of 0 (the default) means that,
        for each rendered glyph, the cursor will advance only the actual width of the
        glyph. Positive values will result in additional space between characters, and
        negative values will cause glyphs to overlap.

        In vertical writing, the sign works opposite of what one might expect: a
        positive value shrinks the space, and a negative value increases it.
        """
        inst = ContentStreamInstruction([size], Operator("Tc"))
        self._append(inst)
        return self

    def set_text_word_spacing(self, size: int | float | Decimal) -> Self:
        """Set the word spacing (Tw) for future text operations.

        This is a value, measured in unscaled text-space units, which will be added to
        the width of any ASCII space characters.

        In vertical writing, the sign works opposite of what one might expect: a
        positive value shrinks the space, and a negative value increases it.
        """
        inst = ContentStreamInstruction([size], Operator("Tw"))
        self._append(inst)
        return self

    def set_text_leading(self, size: int | float | Decimal) -> Self:
        """Set the leading value (TL) for future text operations.

        This is the vertical spacing between lines. Specifically, it is defined as the
        distance between the baseline of the previous line to the baseline of the next
        line.
        """
        inst = ContentStreamInstruction([size], Operator("TL"))
        self._append(inst)
        return self

    def set_text_matrix(self, matrix: Matrix) -> Self:
        """Set text matrix.

        The text matrix defines the conversion between text-space and page-space, in
        terms of both scaling and translation. If this matrix scales the text, then
        it redefines text-space units as being some scale factor of page-space units.
        """
        inst = ContentStreamInstruction(matrix.shorthand, Operator("Tm"))
        self._append(inst)
        return self

    def set_text_rendering(self, mode: int) -> Self:
        """Set text rendering mode."""
        inst = ContentStreamInstruction([mode], Operator("Tr"))
        self._append(inst)
        return self

    def set_text_horizontal_scaling(self, scale: float) -> Self:
        """Set text horizontal scaling."""
        inst = ContentStreamInstruction([scale], Operator("Tz"))
        self._append(inst)
        return self

    def show_text(self, encoded: bytes) -> Self:
        """Show text.

        The text must be encoded in character codes expected by the font, see
        :data:`FontBytes`.

        .. deprecated:: 10.22
            Passing a ``str`` is deprecated, and will be an error in pikepdf 11.
        """
        _warn_if_str(encoded)
        # [ <text string> ] TJ
        # operands need to be enclosed in Array
        # There is a Tj operator (lowercase j) which does not have this requirement,
        # but for some reason QPDF hex-encodes the strings when using that operator.
        # The TJ operator (Uppercase J) is technically meant for including spacing
        # options, rather than showing a single string.
        inst = ContentStreamInstruction([Array([String(encoded)])], Operator("TJ"))
        self._append(inst)
        return self

    def show_text_with_kerning(self, *parts: bytes | int | float | Decimal) -> Self:
        """Show text, with manual spacing (kerning) options.

        Arguments are either bytes, which represent the actual text to show, or numbers,
        which move the cursor. The units for the numbers are expressed in thousandths
        of a text-space unit (thus typically equivalent to a glyph-space unit).

        For horizontal writing, positive values move the cursor left, and negative
        right. For vertical writing, positive values move down and negative up.

        The text must be encoded in character codes expected by the font, see
        :data:`FontBytes`.

        .. deprecated:: 10.22
            Passing a ``str`` is deprecated, and will be an error in pikepdf 11.
        """
        _warn_if_str(*parts)
        inst = ContentStreamInstruction(
            [
                Array(
                    String(part) if isinstance(part, bytes) else part for part in parts
                )
            ],
            Operator("TJ"),
        )
        self._append(inst)
        return self

    def show_text_line(self, encoded: bytes) -> Self:
        """Advance to the next line and show text.

        The text must be encoded in character codes expected by the font, see
        :data:`FontBytes`.

        This is functionally equivalent to ``move_cursor_new_line()`` followed by
        ``show_text_string(encoded)``, but in a single operation.

        .. deprecated:: 10.22
            Passing a ``str`` is deprecated, and will be an error in pikepdf 11.
        """
        _warn_if_str(encoded)
        inst = ContentStreamInstruction([String(encoded)], Operator("'"))
        self._append(inst)
        return self

    def show_text_line_with_spacing(
        self, encoded: bytes, word_spacing: int, char_spacing: int
    ) -> Self:
        """Advance to the next line and show text.

        The text must be encoded in character codes expected by the font, see
        :data:`FontBytes`.

        This is functionally equivalent to ``set_text_char_spacing(char_spacing)`` and
        ``set_text_word_spacing()``, followed by ``move_cursor_new_line()`` and then
        ``show_text(encoded)``, all in a single operation.

        .. deprecated:: 10.22
            Passing a ``str`` is deprecated, and will be an error in pikepdf 11.
        """
        _warn_if_str(encoded)
        inst = ContentStreamInstruction(
            [word_spacing, char_spacing, String(encoded)], Operator('"')
        )
        self._append(inst)
        return self

    def move_cursor(self, dx: int | float | Decimal, dy: int | float | Decimal) -> Self:
        """Move cursor by the given offset, relative to the start of the current line.

        This operator modifies the both current text matrix and the text line matrix.
        This means that, in addition to moving the current cursor, the new cursor will
        also be defined as the start of a new line.

        The new position will be redefined as the new start of the line even if the y
        offset is 0; what to a user may look like a single line of text could be encoded
        in the PDF content stream as multiple "lines". It's not uncommon for PDFs to be
        written with every word as a separate "line", allowing the PDF writer to
        explicitly define the spacing between each word.
        """
        inst = ContentStreamInstruction([dx, dy], Operator("Td"))
        self._append(inst)
        return self

    def move_cursor_new_line(self) -> Self:
        """Move cursor to the start of the next line.

        This moves down by the current leading value, and resets the x position back to
        the value it had at the beginning of the current line.

        This operator modifies the both current text matrix and the text line matrix.
        This means that, in addition to moving the current cursor, the new cursor will
        also be defined as the start of a new line.

        The value this operation moves the cursor is set using ``set_text_leading``.
        """
        inst = ContentStreamInstruction([], Operator("T*"))
        self._append(inst)
        return self

    def stroke(self) -> Self:
        """Stroke path without closing it."""
        inst = ContentStreamInstruction([], Operator("S"))
        self._append(inst)
        return self

    def stroke_and_close(self) -> Self:
        """Stroke and close path."""
        inst = ContentStreamInstruction([], Operator("s"))
        self._append(inst)
        return self

    def fill(self) -> Self:
        """Stroke and close path."""
        inst = ContentStreamInstruction([], Operator("f"))
        self._append(inst)
        return self

    def append_rectangle(self, x: float, y: float, w: float, h: float) -> Self:
        """Append rectangle to path."""
        inst = ContentStreamInstruction([x, y, w, h], Operator("re"))
        self._append(inst)
        return self

    def set_stroke_color(self, r: float, g: float, b: float) -> Self:
        """Set RGB stroke color."""
        inst = ContentStreamInstruction([r, g, b], Operator("RG"))
        self._append(inst)
        return self

    def set_fill_color(self, r: float, g: float, b: float) -> Self:
        """Set RGB fill color."""
        inst = ContentStreamInstruction([r, g, b], Operator("rg"))
        self._append(inst)
        return self

    def set_line_width(self, width: int | float | Decimal) -> Self:
        """Set line width."""
        inst = ContentStreamInstruction([width], Operator("w"))
        self._append(inst)
        return self

    def line(self, x1: float, y1: float, x2: float, y2: float) -> Self:
        """Draw line."""
        insts = [
            ContentStreamInstruction([x1, y1], Operator("m")),
            ContentStreamInstruction([x2, y2], Operator("l")),
        ]
        self._append(insts[0])
        self._append(insts[1])
        return self

    def set_dashes(
        self,
        array: Sequence[int | float | Decimal] | int | float | Decimal | None = None,
        phase: int | float | Decimal = 0,
    ) -> Self:
        """Set the line dash pattern (8.4.3.6).

        Args:
            array: The lengths of alternating dashes and gaps, as a sequence. If
                ``None`` or empty, lines are solid. If a number, this is the length
                of each dash.
            phase: If *array* is a sequence, the distance into the pattern at which
                to start. If *array* is a number, the length of each gap, which
                defaults to the length of a dash.
        """
        if array is None:
            array = []
        if isinstance(array, int | float | Decimal):
            array = (array, phase) if phase else (array,)
            phase = 0
        # The sequence is converted to a pikepdf.Array
        inst = ContentStreamInstruction(
            [array, phase],  # type: ignore[list-item]
            Operator("d"),
        )
        self._append(inst)
        return self

    def draw_xobject(self, name: Name) -> Self:
        """Draw XObject.

        Add instructions to render an XObject. The XObject must be
        defined in the document.

        Args:
            name: Name of XObject
        """
        inst = ContentStreamInstruction([name], Operator("Do"))
        self._append(inst)
        return self

    def build(self) -> bytes:
        """Build content stream."""
        return bytes(self._stream)


@dataclass
class LoadedImage:
    """Loaded image.

    This class is used to track images that have been loaded into a
    canvas.
    """

    name: Name
    image: Image.Image


class _CanvasAccessor:
    """Contains all drawing methods class for drawing on a Canvas."""

    def __init__(
        self, cs: ContentStreamBuilder, images: list[LoadedImage] | None = None
    ) -> None:
        self._cs = cs
        self._images = images if images is not None else []
        self._stack_depth = 0

    def stroke_color(self, color: Color) -> Self:
        """Set stroke color."""
        r, g, b = color.red, color.green, color.blue
        self._cs.set_stroke_color(r, g, b)
        return self

    def fill_color(self, color: Color) -> Self:
        """Set fill color."""
        r, g, b = color.red, color.green, color.blue
        self._cs.set_fill_color(r, g, b)
        return self

    def line_width(self, width: int | float | Decimal) -> Self:
        """Set line width."""
        self._cs.set_line_width(width)
        return self

    def line(self, x1: float, y1: float, x2: float, y2: float) -> Self:
        """Draw line from (x1,y1) to (x2,y2)."""
        self._cs.line(x1, y1, x2, y2)
        # Closing the path would draw the line a second time, from its end to its
        # start, and the dashes of one could fill the gaps of the other.
        self._cs.stroke()
        return self

    def rect(self, x: float, y: float, w: float, h: float, fill: bool) -> Self:
        """Draw optionally filled rectangle at (x,y) with width w and height h."""
        self._cs.append_rectangle(x, y, w, h)
        if fill:
            self._cs.fill()
        else:
            self._cs.stroke_and_close()
        return self

    def draw_image(
        self,
        image: Path | str | Image.Image,
        x: float,
        y: float,
        width: float,
        height: float,
    ) -> Self:
        """Draw the current pixels of image at (x,y) with width w and height h."""
        with self.save_state(cm=Matrix(width, 0, 0, height, x, y)):
            source = image
            if isinstance(image, Path | str):
                from PIL import Image

                image = Image.open(image)
            image.load()
            if image.mode == "P":
                image = image.convert("RGB")
            elif image.mode not in ("1", "L", "RGB"):
                raise ValueError(f"Unsupported image mode: {image.mode}")
            elif image is source:
                # The caller may reuse or close this image before to_pdf().
                image = image.copy()
            name = Name.random(prefix="Im")
            li = LoadedImage(name, image)
            self._images.append(li)
            self._cs.draw_xobject(name)
        return self

    def draw_text(self, text: Text) -> Self:
        """Draw text object."""
        self._cs.extend(text._cs)
        self._cs.end_text()
        return self

    def dashes(
        self, *args: Sequence[int | float | Decimal] | int | float | Decimal | None
    ) -> Self:
        """Set dashes."""
        # Forwards (array, phase) positionally
        self._cs.set_dashes(*args)  # type: ignore[arg-type]
        return self

    def push(self) -> Self:
        """Save the graphics state."""
        self._cs.push()
        self._stack_depth += 1
        return self

    def pop(self) -> Self:
        """Restore the previous graphics state."""
        self._cs.pop()
        self._stack_depth -= 1
        return self

    @contextmanager
    def save_state(self, *, cm: Matrix | None = None) -> Iterator[Self]:
        """Save the graphics state and restore it on exit.

        Optionally, concatenate a transformation matrix. Implements
        the commonly used pattern of:

            q cm ... Q
        """
        self.push()
        try:
            if cm is not None:
                self.cm(cm)
            yield self
        finally:
            self.pop()

    def cm(self, matrix: Matrix) -> Self:
        """Concatenate a new transformation matrix to the current matrix."""
        self._cs.cm(matrix)
        return self


class Canvas:
    """Canvas for rendering PDFs with pikepdf.

    All drawing is done on a pikepdf canvas using the ``.do`` property.
    This interface manages the graphics state of the canvas.

    A Canvas can be exported as a single page Pdf using ``.to_pdf``. This Pdf can
    then be merged into other PDFs or written to a file.
    """

    def __init__(self, *, page_size: tuple[int | float, int | float]) -> None:
        """Initialize a canvas."""
        self.page_size = page_size
        self._pdf = Pdf.new()
        self._page = self._pdf.add_blank_page(page_size=page_size)
        self._page.Resources = Dictionary(Font=Dictionary(), XObject=Dictionary())
        self._cs = ContentStreamBuilder()
        self._images: list[LoadedImage] = []
        self._accessor = _CanvasAccessor(self._cs, self._images)
        self.do.push()

    def add_font(self, resource_name: Name, font: Font) -> None:
        """Add a font to the page."""
        self._page.Resources.Font[resource_name] = font.register(self._pdf)

    @property
    def do(self) -> _CanvasAccessor:
        """Do operations on the current graphics state."""
        return self._accessor

    def _save_image(self, li: LoadedImage) -> Stream:
        return self._pdf.make_stream(
            li.image.tobytes(),
            Width=li.image.width,
            Height=li.image.height,
            ColorSpace=(
                Name.DeviceGray if li.image.mode in ("1", "L") else Name.DeviceRGB
            ),
            Type=Name.XObject,
            Subtype=Name.Image,
            BitsPerComponent=1 if li.image.mode == '1' else 8,
        )

    def to_pdf(self) -> Pdf:
        """Render the canvas as a single page PDF."""
        if self._accessor._stack_depth != 1:
            log.warning(
                "Graphics state stack is not empty when page saved - "
                "rendering may be incorrect"
            )
        # Close the canvas' outer graphics state in the exported snapshot
        # without changing the live content stream or its graphics state.
        self._page.Contents = self._pdf.make_stream(self._cs.build() + b"Q\n")
        for li in self._images:
            self._page.Resources.XObject[li.name] = self._save_image(li)
        bio = BytesIO()
        self._pdf.save(bio)
        bio.seek(0)
        result = Pdf.open(bio)

        return result

    def _repr_mimebundle_(self, include: Any = None, exclude: Any = None) -> Any:
        return self.to_pdf()._repr_mimebundle_(include, exclude)


class Text:
    """Text object for rendering text on a pikepdf canvas."""

    def __init__(self, direction: TextDirection = TextDirection.LTR) -> None:
        """Initialize."""
        self._cs = ContentStreamBuilder()
        self._cs.begin_text()
        self._direction = direction

    def font(self, font: Name, size: float) -> Self:
        """Set font and size."""
        self._cs.set_text_font(font, size)
        return self

    def render_mode(self, mode: int) -> Self:
        """Set text rendering mode."""
        self._cs.set_text_rendering(mode)
        return self

    def text_transform(self, matrix: Matrix) -> Self:
        """Set text matrix."""
        self._cs.set_text_matrix(matrix)
        return self

    def show(self, text: str | bytes) -> Self:
        """Show text.

        The text must be encoded in character codes expected by the font.
        If a text string is passed, it will be encoded as UTF-16BE.
        Text rendering will not work properly if the font's character
        codes are not consistent with UTF-16BE. This is a rudimentary
        interface. You've been warned.
        """
        if isinstance(text, str):
            encoded = b"\xfe\xff" + text.encode("utf-16be")
        else:
            encoded = text
        if self._direction == TextDirection.LTR:
            self._cs.show_text(encoded)
        else:
            self._cs.begin_marked_content(Name.ReversedChars)
            self._cs.show_text(encoded)
            self._cs.end_marked_content()
        return self

    def horiz_scale(self, scale: float) -> Self:
        """Set text horizontal scaling."""
        self._cs.set_text_horizontal_scaling(scale)
        return self

    def move_cursor(self, x: int | float | Decimal, y: int | float | Decimal) -> Self:
        """Move cursor."""
        self._cs.move_cursor(x, y)
        return self
