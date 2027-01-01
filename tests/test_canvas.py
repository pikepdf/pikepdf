# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: CC0-1.0

from __future__ import annotations

from decimal import Decimal

import pytest
from PIL import Image

import pikepdf
from pikepdf import Matrix, Pdf
from pikepdf.canvas import (
    BLACK,
    Canvas,
    Color,
    ContentStreamBuilder,
    Helvetica,
    SimpleFont,
    Text,
    TextDirection,
)
from pikepdf.objects import Name, Operator


@pytest.fixture
def pdf(request, resources):
    with Pdf.open(resources / request.param) as pdf:
        yield pdf


@pytest.fixture
def resource_dict(request, pdf):
    if request.param == 'form':
        return pdf.Root.AcroForm.DR
    else:
        return pdf.pages[0].Resources


@pytest.fixture
def simplefont(request, resource_dict):
    return SimpleFont.load(request.param, resource_dict)


FONTS = {
    # TODO These are all TrueType fonts using the WinAnsiEncoding. Would be good to find
    # other examples. Having trouble finding other example PDFs with fonts that would be
    # supported by our current limited implementation. All the Type1 fonts I see reference
    # built-in fonts with no widths, or have difference maps, and MacRoman doesn't seem to
    # really exist in the wild anymore as far as I can tell.
    #
    # Use plain strings for font names instead of Name('/...') to avoid creating
    # persistent pikepdf.Object instances at module import time (which nanobind
    # reports as shutdown leaks).
    'arial-truetype-winansi': ('form_dd0293.pdf', 'form', '/ArialMT'),
    'arialbold-truetype-winansi': ('form_dd0293.pdf', 'form', '/Arial-BoldMT'),
    'times-truetype-winansi': ('form_dd0293.pdf', 'form', '/TimesNewRomanPSMT'),
}


class TestSimpleFont:
    @pytest.mark.parametrize(
        'pdf,resource_dict,name',
        [
            FONTS['arial-truetype-winansi'],
            FONTS['arialbold-truetype-winansi'],
            FONTS['times-truetype-winansi'],
        ],
        indirect=['pdf', 'resource_dict'],
    )
    def test_load(self, pdf, resource_dict, name):
        font = SimpleFont.load(name, resource_dict)
        assert font.data == resource_dict.Font[name]

    @pytest.mark.parametrize(
        'pdf,resource_dict,simplefont,char_code,expected_width',
        [
            (*FONTS['arial-truetype-winansi'], ord('a'), 556),
            (*FONTS['arialbold-truetype-winansi'], b'a', 556),
            (*FONTS['times-truetype-winansi'], 'a', 444),
        ],
        indirect=['pdf', 'resource_dict', 'simplefont'],
    )
    def test_unscaled_char_width_known(
        self, pdf, resource_dict, simplefont, char_code, expected_width
    ):
        width = simplefont.unscaled_char_width(char_code)
        assert width == expected_width

    @pytest.mark.parametrize(
        'pdf,resource_dict,simplefont',
        [
            FONTS['arial-truetype-winansi'],
            FONTS['arialbold-truetype-winansi'],
            FONTS['times-truetype-winansi'],
        ],
        indirect=True,
    )
    @pytest.mark.parametrize(
        'font_size,width,expected',
        [
            (1, 1000, 1),
            (12, 500, 6),
        ],
    )
    def test_convert_width(
        self, pdf, resource_dict, simplefont, font_size, width, expected
    ):
        assert simplefont.convert_width(width, font_size) == expected

    @pytest.mark.parametrize(
        'pdf,resource_dict,simplefont,string,encoded',
        [
            (
                *FONTS['arial-truetype-winansi'],
                "This is just ASCII!",
                b"This is just ASCII!",
            ),
            (
                *FONTS['times-truetype-winansi'],
                # Sentence constructed in a deliberate attempt to use multiple different
                # non-ascii latin characters, don't read too much into it. I assure you my
                # grandmother and I are fine.
                "«Disparaître avec ma grand-mère française aiguë à l'hôpital dégoûtant cet été»",
                b"\253Dispara\356tre avec ma grand-m\350re fran\347aise aigu\353 \340 l'h\364pital d\351go\373tant cet \351t\351\273",
            ),
        ],
        indirect=['pdf', 'resource_dict', 'simplefont'],
    )
    def test_unscaled_char_width_known2(
        self, pdf, resource_dict, simplefont, string, encoded
    ):
        assert simplefont.encode(string) == encoded

    def test_encode_diffmap_with_base_encoding(self, resources):
        """Test that _encode_diffmap returns the encoded result.

        Regression test for bug where _encode_diffmap built a result bytearray
        but didn't return it, causing appearance generation for multiline text
        fields to fail with "'NoneType' object is not iterable".
        """
        with Pdf.open(resources / 'multiline_diffmap_font.pdf') as pdf:
            acroform = pdf.Root.AcroForm
            dr = acroform.DR

            # Get the font with Differences encoding
            font = SimpleFont.load(Name('/TestFont'), dr)

            # Encode a space character - this should work, not return None
            # The space is not in the Differences map, so it falls through to base_encoding
            encoded = font.encode(' ')
            assert encoded is not None, "_encode_diffmap must return the result"
            assert encoded == b' ', "Space character should encode correctly"

            # Also test that text_width works (it calls encode internally)
            width = font.text_width(' ', 12)
            assert width is not None
            assert isinstance(width, (int, Decimal))

    def test_encode_diffmap_symbol_glyph_names(self):
        # Codes are those of the Symbol font. The Adobe Glyph List maps phi to
        # U+03C6 and phi1 to U+03D5, and product and summation to the n-ary
        # operators U+220F and U+2211, which are not the letters Pi and Sigma.
        font = _bare_font(
            BaseFont=Name.Symbol,
            Encoding=pikepdf.Dictionary(
                Differences=[
                    80,
                    Name.Pi,
                    83,
                    Name.Sigma,
                    102,
                    Name.phi,
                    106,
                    Name.phi1,
                    213,
                    Name.product,
                    229,
                    Name.summation,
                ]
            ),
        )
        assert font.encode('\u03a0\u03a3\u03c6\u03d5') == b'PSfj'
        assert font.encode('\u220f\u2211') == b'\xd5\xe5'

    def test_encode_diffmap_skips_reassigned_base_code(self, caplog):
        # Code 128 is the Euro sign in WinAnsiEncoding, but the Differences
        # array gives it to eacute, so the font has no code for the Euro sign.
        font = _bare_font(
            Encoding=pikepdf.Dictionary(
                BaseEncoding=Name.WinAnsiEncoding,
                Differences=[128, Name.eacute],
            )
        )
        assert font.encode('\u00e9') == b'\x80'
        assert font.encode('10 \u20ac') == b'10 '
        assert 'No mapping' in caplog.text

    def test_encode_diffmap_skips_reassigned_ascii_code(self):
        # Without a BaseEncoding, ASCII falls back to its own code, unless the
        # Differences array gives that code to another glyph.
        font = _bare_font(Encoding=pikepdf.Dictionary(Differences=[65, Name.B]))
        assert font.encode('AB') == b'A'

    @pytest.mark.parametrize('base', [None, Name.WinAnsiEncoding])
    def test_encode_diffmap_keeps_codes_with_unrecognized_names(self, base):
        # Font subsetters use names such as /g65 that do not say which character
        # the glyph shows. It is most likely the one the code usually stands for.
        encoding = pikepdf.Dictionary(
            Differences=[65, Name('/g65'), Name('/uni0042'), Name.C]
        )
        if base is not None:
            encoding.BaseEncoding = base
        assert _bare_font(Encoding=encoding).encode('ABC') == b'ABC'

    @pytest.mark.parametrize(
        'char, code, name',
        [
            ('\u00a0', 160, Name.space),
            ('\u00ad', 173, Name.hyphen),
            ('\u00b5', 181, Name.mu),
            ("'", 39, Name.quoteright),
            ('`', 96, Name.quoteleft),
            ('-', 45, Name.minus),
        ],
    )
    def test_encode_diffmap_keeps_codes_of_lookalikes(self, char, code, name):
        font = _bare_font(
            Encoding=pikepdf.Dictionary(
                BaseEncoding=Name.WinAnsiEncoding, Differences=[code, name]
            )
        )
        assert font.encode(char) == bytes([code])

    @pytest.mark.parametrize(
        'char, name',
        [
            ('\u00a0', Name.space),
            ('\u00ad', Name.hyphen),
            ('\u00b5', Name.mu),
            ('\u2206', Name.Delta),
        ],
    )
    def test_encode_diffmap_finds_lookalikes(self, char, name, caplog):
        # No BaseEncoding, as in the Helv font that Acrobat adds to forms
        font = _bare_font(Encoding=pikepdf.Dictionary(Differences=[181, name]))
        assert font.encode(char) == b'\xb5'
        assert 'No mapping' not in caplog.text

    def test_encode_diffmap_prefers_character_to_lookalike(self):
        font = _bare_font(
            Encoding=pikepdf.Dictionary(Differences=[144, Name.quoteright])
        )
        assert font.encode("'\u2019") == b"'\x90"

    def test_encode_diffmap_skips_notdef(self):
        font = _bare_font(
            Encoding=pikepdf.Dictionary(
                BaseEncoding=Name.WinAnsiEncoding, Differences=[65, Name('/.notdef')]
            )
        )
        assert font.encode('AB') == b'B'

    def test_encode_diffmap_last_name_for_a_code_wins(self):
        font = _bare_font(
            Encoding=pikepdf.Dictionary(Differences=[65, Name.C, 65, Name.B])
        )
        assert font.encode('B') == b'A'
        assert font.encode('C') == b'C'


class TestSimpleFontDecode:
    """decode() is the inverse of encode(): character codes to text."""

    @pytest.mark.parametrize(
        'encoding, text, codes',
        [
            ('/WinAnsiEncoding', 'caf\u00e9 \u20ac', b'caf\xe9 \x80'),
            ('/MacRomanEncoding', 'caf\u00e9 \u00a4', b'caf\x8e \xdb'),
            ('/PDFDocEncoding', '\u2022\u20ac', b'\x80\xa0'),
            ('/StandardEncoding', "\ufb01 '\u2019`\u00df", b"\xae \xa9'\xc1\xfb"),
        ],
    )
    @pytest.mark.parametrize('as_base', [False, True])
    def test_named_encoding(self, encoding, text, codes, as_base):
        value = Name(encoding)
        if as_base:
            value = pikepdf.Dictionary(BaseEncoding=value)
        font = _bare_font(Encoding=value)
        assert font.encode(text) == codes
        assert font.decode(codes) == text

    def test_differences_override_base(self):
        font = _bare_font(
            Encoding=pikepdf.Dictionary(
                BaseEncoding=Name.WinAnsiEncoding,
                Differences=[65, Name.eacute, Name('/.notdef'), Name('/g67')],
            )
        )
        # /g67 does not name a character, so the base encoding is the best guess
        assert font.decode(b'ABCD') == '\u00e9\ufffdCD'

    @pytest.mark.parametrize(
        'mode', [pikepdf.implicit_conversion, pikepdf.explicit_conversion]
    )
    @pytest.mark.parametrize('differences', [None, 'eacute'])
    def test_default_base_is_standard_encoding(self, mode, differences):
        # ISO 32000-2, Table 112: the default base encoding of a nonsymbolic font
        # that is not embedded is StandardEncoding.
        with mode():
            for entries in (
                {'BaseFont': Name.Helvetica},
                {
                    'BaseFont': Name.Other,
                    'FontDescriptor': pikepdf.Dictionary(Flags=32),
                },
            ):
                font = _bare_font(**entries)
                if differences is None:
                    del font.data.Encoding
                else:
                    font.data.Encoding = pikepdf.Dictionary(
                        Differences=[200, Name.eacute]
                    )
                assert font.decode(b"'\xaeA") == '\u2019\ufb01A'
                assert font.encode('\u2019\ufb01A') == b"'\xaeA"

    @pytest.mark.parametrize(
        'entries',
        [
            {'BaseFont': '/Symbol'},
            {'BaseFont': '/Other'},
            {'embedded': True},
        ],
    )
    def test_unknown_built_in_encoding(self, entries):
        font = _bare_font()
        if 'BaseFont' in entries:
            font.data.BaseFont = Name(entries['BaseFont'])
        else:
            font.data.FontDescriptor = pikepdf.Dictionary(Flags=32, FontFile3=1)
        del font.data.Encoding
        with pytest.raises(NotImplementedError):
            font.encode('A')
        with pytest.raises(NotImplementedError):
            font.decode(b'A')
        # With /Differences, ASCII is the best guess for the other codes
        font.data.Encoding = pikepdf.Dictionary(Differences=[200, Name.eacute])
        font = SimpleFont(font.data)
        assert font.encode('A\u00e9') == b'A\xc8'
        assert font.decode(b'A\xc8\xc9') == 'A\u00e9\ufffd'

    def test_lookalike_with_base_encoding(self):
        # WinAnsiEncoding cannot encode the increment sign at all
        font = _bare_font(
            Encoding=pikepdf.Dictionary(
                BaseEncoding=Name.WinAnsiEncoding, Differences=[200, Name.Delta]
            )
        )
        assert font.encode('\u2206') == b'\xc8'
        with pytest.raises(UnicodeEncodeError):
            font.encode('\u4e00')

    def test_unused_winansi_codes_are_bullets(self):
        assert _bare_font().decode(b'\x7f\x81\x95') == '\u2022' * 3

    def test_encode_returns_bytes(self):
        font = _bare_font(Encoding=pikepdf.Dictionary(Differences=[65, Name.B]))
        assert type(font.encode('B')) is bytes

    def test_standard_width_of_code_above_ascii(self):
        font = _bare_font(BaseFont=Name.Helvetica)
        del font.data.Encoding
        assert font.unscaled_char_width("'") == 191
        assert font.unscaled_char_width(0xAE) == 500


@pytest.mark.parametrize(
    'show',
    [
        lambda cs, s: cs.show_text(s),
        lambda cs, s: cs.show_text_line(s),
        lambda cs, s: cs.show_text_line_with_spacing(s, 0, 0),
        lambda cs, s: cs.show_text_with_kerning(b'A', -10, s),
    ],
)
def test_show_str_is_deprecated(show, recwarn):
    show(ContentStreamBuilder(), b'text')
    assert not recwarn.list
    with pytest.warns(DeprecationWarning, match='character codes') as record:
        show(ContentStreamBuilder(), 'text')
    assert record[0].filename == __file__


class TestFontMetricsConversionMode:
    """Font metrics are numbers to compute with, in either conversion mode."""

    def test_char_width_is_native(self, resources):
        with Pdf.open(resources / 'form_dd0293.pdf') as pdf:
            font = SimpleFont.load(Name('/ArialMT'), pdf.Root.AcroForm.DR)
            with pikepdf.implicit_conversion():
                implicit = font.unscaled_char_width('A')
            with pikepdf.explicit_conversion():
                explicit = font.unscaled_char_width('A')
                assert isinstance(explicit, (int, Decimal))
                # A Real would raise TypeError here rather than compute
                assert explicit * 2 == implicit * 2
            assert explicit == implicit

    @pytest.mark.parametrize('mode', ['implicit', 'explicit'])
    def test_metrics_are_decimal(self, resources, mode):
        """ascent, descent and unscaled_char_width are documented as Decimal.

        The PDF stores these as integers, which must not leak out as int.
        """
        with Pdf.open(resources / 'form_dd0293.pdf', conversion_mode=mode) as pdf:
            font = SimpleFont.load(Name('/ArialMT'), pdf.Root.AcroForm.DR)
            assert type(font.ascent) is Decimal
            assert type(font.descent) is Decimal
            assert type(font.unscaled_char_width('A')) is Decimal


class TestCharWidthOutsideWidthsRange:
    """Codes outside /FirstChar../LastChar use /MissingWidth, not /Widths."""

    @pytest.fixture
    def font(self):
        return SimpleFont(
            pikepdf.Dictionary(
                Type=Name.Font,
                Subtype=Name.Type1,
                BaseFont=Name.Test,
                Encoding=Name.WinAnsiEncoding,
                FirstChar=65,
                LastChar=67,
                Widths=[600, 700, 800],
                FontDescriptor=pikepdf.Dictionary(
                    Ascent=900, Descent=-200, MissingWidth=250
                ),
            )
        )

    @pytest.mark.parametrize('char', ['@', ' ', 'D'])
    def test_outside_range_uses_missing_width(self, font, char):
        assert font.unscaled_char_width(char) == 250

    def test_inside_range_uses_widths(self, font):
        assert [font.unscaled_char_width(c) for c in 'ABC'] == [600, 700, 800]

    @pytest.mark.parametrize('char', [64, b'@', 68, b'D'])
    def test_outside_range_int_and_bytes(self, font, char):
        assert font.unscaled_char_width(char) == 250

    def test_widths_longer_than_last_char(self, font):
        font.data.Widths = [600, 700, 800, 900]
        assert font.unscaled_char_width('D') == 250

    def test_no_missing_width_is_zero(self, font):
        del font.data.FontDescriptor.MissingWidth
        assert font.unscaled_char_width(64) == 0
        assert font.unscaled_char_width('A') == 600

    def test_unmappable_char_width_is_zero(self):
        font = SimpleFont(
            pikepdf.Dictionary(
                Type=Name.Font,
                Subtype=Name.Type1,
                BaseFont=Name.Test,
                Encoding=pikepdf.Dictionary(
                    Type=Name.Encoding,
                    Differences=[65, Name.A],
                ),
                FirstChar=65,
                LastChar=65,
                Widths=[600],
                FontDescriptor=pikepdf.Dictionary(MissingWidth=250),
            )
        )
        # encode() warns about and skips the unmappable character, so it
        # contributes no width, matching text_width().
        assert font.unscaled_char_width('A') == 600
        assert font.unscaled_char_width('é') == 0
        assert font.unscaled_char_width('') == 0
        assert font.unscaled_char_width(b'') == 0
        assert font.text_width('é', 12) == 0


class TestTextWidthSpacing:
    """Character and word spacing are unscaled text space, not glyph space."""

    @pytest.fixture
    def font(self):
        # Every glyph in range is 500/1000 em, so the arithmetic is easy to read:
        # at 12 pt each glyph advances 6 pt.
        return SimpleFont(
            pikepdf.Dictionary(
                Type=Name.Font,
                Subtype=Name.Type1,
                BaseFont=Name.Test,
                Encoding=Name.WinAnsiEncoding,
                FirstChar=32,
                LastChar=126,
                Widths=[500] * 95,
            )
        )

    def test_glyph_widths_alone(self, font):
        assert font.text_width('AB CD', 12) == 30

    def test_char_spacing_is_added_once_per_glyph(self, font):
        # 9.4.4: tx = ((w0 - Tj / 1000) * Tfs + Tc + Tw) * Th -- Tc is not
        # multiplied by the font size, so five glyphs add five times Tc.
        assert font.text_width('AB CD', 12, char_spacing=Decimal(2)) == 30 + 5 * 2

    def test_word_spacing_is_added_once_per_space(self, font):
        assert font.text_width('AB CD', 12, word_spacing=Decimal(3)) == 30 + 1 * 3

    def test_both_spacings_apply_to_the_space(self, font):
        # The space takes Tc as a glyph and Tw as a space.
        assert (
            font.text_width(
                'AB CD', 12, char_spacing=Decimal(2), word_spacing=Decimal(3)
            )
            == 30 + 5 * 2 + 1 * 3
        )

    def test_spacing_does_not_scale_with_font_size(self, font):
        # Doubling the font size doubles the glyph half and leaves Tc alone.
        at_12 = font.text_width('AB CD', 12, char_spacing=Decimal(2))
        at_24 = font.text_width('AB CD', 24, char_spacing=Decimal(2))
        assert at_12 == 30 + 10
        assert at_24 == 60 + 10

    def test_negative_char_spacing_tightens(self, font):
        assert font.text_width('AB CD', 12, char_spacing=Decimal(-1)) == 30 - 5

    def test_empty_string_is_zero(self, font):
        assert (
            font.text_width('', 12, char_spacing=Decimal(2), word_spacing=Decimal(3))
            == 0
        )


def _bare_font(**kwargs):
    entries = dict(
        Type=Name.Font,
        Subtype=Name.Type1,
        BaseFont=Name.Test,
        Encoding=Name.WinAnsiEncoding,
    )
    return SimpleFont(pikepdf.Dictionary(**(entries | kwargs)))


@pytest.mark.parametrize('mode', ['implicit', 'explicit'])
class TestStandardFontWidths:
    """The standard 14 fonts have known widths, which a file may leave out."""

    @pytest.fixture(autouse=True)
    def _conversion_mode(self, mode):
        ctx = (
            pikepdf.explicit_conversion()
            if mode == 'explicit'
            else pikepdf.implicit_conversion()
        )
        with ctx:
            yield

    @pytest.mark.parametrize(
        'base_font, width',
        [
            ('Helvetica', 2278),
            ('Helvetica-Oblique', 2278),
            ('Helvetica-Bold', 2445),
            ('Times-Roman', 2222),
            ('Times-Bold', 2278),
            ('Times-Italic', 2222),
            ('Times-BoldItalic', 2278),
            ('Courier', 3000),
            ('Courier-BoldOblique', 3000),
        ],
    )
    def test_without_widths(self, base_font, width):
        font = _bare_font(BaseFont=Name('/' + base_font))
        assert font.text_width('Hello', 1000) == width

    @pytest.mark.parametrize(
        'encoding', [Name.WinAnsiEncoding, Name.MacRomanEncoding, None]
    )
    def test_accents_depend_on_the_encoding(self, encoding):
        font = _bare_font(BaseFont=Name.Helvetica)
        if encoding is None:
            del font.data.Encoding
            # In StandardEncoding, this code has the wider curly quote
            assert font.unscaled_char_width(b"'") == 222
            assert font.unscaled_char_width(b'\xe6') == 0
        else:
            font.data.Encoding = encoding
            assert font.unscaled_char_width("'") == 191
            assert font.unscaled_char_width('æ') == 889
            assert font.unscaled_char_width('—') == 1000

    def test_differences(self):
        font = _bare_font(
            BaseFont=Name.Helvetica,
            Encoding=pikepdf.Dictionary(
                BaseEncoding=Name.WinAnsiEncoding,
                Differences=[1, Name.W, ord('i'), Name.M, Name.unknown],
            ),
        )
        assert font.unscaled_char_width(1) == 944
        assert font.unscaled_char_width(b'i') == 833
        assert font.unscaled_char_width(b'j') == 0
        assert font.unscaled_char_width(b'k') == 500

    def test_widths_of_the_file_win(self):
        font = _bare_font(BaseFont=Name.Helvetica, FirstChar=65, Widths=[600])
        assert font.unscaled_char_width('A') == 600
        assert font.unscaled_char_width('B') == 0

    @pytest.mark.parametrize('encoding', [Name.WinAnsiEncoding, None])
    @pytest.mark.parametrize('code', [-1, 256])
    def test_not_a_code(self, encoding, code):
        font = _bare_font(BaseFont=Name.Helvetica)
        if encoding is None:
            del font.data.Encoding
        assert font.unscaled_char_width(code) == 0
        font.data.FontDescriptor = pikepdf.Dictionary(MissingWidth=250)
        assert font.unscaled_char_width(code) == 250

    def test_symbol_is_not_text(self):
        assert _bare_font(BaseFont=Name.Symbol).unscaled_char_width('A') == 0


@pytest.mark.parametrize('mode', ['implicit', 'explicit'])
class TestMalformedFontDictionary:
    """Missing or wrongly typed font entries fall back instead of raising."""

    @pytest.fixture(autouse=True)
    def _conversion_mode(self, mode):
        ctx = (
            pikepdf.explicit_conversion()
            if mode == 'explicit'
            else pikepdf.implicit_conversion()
        )
        with ctx:
            yield

    def test_no_font_descriptor(self):
        font = _bare_font()
        assert font.unscaled_char_width('A') == 0
        assert font.leading == 0
        assert font.ascent is None
        assert font.descent is None

    def test_no_font_descriptor_outside_widths(self):
        font = _bare_font(FirstChar=65, LastChar=65, Widths=[600])
        assert font.unscaled_char_width('A') == 600
        assert font.unscaled_char_width('@') == 0

    def test_font_descriptor_not_a_dictionary(self):
        font = _bare_font(FontDescriptor=Name.Bogus)
        assert font.unscaled_char_width('A') == 0
        assert font.leading == 0
        assert font.ascent is None

    def test_font_descriptor_non_numeric_entries(self):
        font = _bare_font(
            FontDescriptor=pikepdf.Dictionary(
                Ascent=Name.X, Descent='y', Leading=Name.Z, MissingWidth=Name.W
            )
        )
        assert font.ascent is None
        assert font.descent is None
        assert font.leading == 0
        assert font.unscaled_char_width('A') == 0

    def test_widths_not_an_array(self):
        font = _bare_font(
            FirstChar=65,
            Widths=Name.Bogus,
            FontDescriptor=pikepdf.Dictionary(MissingWidth=250),
        )
        assert font.unscaled_char_width('A') == 250

    def test_widths_entry_non_numeric(self):
        font = _bare_font(
            FirstChar=65,
            Widths=[Name.X, 700],
            FontDescriptor=pikepdf.Dictionary(MissingWidth=250),
        )
        assert font.unscaled_char_width('A') == 250
        assert font.unscaled_char_width('B') == 700

    def test_first_char_non_numeric(self):
        font = _bare_font(
            FirstChar=Name.X,
            Widths=[600],
            FontDescriptor=pikepdf.Dictionary(MissingWidth=250),
        )
        assert font.unscaled_char_width('A') == 250

    def test_load_without_font_resources(self):
        with pytest.raises(LookupError):
            SimpleFont.load(Name.F1, pikepdf.Dictionary())

    def test_load_font_resources_not_a_dictionary(self):
        with pytest.raises(LookupError):
            SimpleFont.load(Name.F1, pikepdf.Dictionary(Font=Name.Bogus))

    def test_differences_map_skips_bad_entries(self):
        font = _bare_font(
            Encoding=pikepdf.Dictionary(
                Differences=[65, Name.B, 'junk', Name.C, 1.5, Name.D]
            )
        )
        # 'junk' and 1.5 are neither a code nor a glyph name; skip them
        assert font.encode('BCD') == b'ABC'


class TestContentStreamBuilder:
    def test_init(self):
        builder = ContentStreamBuilder()
        assert isinstance(builder.build(), bytes)

    def test_append(self):
        builder = ContentStreamBuilder()
        builder.push()
        assert builder.build() == b'q\n'

    def test_extend(self):
        builder1 = ContentStreamBuilder()
        builder2 = ContentStreamBuilder()
        builder2.push()
        builder1.extend(builder2)
        assert builder1.build() == b'q\n'

    @pytest.mark.parametrize(
        'method,args_factory,operator',
        [
            # Use lambdas for args containing pikepdf objects (Matrix, Name)
            # so they are constructed at test time, not at module collection
            # time (which would create persistent instances that nanobind
            # reports as shutdown leaks).
            (ContentStreamBuilder.push, lambda: (), 'q'),
            (ContentStreamBuilder.pop, lambda: (), 'Q'),
            (ContentStreamBuilder.cm, lambda: (Matrix(),), 'cm'),
            (
                ContentStreamBuilder.begin_marked_content_proplist,
                lambda: (Name.Test, 42),
                'BDC',
            ),
            (ContentStreamBuilder.end_marked_content, lambda: (), 'EMC'),
            (ContentStreamBuilder.begin_marked_content, lambda: (Name.Foo,), 'BMC'),
            (ContentStreamBuilder.begin_text, lambda: (), 'BT'),
            (ContentStreamBuilder.end_text, lambda: (), 'ET'),
            (ContentStreamBuilder.set_text_font, lambda: (Name.Test, 12), 'Tf'),
            (ContentStreamBuilder.set_text_font, lambda: (Name.Test, 12.5), 'Tf'),
            (
                ContentStreamBuilder.set_text_font,
                lambda: (Name.Test, Decimal('12.5')),
                'Tf',
            ),
            (ContentStreamBuilder.set_text_char_spacing, lambda: (1,), 'Tc'),
            (ContentStreamBuilder.set_text_char_spacing, lambda: (0.5,), 'Tc'),
            (ContentStreamBuilder.set_text_char_spacing, lambda: (Decimal('1'),), 'Tc'),
            (ContentStreamBuilder.set_text_word_spacing, lambda: (1,), 'Tw'),
            (ContentStreamBuilder.set_text_word_spacing, lambda: (0.5,), 'Tw'),
            (ContentStreamBuilder.set_text_word_spacing, lambda: (Decimal('1'),), 'Tw'),
            (ContentStreamBuilder.set_text_leading, lambda: (13,), 'TL'),
            (ContentStreamBuilder.set_text_leading, lambda: (13.5,), 'TL'),
            (ContentStreamBuilder.set_text_leading, lambda: (Decimal('13.5'),), 'TL'),
            (ContentStreamBuilder.set_text_matrix, lambda: (Matrix(),), "Tm"),
            (ContentStreamBuilder.set_text_rendering, lambda: (3,), "Tr"),
            (ContentStreamBuilder.set_text_horizontal_scaling, lambda: (100.0,), "Tz"),
            (
                ContentStreamBuilder.show_text_with_kerning,
                lambda: (b'A', 120, b'W', 120, b'A', 95, b'Y'),
                "TJ",
            ),
            (ContentStreamBuilder.show_text_line, lambda: (b'hello world',), "'"),
            (
                ContentStreamBuilder.show_text_line_with_spacing,
                lambda: (b'hello world', 0.25, 0.25),
                '"',
            ),
            (ContentStreamBuilder.move_cursor, lambda: (1, 2), "Td"),
            (ContentStreamBuilder.move_cursor_new_line, lambda: (), "T*"),
            (ContentStreamBuilder.stroke, lambda: (), "S"),
            (ContentStreamBuilder.stroke_and_close, lambda: (), "s"),
            (ContentStreamBuilder.fill, lambda: (), "f"),
            (ContentStreamBuilder.append_rectangle, lambda: (10, 10, 40, 40), "re"),
            (ContentStreamBuilder.set_stroke_color, lambda: (1, 0, 1), "RG"),
            (ContentStreamBuilder.set_fill_color, lambda: (0, 1, 0), "rg"),
            (ContentStreamBuilder.set_line_width, lambda: (5,), "w"),
            (ContentStreamBuilder.line, lambda: (1, 2, 3, 4), "l"),
            (ContentStreamBuilder.set_dashes, lambda: (), "d"),
            (ContentStreamBuilder.set_dashes, lambda: (1,), "d"),
            (ContentStreamBuilder.set_dashes, lambda: ([1, 2], 1), "d"),
            (ContentStreamBuilder.draw_xobject, lambda: (Name.X,), "Do"),
        ],
    )
    def test_operators(self, method, operator, args_factory):
        builder = ContentStreamBuilder()
        method(builder, *args_factory())
        assert builder.build().endswith(Operator(operator).unparse() + b'\n')

    @pytest.mark.parametrize(
        "args, array, phase",
        [
            ((), [], 0),
            ((3,), [3], 0),
            ((3, 2), [3, 2], 0),
            ((Decimal('1.5'),), [Decimal('1.5')], 0),
            ((Decimal('1.5'), 1), [Decimal('1.5'), 1], 0),
            (([3, 2], 1), [3, 2], 1),
        ],
    )
    def test_set_dashes(self, args, array, phase):
        builder = ContentStreamBuilder()
        builder.set_dashes(*args)
        with pikepdf.new() as pdf:
            stream = pdf.make_stream(builder.build())
            ((operands, operator),) = pikepdf.parse_content_stream(stream)
        assert operator == Operator('d')
        assert list(operands[0]) == array
        assert operands[1] == phase


class TestCanvas:
    def test_basic(self):
        canvas = Canvas(page_size=(100, 100))
        assert canvas.page_size == (100, 100)
        with canvas.do.save_state(cm=Matrix().scaled(2, 2)):
            canvas.do.stroke_color(Color(1, 0, 0, 1)).line_width(2).dashes(1, 1).line(
                0, 0, 10, 10
            )
            canvas.do.fill_color(Color(0, 1, 0, 1)).rect(
                10, 10, 10, 10, fill=False
            ).rect(10, 10, 5, 5, fill=True)
        pdf = canvas.to_pdf()
        assert len(pdf.pages) == 1
        pdf.check_pdf_syntax()

    def test_line_is_not_closed(self):
        canvas = Canvas(page_size=(100, 100))
        canvas.do.dashes(3).line(0, 5, 60, 5)
        with canvas.to_pdf() as pdf:
            operators = [
                str(op) for _, op in pikepdf.parse_content_stream(pdf.pages[0])
            ]
        # Closing the path would draw dashes over the gaps.
        assert operators == ['q', 'd', 'm', 'l', 'S', 'Q']

    def test_image(self, resources):
        canvas = Canvas(page_size=(400, 100))
        canvas.do.draw_image(resources / 'pink-palette-icc.png', 0, 0, 100, 100)
        im = Image.open(resources / 'pink-palette-icc.png')
        canvas.do.draw_image(im.convert('1'), 100, 0, 100, 100)
        canvas.do.draw_image(im.convert('L'), 200, 0, 100, 100)
        canvas.do.draw_image(im.convert('RGB'), 300, 0, 100, 100)

        pdf = canvas.to_pdf()
        pdf.check_pdf_syntax()

    def test_draw_image_captures_pixels_before_export(self):
        canvas = Canvas(page_size=(20, 10))
        image = Image.new('L', (2, 2), 10)
        canvas.do.draw_image(image, 0, 0, 10, 10)
        image.paste(20, (0, 0, 2, 2))
        canvas.do.draw_image(image, 10, 0, 10, 10)
        image.close()

        with canvas.to_pdf() as pdf:
            page = pdf.pages[0]
            images = [
                page.Resources.XObject[args[0]].read_bytes()
                for args, op in pikepdf.parse_content_stream(page)
                if str(op) == 'Do'
            ]
            assert images == [bytes([10]) * 4, bytes([20]) * 4]

    def test_failed_image_restores_graphics_state(self, tmp_path):
        canvas = Canvas(page_size=(100, 100))
        with pytest.raises(FileNotFoundError):
            canvas.do.draw_image(tmp_path / 'missing.png', 10, 20, 30, 40)
        canvas.do.rect(0, 0, 5, 5, fill=True)

        with canvas.to_pdf() as pdf:
            operators = [
                str(op) for _, op in pikepdf.parse_content_stream(pdf.pages[0])
            ]
        # Restore the image transform before drawing the rectangle.
        assert operators == ['q', 'q', 'cm', 'Q', 're', 'f', 'Q']

    def test_text(self):
        hello_msg = 'Hello, World!'
        hello_arabic = 'مرحبا بالعالم'
        canvas = Canvas(page_size=(100, 100))

        text = Text()
        text.font(Name.Helvetica, 12).render_mode(1).text_transform(
            Matrix().translated(10, 10)
        ).horiz_scale(110).move_cursor(10, 10).show(hello_msg)

        # This is cheating! We're using one of the 14 base PDF fonts for a quick
        # test. If the resulting PDF is viewed, the result will not be in Arabic.
        # This does not properly register the font. The point of this test is
        # to ensure that the content stream is properly encoded.
        rtltext = Text(TextDirection.RTL)
        rtltext.font(Name.Helvetica, 12).render_mode(0).text_transform(
            Matrix().translated(10, 10)
        ).move_cursor(50, 50).show(hello_arabic)

        canvas.do.stroke_color(BLACK).draw_text(text)
        canvas.do.fill_color(BLACK).draw_text(rtltext)
        canvas.add_font(Name.Helvetica, Helvetica())
        pdf = canvas.to_pdf()
        pdf.check_pdf_syntax()

        for msg in [hello_msg, hello_arabic]:
            # str -> UTF-16 big endian bytes -> hex encoded str -> hex bytes
            hex_bytes = msg.encode('utf-16be').hex().encode('ascii')
            assert hex_bytes in pdf.pages[0].Contents.read_bytes()

    @pytest.mark.parametrize('previews', [1, 2])
    def test_preview_preserves_drawing_state(self, previews):
        def draw_canvas(preview_count):
            canvas = Canvas(page_size=(100, 100))
            canvas.do.cm(Matrix().translated(20, 0))
            canvas.do.fill_color(Color(1, 0, 0, 1)).rect(0, 0, 5, 5, fill=True)
            for _ in range(preview_count):
                with canvas.to_pdf() as snapshot:
                    snapshot.check_pdf_syntax()
            canvas.do.rect(10, 10, 5, 5, fill=True)
            with canvas.to_pdf() as final:
                return final.pages[0].Contents.read_bytes()

        # Taking intermediate snapshots must not insert graphics-state
        # resets, which would lose the current transform and fill color.
        assert draw_canvas(previews) == draw_canvas(0)

    def test_stack_abuse(self, caplog):
        canvas = Canvas(page_size=(100, 100))
        canvas.do.pop().pop()
        canvas.to_pdf()
        assert "Graphics state stack is not empty when page saved" in caplog.text
