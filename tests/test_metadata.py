# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: CC0-1.0

from __future__ import annotations

import logging
import os
import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from conftest import skip_if_ci, skip_if_pypy
from hypothesis import assume, example, given, settings
from hypothesis import strategies as st
from hypothesis.strategies import integers
from lxml.etree import XMLSyntaxError

import pikepdf
from pikepdf import Dictionary, Name, PasswordError, Pdf, Stream, XmpTypeWarning
from pikepdf.models.metadata import (
    XMP_NS_DC,
    XMP_NS_PDF,
    XMP_NS_XMP,
    DateConverter,
    PdfMetadata,
    XmpDocument,
    decode_pdf_date,
)

# pylint: disable=redefined-outer-name,pointless-statement


@pytest.fixture
def libxmp_meta():
    try:
        libxmp = pytest.importorskip('libxmp')
    except Exception as e:  # pylint: disable=broad-except
        # libxmp raises a nonstandard exception sometimes so the standard
        # pytest.importorskip doesn't trap it *irritated sigh*.
        pytest.skip(str(e))
    return libxmp.XMPMeta


@pytest.fixture
def vera(resources):
    # Has XMP but no docinfo
    with Pdf.open(resources / 'veraPDF test suite 6-2-10-t02-pass-a.pdf') as pdf:
        yield pdf


@pytest.fixture
def graph(resources):
    # Has XMP and docinfo, all standard format XMP
    with Pdf.open(resources / 'graph.pdf') as pdf:
        yield pdf


@pytest.fixture
def sandwich(resources):
    # Has XMP, docinfo, <?adobe-xap-filters esc="CRLF"?>, shorthand attribute XMP
    with Pdf.open(resources / 'sandwich.pdf') as pdf:
        yield pdf


@pytest.fixture
def trivial(resources):
    # Has no XMP or docinfo
    with Pdf.open(resources / 'pal-1bit-trivial.pdf') as pdf:
        yield pdf


@pytest.fixture
def invalid_creationdate(resources):
    # Has nuls in docinfo, old PDF
    with Pdf.open(resources / 'invalid_creationdate.pdf') as pdf:
        yield pdf


def test_lowlevel(sandwich):
    meta = sandwich.open_metadata()
    assert meta._qname('pdf:Producer') == '{http://ns.adobe.com/pdf/1.3/}Producer'
    assert (
        meta._prefix_from_uri('{http://ns.adobe.com/pdf/1.3/}Producer')
        == 'pdf:Producer'
    )
    assert 'pdf:Producer' in meta
    assert '{http://ns.adobe.com/pdf/1.3/}Producer' in meta
    assert 'xmp:CreateDate' in meta
    assert meta['xmp:ModifyDate'].startswith('2017')
    assert len(meta) > 0
    assert meta['dc:title'] == 'Untitled'

    assert 'pdf:invalid' not in meta
    assert '{http://ns.adobe.com/pdf/1.3/}invalid' not in meta
    with pytest.raises(TypeError):
        assert ['hi'] in meta

    with pytest.raises(KeyError):
        meta['dc:invalid']
    with pytest.raises(KeyError):
        meta['{http://ns.adobe.com/pdf/1.3/}invalid']
    with pytest.raises(KeyError):
        meta['{http://invalid.com/ns/}doublyinvalid']


def test_no_info(vera, outdir):
    assert vera.trailer.get('/Info') is None, 'need a test file with no /Info'

    assert len(vera.docinfo) == 0
    creator = 'pikepdf test suite'
    vera.docinfo['/Creator'] = creator
    assert vera.docinfo.is_indirect, "/Info must be an indirect object"
    vera.save(outdir / 'out.pdf')

    with Pdf.open(outdir / 'out.pdf') as new:
        assert new.docinfo['/Creator'] == creator


def test_update_info(graph, outdir):
    new_title = '我敢打赌，你只是想看看这意味着什么'
    graph.docinfo['/Title'] = new_title
    graph.save(outdir / 'out.pdf')

    with Pdf.open(outdir / 'out.pdf') as new:
        assert new.docinfo['/Title'] == new_title
        assert graph.docinfo['/Author'] == new.docinfo['/Author']

        with pytest.raises(ValueError):
            new.docinfo = Dictionary({'/Keywords': 'bob'})

        new.docinfo = new.make_indirect(Dictionary({'/Keywords': 'bob'}))
        assert new.docinfo.is_indirect, "/Info must be an indirect object"


def test_copy_info(vera, graph, outdir):
    vera.docinfo = vera.copy_foreign(graph.docinfo)  # vera has no docinfo
    assert vera.docinfo.is_indirect, "/Info must be an indirect object"
    vera.save(outdir / 'out.pdf')


def test_del_info(graph, outpdf):
    assert Name.Info in graph.trailer
    del graph.docinfo
    assert Name.Info not in graph.trailer
    graph.save(outpdf)
    with Pdf.open(outpdf) as new:
        assert Name.Info not in new.trailer


def test_add_new_xmp_and_mark(trivial):
    with trivial.open_metadata(
        set_pikepdf_as_editor=False, update_docinfo=False
    ) as xmp_view:
        assert not xmp_view

    with trivial.open_metadata(update_docinfo=False) as xmp:
        assert not xmp  # No changes at this point
    del xmp

    print(trivial.Root.Metadata.read_bytes())

    with trivial.open_metadata(update_docinfo=False) as xmp:
        assert xmp['pdf:Producer'] == 'pikepdf ' + pikepdf.__version__
        assert 'xmp:MetadataDate' in xmp


def test_update_docinfo(vera):
    with vera.open_metadata(set_pikepdf_as_editor=False, update_docinfo=True) as xmp:
        pass
    assert xmp['pdf:Producer'] == vera.docinfo[Name.Producer]
    assert xmp['xmp:CreatorTool'] == vera.docinfo[Name.Creator]
    assert xmp['dc:creator'][0] == vera.docinfo[Name.Author]

    # Test delete propagation
    with vera.open_metadata(set_pikepdf_as_editor=False, update_docinfo=True) as xmp:
        del xmp['dc:creator']
        with pytest.raises(KeyError, match='dc:nonexistent'):
            del xmp['dc:nonexistent']
    assert 'dc:creator' not in xmp
    assert Name.Author not in vera.docinfo


@pytest.mark.parametrize(
    'filename', list((Path(__file__).parent / 'resources').glob('*.pdf'))
)
@pytest.mark.filterwarnings('error::pikepdf.XmpTypeWarning')
def test_roundtrip(filename):
    try:
        with Pdf.open(filename) as pdf:
            with pdf.open_metadata() as xmp:
                for k in xmp.keys():
                    if 'Date' not in k:
                        # Keep the property's container type: a list for
                        # rdf:Seq, a set for rdf:Bag, a str otherwise.
                        old = xmp[k]
                        xmp[k] = (
                            type(old)(['A']) if isinstance(old, (list, set)) else 'A'
                        )
            assert '<?xpacket' not in str(xmp)
    except PasswordError:
        return


def test_build_metadata(trivial, graph, outdir):
    with trivial.open_metadata(set_pikepdf_as_editor=False) as xmp:
        xmp.load_from_docinfo(graph.docinfo)
    trivial.save(outdir / 'tmp.pdf')

    with pikepdf.open(outdir / 'tmp.pdf') as pdf:
        assert pdf.Root.Metadata.Type == Name.Metadata
        assert pdf.Root.Metadata.Subtype == Name.XML
        with pdf.open_metadata(set_pikepdf_as_editor=False) as xmp:
            # trivial has no XMP, so its own DocumentInfo is kept
            assert xmp['pdf:Producer'] == 'img2pdf 0.2.4'
            xmp_date = xmp['xmp:CreateDate']
            docinfo_date = decode_pdf_date(trivial.docinfo[Name.CreationDate])
            assert xmp_date == docinfo_date.isoformat()


def test_python_xmp_validate_add(trivial, libxmp_meta):
    with trivial.open_metadata() as xmp:
        xmp['dc:creator'] = ['Bob', 'Doug']
        xmp['dc:title'] = 'Title'
        xmp['dc:publisher'] = {'Mackenzie'}

    xmp_str = str(xmp).replace('\n', '')
    assert '<rdf:Seq><rdf:li>Bob</rdf:li><rdf:li>Doug</rdf:li>' in xmp_str
    assert '<rdf:Bag><rdf:li>Mackenzie</rdf:li>' in xmp_str

    xmpmeta = libxmp_meta(xmp_str=str(xmp))
    DC = XMP_NS_DC
    assert xmpmeta.does_array_item_exist(DC, 'creator', 'Bob')
    assert xmpmeta.does_array_item_exist(DC, 'creator', 'Doug')
    assert xmpmeta.get_localized_text(DC, 'title', None, 'x-default') == 'Title'
    assert xmpmeta.does_array_item_exist(DC, 'publisher', 'Mackenzie')


def test_python_xmp_validate_change_list(graph, libxmp_meta):
    with graph.open_metadata() as xmp:
        assert 'dc:creator' in xmp
        xmp['dc:creator'] = ['Dobby', 'Kreacher']
    assert str(xmp)
    xmpmeta = libxmp_meta(xmp_str=str(xmp))
    DC = XMP_NS_DC
    assert xmpmeta.does_array_item_exist(DC, 'creator', 'Dobby')
    assert xmpmeta.does_array_item_exist(DC, 'creator', 'Kreacher')


def test_python_xmp_validate_change(sandwich, libxmp_meta):
    with sandwich.open_metadata() as xmp:
        assert 'xmp:CreatorTool' in xmp
        xmp['xmp:CreatorTool'] = 'Creator'  # Exists as a xml tag text
        xmp['pdf:Producer'] = 'Producer'  # Exists as a tag node
    assert str(xmp)
    xmpmeta = libxmp_meta(xmp_str=str(xmp))
    assert xmpmeta.does_property_exist(XMP_NS_XMP, 'CreatorTool')
    assert xmpmeta.does_property_exist(XMP_NS_PDF, 'Producer')


def test_decode_pdf_date():
    VALS = [
        ('20160220040559', datetime(2016, 2, 20, 4, 5, 59)),
        ("20180101010101Z00'00'", datetime(2018, 1, 1, 1, 1, 1, tzinfo=UTC)),
        ("20180101010101Z00'00", datetime(2018, 1, 1, 1, 1, 1, tzinfo=UTC)),
        ("20180101010101Z", datetime(2018, 1, 1, 1, 1, 1, tzinfo=UTC)),
        ("20180101010101+0000", datetime(2018, 1, 1, 1, 1, 1, tzinfo=UTC)),
        (
            "20180101010101+0100",
            datetime(2018, 1, 1, 1, 1, 1, tzinfo=timezone(timedelta(hours=1))),
        ),
        ('D:20180101010101Z\0', datetime(2018, 1, 1, 1, 1, 1, tzinfo=UTC)),
        ('D:20180101010101Z ', datetime(2018, 1, 1, 1, 1, 1, tzinfo=UTC)),
        ('D:20180101010101Z\r\n', datetime(2018, 1, 1, 1, 1, 1, tzinfo=UTC)),
        ('D:20180101010101Z\t', datetime(2018, 1, 1, 1, 1, 1, tzinfo=UTC)),
        ('D:20180101010101Z\f', datetime(2018, 1, 1, 1, 1, 1, tzinfo=UTC)),
        (' D:20180101010101Z', datetime(2018, 1, 1, 1, 1, 1, tzinfo=UTC)),
    ]
    for s, d in VALS:
        assert decode_pdf_date(s) == d


def test_decode_pdf_date_optional_fields():
    """Every field after the year of a PDF date is optional."""
    minus8 = timezone(timedelta(hours=-8))
    VALS = [
        ('D:2020', datetime(2020, 1, 1)),
        ('D:202003', datetime(2020, 3, 1)),
        ('D:2020010112', datetime(2020, 1, 1, 12)),
        ('D:202001011230', datetime(2020, 1, 1, 12, 30)),
        ('D:202001011230Z', datetime(2020, 1, 1, 12, 30, tzinfo=UTC)),
        ("D:20200101120000-08'", datetime(2020, 1, 1, 12, tzinfo=minus8)),
        ('D:20200101120000-08', datetime(2020, 1, 1, 12, tzinfo=minus8)),
        ("D:20200101120000-08'00'", datetime(2020, 1, 1, 12, tzinfo=minus8)),
    ]
    for s, d in VALS:
        assert decode_pdf_date(s) == d


def test_decode_pdf_date_invalid():
    for bad in ['D:20201301', 'D:20200132', 'D:2020010125', 'D:20', 'garbage']:
        with pytest.raises(ValueError):
            decode_pdf_date(bad)


def test_xmp_date_trailing_whitespace_docinfo_from_xmp():
    assert (
        DateConverter.docinfo_from_xmp('2020-01-02T03:04:05Z\n')
        == "D:20200102030405+00'00"
    )


def test_set_property_stored_as_simple_text():
    """Setting a property that was stored as plain text must replace the text."""
    xmp = b"""<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about="uuid:1" xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:title>Old</dc:title><dc:creator>Bob</dc:creator>
</rdf:Description></rdf:RDF></x:xmpmeta><?xpacket end="w"?>"""
    pdf = pikepdf.new()
    pdf.Root.Metadata = pdf.make_stream(xmp)
    with pdf.open_metadata(set_pikepdf_as_editor=False) as meta:
        meta['dc:title'] = 'New'
        meta['dc:creator'] = ['Alice']
    meta = pdf.open_metadata()
    assert meta['dc:title'] == 'New'
    assert meta['dc:creator'] == ['Alice']
    assert b'Old' not in pdf.Root.Metadata.read_bytes()
    assert str(pdf.docinfo.Title) == 'New'


def test_date_docinfo_from_xmp():
    VALS = [
        ('2018-12-04T03:02:01', "D:20181204030201"),
        ('2018-12-15T07:36:43Z', "D:20181215073643+00'00"),
        ('2018-12-04T03:02:01-01:00', "D:20181204030201-01'00"),
    ]
    for xmp_val, docinfo_val in VALS:
        assert DateConverter.docinfo_from_xmp(xmp_val) == docinfo_val


def test_xmp_date_forms_docinfo_from_xmp():
    """Every form in XMP Specification Part 1, 8.2.1.2, converts to DocumentInfo."""
    VALS = [
        ('2018-12-04', "D:20181204"),
        ('2018-12-04T03:02Z', "D:20181204030200+00'00"),
        ('2018-12-04T03:02:01.5Z', "D:20181204030201+00'00"),
        ('2018-12-04T03:02:01.12-06:00', "D:20181204030201-06'00"),
        ('2018-12-04T03:02:01.1234567+05:30', "D:20181204030201+05'30"),
        ('2018-12-04T03:02:01-0600', "D:20181204030201-06'00"),
        ('2018-12-04T03:02:01.5', "D:20181204030201"),
    ]
    for xmp_val, docinfo_val in VALS:
        assert DateConverter.docinfo_from_xmp(xmp_val) == docinfo_val


def test_invalid_xmp_date_docinfo_from_xmp():
    for bad in ['not a date', '2018-13-04', '2018-12-04T25:00:00', '2018-12-04T']:
        with pytest.raises(ValueError):
            DateConverter.docinfo_from_xmp(bad)


def test_reduced_precision_date_docinfo_from_xmp():
    VALS = [
        ('2023', 'D:2023'),
        ('2023-11', 'D:202311'),
        ('1999', 'D:1999'),
        ('2000-01', 'D:200001'),
        ('2000-01-31', 'D:20000131'),
    ]
    for xmp_val, docinfo_val in VALS:
        assert DateConverter.docinfo_from_xmp(xmp_val) == docinfo_val


def test_reduced_precision_date_xmp_from_docinfo():
    VALS = [
        ('D:2023', '2023'),
        ('D:202311', '2023-11'),
        ('D:1999', '1999'),
        ('D:200001', '2000-01'),
        ('D:20000131', '2000-01-31'),
        ('D:202401 ', '2024-01'),
        (' D:2024\0', '2024'),
        ('D:20240131\r\n', '2024-01-31'),
    ]
    for docinfo_val, xmp_val in VALS:
        assert DateConverter.xmp_from_docinfo(docinfo_val) == xmp_val


@pytest.mark.parametrize(
    'docinfo_val, xmp_val',
    [
        ('D:202401 ', '2024-01'),
        (' D:20240102030405Z\f', '2024-01-02T03:04:05+00:00'),
    ],
)
def test_padded_date_docinfo_to_metadata(trivial, docinfo_val, xmp_val):
    trivial.docinfo[Name.CreationDate] = docinfo_val
    with trivial.open_metadata(update_docinfo=False) as meta:
        meta.load_from_docinfo(trivial.docinfo, raise_failure=True)
        assert meta['xmp:CreateDate'] == xmp_val


def test_invalid_reduced_precision_date_docinfo_from_xmp():
    for bad in ['2023-13', '2023-00', 'abcd', '2023-1x', '0000']:
        with pytest.raises(ValueError):
            DateConverter.docinfo_from_xmp(bad)


def test_invalid_reduced_precision_date_xmp_from_docinfo():
    for bad in ['D:202313', 'D:202300', 'D:20230230', 'D:0000']:
        with pytest.raises(ValueError):
            DateConverter.xmp_from_docinfo(bad)


def test_reduced_precision_date_trailing_whitespace_docinfo_from_xmp():
    assert DateConverter.docinfo_from_xmp('2023\n') == 'D:2023'
    assert DateConverter.docinfo_from_xmp('2023-11\n') == 'D:202311'
    assert DateConverter.docinfo_from_xmp('2023-11-30\n') == 'D:20231130'


def test_reduced_precision_date_roundtrip():
    VALS = ['2023', '2023-11', '1999', '2000-01', '2000-01-31']
    for xmp_date in VALS:
        pdf_date = DateConverter.docinfo_from_xmp(xmp_date)
        roundtrip = DateConverter.xmp_from_docinfo(pdf_date)
        assert roundtrip == xmp_date


def test_reduced_precision_date_in_metadata(trivial, outpdf):
    with trivial.open_metadata() as meta:
        meta['xmp:CreateDate'] = '2023'
    trivial.save(outpdf)

    with pikepdf.open(outpdf) as pdf:
        with pdf.open_metadata() as meta:
            assert meta['xmp:CreateDate'] == '2023'
        assert str(pdf.docinfo.get(Name.CreationDate, '')).startswith('D:2023')


def test_reduced_precision_date_year_month_in_metadata(trivial, outpdf):
    with trivial.open_metadata() as meta:
        meta['xmp:CreateDate'] = '2023-11'
    trivial.save(outpdf)

    with pikepdf.open(outpdf) as pdf:
        with pdf.open_metadata() as meta:
            assert meta['xmp:CreateDate'] == '2023-11'
        assert str(pdf.docinfo.get(Name.CreationDate, '')).startswith('D:202311')


@given(
    integers(-9999, 9999),
    integers(0, 99),
    integers(0, 99),
    integers(0, 99),
    integers(0, 99),
    integers(0, 99),
)
@example(1, 1, 1, 0, 0, 0)
def test_random_dates(year, month, day, hour, mins, sec):
    date_args = year, month, day, hour, mins, sec
    xmp = '{:04d}-{:02d}-{:02d}T{:02d}:{:02d}:{:02d}'.format(*date_args)
    docinfo = 'D:{:04d}{:02d}{:02d}{:02d}{:02d}{:02d}'.format(*date_args)

    try:
        converted = DateConverter.docinfo_from_xmp(xmp)
    except ValueError:
        pass
    else:
        assert converted == docinfo

    try:
        converted = DateConverter.xmp_from_docinfo(docinfo)
    except ValueError:
        pass
    else:
        assert converted == xmp


def test_bad_char_rejection(trivial):
    with trivial.open_metadata() as xmp:
        xmp['dc:description'] = 'Bad characters \x00 \x01 \x02'
        xmp['dc:creator'] = ['\ue001bad', '\ufff0bad']
    ET.fromstring(str(xmp))


def test_xpacket_generation(sandwich):
    xmpstr1 = sandwich.Root.Metadata.read_bytes()
    xpacket_begin = b'<?xpacket begin='
    xpacket_end = b'<?xpacket end='
    assert xmpstr1.startswith(xpacket_begin)

    with sandwich.open_metadata() as xmp:
        xmp['dc:creator'] = ['Foo']

    xmpstr2 = sandwich.Root.Metadata.read_bytes()
    assert xmpstr2.startswith(xpacket_begin)

    def only_one_substring(s, subs):
        return s.find(subs) == s.rfind(subs)

    assert only_one_substring(xmpstr2, xpacket_begin)
    assert only_one_substring(xmpstr2, xpacket_end)


def test_no_rdf_subtags(graph):
    xmp = graph.open_metadata()
    assert '{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Alt' not in xmp.keys()
    assert '{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Bag' not in xmp.keys()
    assert '{http://www.w3.org/1999/02/22-rdf-syntax-ns#}li' not in xmp.keys()


def test_remove_attribute_metadata(sandwich):
    with sandwich.open_metadata() as xmp:
        del xmp['pdfaid:part']
    assert 'pdfaid:part' not in xmp
    assert 'pdfaid:conformance' in xmp

    with sandwich.open_metadata() as xmp:
        del xmp['pdfaid:conformance']

    # Ensure the whole node was deleted
    assert not re.search(r'rdf:Description xmlns:[^\s]+ rdf:about=""/', str(xmp))


def test_docinfo_problems(sandwich, invalid_creationdate):
    sandwich.Root.Metadata = Stream(
        sandwich,
        b"""
        <?xpacket begin='\xc3\xaf\xc2\xbb\xc2\xbf' id='W5M0MpCehiHzreSzNTczkc9d'?>
        <?adobe-xap-filters esc="CRLF"?>
        <x:xmpmeta xmlns:x='adobe:ns:meta/' x:xmptk='XMP toolkit 2.9.1-13, framework 1.6'>
        <rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#' xmlns:iX='http://ns.adobe.com/iX/1.0/'>
        <rdf:Description rdf:about='uuid:873a76ba-4819-11f4-0000-5c5716666531' xmlns:pdf='http://ns.adobe.com/pdf/1.3/' pdf:Producer='GPL Ghostscript 9.26'/>
        <rdf:Description rdf:about='uuid:873a76ba-4819-11f4-0000-5c5716666531' xmlns:xmp='http://ns.adobe.com/xap/1.0/'><xmp:ModifyDate>2019-01-04T00:44:42-08:00</xmp:ModifyDate>
        <xmp:CreateDate>2019-01-04T00:44:42-08:00</xmp:CreateDate>
        <xmp:CreatorTool>Acrobat 4.0 Scan Plug-in for Windows&#0;</xmp:CreatorTool></rdf:Description>
        <rdf:Description rdf:about='uuid:873a76ba-4819-11f4-0000-5c5716666531' xmlns:xapMM='http://ns.adobe.com/xap/1.0/mm/' xapMM:DocumentID='uuid:873a76ba-4819-11f4-0000-5c5716666531'/>
        <rdf:Description rdf:about='uuid:873a76ba-4819-11f4-0000-5c5716666531' xmlns:dc='http://purl.org/dc/elements/1.1/' dc:format='application/pdf'><dc:title><rdf:Alt><rdf:li xml:lang='x-default'>Untitled</rdf:li></rdf:Alt></dc:title></rdf:Description>
        </rdf:RDF>
        </x:xmpmeta>
        """,
    )
    meta = sandwich.open_metadata()
    meta._load()  # File has invalid XML sequence &#0;
    with meta:
        with pytest.warns(UserWarning) as warned:
            meta.load_from_docinfo(invalid_creationdate.docinfo)
        assert 'could not be copied' in warned[0].message.args[0]
        with pytest.raises(ValueError):
            meta.load_from_docinfo(invalid_creationdate.docinfo, raise_failure=True)

    with pytest.warns(UserWarning) as warned:
        with meta as xmp:
            xmp['xmp:CreateDate'] = 'invalid date'
        assert 'could not be updated' in warned[0].message.args[0]


def test_docinfo_delete_missing(sandwich):
    with sandwich.open_metadata() as m:
        d = Dictionary(Creator="test creator")
        assert 'xmp:CreateDate' in m
        assert m['xmp:CreatorTool'] != 'test creator'
        m.load_from_docinfo(d, delete_missing=True)
        assert m['xmp:CreatorTool'] == 'test creator'
        assert 'xmp:CreateDate' not in m


@pytest.fixture
def docinfo_only():
    pdf = pikepdf.new()
    pdf.docinfo = pdf.make_indirect(
        Dictionary(
            Title="Old title",
            Creator="Chromium",
            Producer="Skia/PDF",
            CreationDate="D:20260101120000Z",
            ModDate="D:20260102120000Z",
        )
    )
    assert Name.Metadata not in pdf.Root
    return pdf


def test_edit_without_xmp_keeps_docinfo(docinfo_only):
    with docinfo_only.open_metadata() as meta:
        meta['dc:title'] = 'New title'

    docinfo = docinfo_only.docinfo
    assert str(docinfo.Title) == 'New title'
    assert str(docinfo.Creator) == 'Chromium'
    assert str(docinfo.CreationDate).startswith('D:20260101120000')
    assert str(docinfo.ModDate).startswith('D:20260102120000')
    assert docinfo_only.open_metadata()['xmp:CreatorTool'] == 'Chromium'


def test_empty_edit_without_xmp_keeps_docinfo(docinfo_only):
    with docinfo_only.open_metadata(set_pikepdf_as_editor=False):
        pass

    assert {str(k) for k in docinfo_only.docinfo.keys()} == {
        '/Title',
        '/Creator',
        '/Producer',
        '/CreationDate',
        '/ModDate',
    }


def test_delete_without_xmp_removes_docinfo(docinfo_only):
    with docinfo_only.open_metadata() as meta:
        del meta['xmp:CreatorTool']

    assert Name.Creator not in docinfo_only.docinfo
    assert str(docinfo_only.docinfo.Title) == 'Old title'


def test_edit_without_xmp_keeps_unconvertible_docinfo(docinfo_only):
    docinfo_only.docinfo.CreationDate = 'not a date'

    with pytest.warns(UserWarning, match='could not be copied'):
        with docinfo_only.open_metadata() as meta:
            meta['dc:title'] = 'New title'

    assert str(docinfo_only.docinfo.CreationDate) == 'not a date'


def test_read_without_xmp_does_not_load_docinfo(docinfo_only):
    assert 'dc:title' not in docinfo_only.open_metadata()


def test_edit_without_xmp_no_sync(docinfo_only):
    with docinfo_only.open_metadata(update_docinfo=False) as meta:
        meta['dc:title'] = 'New title'

    assert 'xmp:CreatorTool' not in docinfo_only.open_metadata()
    assert str(docinfo_only.docinfo.Title) == 'Old title'


def test_edit_with_empty_xmp_stream_keeps_docinfo(docinfo_only):
    docinfo_only.Root.Metadata = Stream(docinfo_only, b'')
    with docinfo_only.open_metadata() as meta:
        meta['dc:title'] = 'New title'

    assert str(docinfo_only.docinfo.Creator) == 'Chromium'


def test_reused_metadata_does_not_reseed(docinfo_only):
    meta = docinfo_only.open_metadata(set_pikepdf_as_editor=False)
    with meta:
        meta['xmp:CreatorTool'] = 'Edited'
    docinfo_only.docinfo.Creator = 'Changed behind our back'
    with meta:
        pass

    assert meta['xmp:CreatorTool'] == 'Edited'


def test_seed_without_xmp_does_not_warn_producer(docinfo_only, caplog):
    with caplog.at_level(logging.WARNING), docinfo_only.open_metadata() as meta:
        meta['dc:title'] = 'New title'

    assert 'pdf:Producer' not in caplog.text


def test_seed_failure_warning_points_at_with(docinfo_only):
    docinfo_only.docinfo.CreationDate = 'not a date'

    with pytest.warns(UserWarning, match='could not be copied') as record:
        with docinfo_only.open_metadata():
            pass

    assert record[0].filename == __file__


def test_present_bug_empty_tags(trivial):
    trivial.Root.Metadata = Stream(
        trivial,
        b"""
        <?xpacket begin='\xc3\xaf\xc2\xbb\xc2\xbf' id='W5M0MpCehiHzreSzNTczkc9d'?>
        <?adobe-xap-filters esc="CRLF"?>
        <x:xmpmeta xmlns:x='adobe:ns:meta/' x:xmptk='XMP toolkit 2.9.1-13, framework 1.6'>
        <rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#' xmlns:iX='http://ns.adobe.com/iX/1.0/'>
        <rdf:Description rdf:about=""><dc:creator xmlns:dc="http://purl.org/dc/elements/1.1/"><rdf:Seq><rdf:li/></rdf:Seq></dc:creator></rdf:Description>
        </rdf:RDF>
        </x:xmpmeta>
        """,
    )
    with trivial.open_metadata(update_docinfo=True) as meta:
        assert len(meta) > 0
    assert Name.Author not in trivial.docinfo


def test_wrong_xml(sandwich):
    sandwich.Root.Metadata = Stream(
        sandwich,
        b"""
        <test><xml>This is valid xml but not valid XMP</xml></test>
    """.strip(),
    )
    # With lazy loading removed, ValueError is raised immediately in open_metadata()
    with pytest.raises(ValueError, match='not XMP'):
        sandwich.open_metadata(strict=True)


def test_no_x_xmpmeta(trivial):
    trivial.Root.Metadata = Stream(
        trivial,
        b"""
        <?xpacket begin="\xef\xbb\xbf" id="W5M0MpCehiHzreSzNTczkc9d"?>
        <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
                xmlns:xmp="http://ns.adobe.com/xap/1.0/">
        <rdf:Description rdf:about=""
                        xmlns:pdfaid="http://www.aiim.org/pdfa/ns/id/"
                        xmlns:xmp="http://ns.adobe.com/xap/1.0/">
            <pdfaid:part>1</pdfaid:part>
            <pdfaid:conformance>A</pdfaid:conformance>
            <xmp:CreatorTool>Simple Scan 3.30.2</xmp:CreatorTool>
            <xmp:CreateDate>2019-02-05T07:08:46+01:00</xmp:CreateDate>
            <xmp:ModifyDate>2019-02-05T07:08:46+01:00</xmp:ModifyDate>
            <xmp:MetadataDate>2019-02-05T07:08:46+01:00</xmp:MetadataDate>
        </rdf:Description>
        </rdf:RDF>
        <?xpacket end="w"?>
    """.strip(),
    )

    with trivial.open_metadata() as xmp:
        assert xmp._get_rdf_root() is not None
        xmp['pdfaid:part'] = '2'
    assert xmp['pdfaid:part'] == '2'


@pytest.mark.parametrize(
    'xml',
    [
        (b"      \n   "),
        (b" <"),
        (
            b'<?xpacket begin="\xef\xbb\xbf" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
            b'<?xpacket end=""?>\n'
        ),
        (
            b'<?xpacket begin="" id=""?>\n'
            b'<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="">\n'
            b'</x:xmpmeta>\n'
            b'<?xpacket end=""?>\n'
        ),
    ],
)
def test_degenerate_xml_recoverable(trivial, xml):
    trivial.Root.Metadata = trivial.make_stream(xml)
    with trivial.open_metadata(strict=False) as xmp:
        xmp['pdfaid:part'] = '2'
    assert xmp['pdfaid:part'] == '2'

    with trivial.open_metadata(strict=True) as xmp:
        xmp['pdfaid:part'] = '5'


@settings(deadline=None)
@given(st.integers(min_value=1, max_value=1350))
@example(531)
@example(548)
@example(1154)
@example(1155)
@example(460)
@example(519)
@example(578)
@example(914)
@example(1195)
@example(1303)
@pytest.mark.filterwarnings('ignore:The DocumentInfo field')
def test_truncated_xml(resources, idx):
    with Pdf.open(resources / 'sandwich.pdf') as sandwich:
        data = sandwich.Root.Metadata.read_bytes()
        assume(idx < len(data))

        sandwich.Root.Metadata = sandwich.make_stream(data[0:idx])
        try:
            with sandwich.open_metadata(strict=True) as xmp:
                xmp['pdfaid:part'] = '5'
        except (XMLSyntaxError, AssertionError):
            pass

        with sandwich.open_metadata(strict=False) as xmp:
            for key in xmp:
                assert key in xmp
                xmp[key]
            xmp['pdfaid:part'] = '7'


def test_pdf_version_update(graph, outdir, libxmp_meta):
    def get_xmp_version(filename):
        with pikepdf.open(filename) as pdf:
            meta = pdf.open_metadata()
            xmp = libxmp_meta(xmp_str=str(meta))
            try:
                return xmp.get_property('http://ns.adobe.com/pdf/1.3/', 'PDFVersion')
            except Exception:
                return ''

    # We don't update PDFVersion unless it is present, even if we change the PDF version
    graph.save(
        outdir / 'empty_xmp_pdfversion.pdf',
        force_version='1.7',
        fix_metadata_version=True,
    )
    assert get_xmp_version(outdir / 'empty_xmp_pdfversion.pdf') == ''

    # Add PDFVersion field for remaining tests
    with graph.open_metadata() as m:
        m['pdf:PDFVersion'] = graph.pdf_version

    # Confirm we don't update the field when the flag is false
    graph.save(
        outdir / 'inconsistent_version.pdf',
        force_version='1.6',
        fix_metadata_version=False,
    )
    assert get_xmp_version(outdir / 'inconsistent_version.pdf') == '1.3'

    # Confirm we update if present
    graph.save(outdir / 'consistent_version.pdf', force_version='1.5')
    assert get_xmp_version(outdir / 'consistent_version.pdf') == '1.5'


def test_extension_level(trivial, outpdf):
    trivial.save(outpdf, min_version=('1.6', 314159))
    with pikepdf.open(outpdf) as pdf:
        assert pdf.pdf_version >= '1.6' and pdf.extension_level == 314159

    trivial.save(outpdf, force_version=('1.7', 42))
    with pikepdf.open(outpdf) as pdf:
        assert pdf.pdf_version == '1.7' and pdf.extension_level == 42

    with pytest.raises(TypeError):
        trivial.save(outpdf, force_version=('1.7', 'invalid extension level'))


@settings(deadline=60000)
@given(
    st.dictionaries(
        keys=st.sampled_from(
            [
                "/Author",
                "/Subject",
                "/Title",
                "/Keywords",
                "/Producer",
                "/CreationDate",
                "/Creator",
                "/ModDate",
                "/Dummy",
            ]
        ),
        values=st.recursive(
            st.none() | st.binary(max_size=16) | st.booleans(),
            lambda children: st.lists(children, min_size=0, max_size=4),
            max_leaves=2,
        ),
    )
)
@skip_if_pypy
def test_random_docinfo(docinfo):
    p = pikepdf.new()
    with p.open_metadata() as m:
        pdf_docinfo = pikepdf.Dictionary(docinfo)

        try:
            m.load_from_docinfo(pdf_docinfo, raise_failure=True)
        except ValueError as e:
            assert 'could not be copied to XMP' in str(e) or '/Dummy' in str(e)
        else:
            ET.fromstring(str(m))  # ensure we can parse it


@given(
    st.dictionaries(
        keys=st.sampled_from(
            [
                "/Author",
                "/Subject",
                "/Title",
                "/Keywords",
                "/Producer",
                "/Creator",
            ]
        ),
        values=st.none() | st.characters(blacklist_categories=('Cs',)),
    )
)
@skip_if_pypy
@skip_if_ci
def test_random_valid_docinfo(docinfo):
    p = pikepdf.new()
    with p.open_metadata() as m:
        pdf_docinfo = pikepdf.Dictionary(docinfo)

        m.load_from_docinfo(pdf_docinfo, raise_failure=True)
        ET.fromstring(str(m))  # ensure we can parse it


@pytest.mark.parametrize('author', ['Queen, C.', 'King, S.'])
def test_issue_162(trivial, author):
    trivial.Root.Metadata = Stream(
        trivial,
        b"""
        <?xpacket begin="\xef\xbb\xbf" id="W5M0MpCehiHzreSzNTczkc9d"?>
        <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
                xmlns:xmp="http://ns.adobe.com/xap/1.0/"
                xmlns:dc="http://purl.org/dc/elements/1.1/">
        <rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/" dc:creator="Foo"></rdf:Description>
        </rdf:RDF>
        <?xpacket end="w"?>""",
    )
    with trivial.open_metadata() as m:
        docinfo = pikepdf.Dictionary(Author=author)
        m.load_from_docinfo(docinfo, raise_failure=True)
        # dc:creator was stored as an attribute, which cannot hold the rdf:Seq
        # the specification requires, so it is rebuilt as an element
        assert m['dc:creator'] == [author]
        assert 'dc:creator="' not in str(m)


def test_set_empty_string(graph):
    with graph.open_metadata() as m:
        m['dc:title'] = 'a'

    generated_xmp = graph.Root.Metadata.read_bytes()
    print(generated_xmp)
    assert generated_xmp.count(b'<dc:title>') == 1


@pytest.mark.parametrize('fix_metadata', [True, False])
def test_dont_create_empty_xmp(trivial, outpdf, fix_metadata):
    trivial.save(outpdf, fix_metadata_version=fix_metadata)

    with pikepdf.open(outpdf) as p:
        assert Name.Metadata not in p.Root


@pytest.mark.parametrize('fix_metadata', [True, False])
def test_dont_create_empty_docinfo(trivial, outpdf, fix_metadata):
    del trivial.trailer.Info
    trivial.save(outpdf, fix_metadata_version=fix_metadata)

    with pikepdf.open(outpdf) as p:
        assert Name.Info not in p.trailer


def test_issue_100(trivial):
    with (
        trivial.open_metadata() as m,
        pytest.warns(UserWarning, match="no XMP equivalent"),
    ):
        m.load_from_docinfo({'/AAPL:Example': pikepdf.Array([42])})


def test_issue_135_title_rdf_bag(trivial):
    with (
        trivial.open_metadata(update_docinfo=True) as xmp,
        pytest.warns(UserWarning, match="Merging elements"),
    ):
        xmp['dc:title'] = {'Title 1', 'Title 2'}
    with trivial.open_metadata(update_docinfo=False) as xmp:
        assert b'Title 1; Title 2</rdf:li></rdf:Alt></dc:title>' in xmp._get_xml_bytes()


def test_xmp_metadatadate_timezone(sandwich, outpdf):
    with sandwich.open_metadata(set_pikepdf_as_editor=True):
        pass
    sandwich.save(outpdf)
    with Pdf.open(outpdf) as pdf:
        with pdf.open_metadata() as m:
            dt = datetime.fromisoformat(m['xmp:MetadataDate'])
            assert dt.tzinfo is not None
            assert dt.tzinfo == UTC


def test_modify_not_opened(graph):
    m = graph.open_metadata()
    with pytest.raises(RuntimeError, match='not opened for editing'):
        m['pdf:Producer'] = 'pytest'


def test_exception_undoes_edits(graph):
    try:
        with graph.open_metadata() as m:
            m['dc:format'] = 'application/pdf-demo'
            raise ValueError('test_exception_aborts_edits')
    except ValueError as e:
        if 'test_exception_aborts_edits' not in str(e):
            raise
        m = graph.open_metadata()
        assert m['dc:format'] != 'application/pdf-demo'


def test_xxe(trivial, outdir):
    secret = outdir / 'secret.txt'
    secret.write_text("This is a secret")
    trivial.Root.Metadata = Stream(
        trivial,
        b"""\
<?xpacket begin='\xef\xbb\xbf' id='W5M0MpCehiHzreSzNTczkc9d'?>
<!DOCTYPE rdf:RDF [<!ENTITY xxe SYSTEM "file://%s">]>
<x:xmpmeta xmlns:x='adobe:ns:meta/' x:xmptk='Image'>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<note>
<to>&xxe;</to>
<from>xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</from>
</note>
</rdf:RDF>
</x:xmpmeta>
<?xpacket end='w'?>
    """
        % os.fsencode(secret),
    )
    with trivial.open_metadata() as m:
        assert 'This is a secret' not in str(m)


def test_qname_no_namespace():
    assert PdfMetadata._qname('abc') == 'abc'


def test_register_xmlns():
    PdfMetadata.register_xml_namespace('http://github.com/pikepdf/pikepdf/', 'pikepdf')
    assert (
        PdfMetadata._qname('pikepdf:foo') == '{http://github.com/pikepdf/pikepdf/}foo'
    )


def test_undocumented_pdfx_identifier(trivial):
    trivial.Root.Metadata = Stream(
        trivial,
        """\
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="Adobe XMP Core 4.0-c316 44.253921, Sun Oct 01 2006 17:14:39">
   <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
      <rdf:Description xmlns:dc="http://purl.org/dc/elements/1.1/" rdf:about="">
         <dc:format>application/pdf</dc:format>
         <dc:title>
            <rdf:Alt>
               <rdf:li xml:lang="x-default">A</rdf:li>
            </rdf:Alt>
         </dc:title>
         <dc:creator>
            <rdf:Seq>
               <rdf:li>B</rdf:li>
               <rdf:li>C</rdf:li>
            </rdf:Seq>
         </dc:creator>
         <dc:description>
            <rdf:Alt>
               <rdf:li xml:lang="x-default">D</rdf:li>
            </rdf:Alt>
         </dc:description>
         <dc:publisher>
            <rdf:Bag>
               <rdf:li>E</rdf:li>
            </rdf:Bag>
         </dc:publisher>
      </rdf:Description>
      <rdf:Description xmlns:prism="http://prismstandard.org/namespaces/basic/3.0/" rdf:about="">
         <prism:aggregationType>journal</prism:aggregationType>
         <prism:publicationName>Journal</prism:publicationName>
         <prism:copyright>© 2023</prism:copyright>
         <prism:issn>1234-5678</prism:issn>
         <prism:volume>1</prism:volume>
         <prism:number>1</prism:number>
         <prism:coverDisplayDate>March-April 2023</prism:coverDisplayDate>
         <prism:pageRange>1-2</prism:pageRange>
         <prism:startingPage>1</prism:startingPage>
         <prism:endingPage>2</prism:endingPage>
      </rdf:Description>
      <rdf:Description xmlns:pdfx="http://ns.adobe.com/pdfx/1.3/" rdf:about="">
         <TGji2z9aLyPf_nweGmtj-nLNNnt2Nlwj7yteGngiQzd2Sy937zt-Jo9eQmdmKn9yJmMmTma/>
         <pdfx:robots>noindex</pdfx:robots>
      </rdf:Description>
      <rdf:Description xmlns:xap="http://ns.adobe.com/xap/1.0/" rdf:about="">
         <xap:CreatorTool>NA</xap:CreatorTool>
         <xap:CreateDate>2023-03-07T23:47:54+05:30</xap:CreateDate>
         <xap:ModifyDate>2023-03-07T23:48:24+05:30</xap:ModifyDate>
         <xap:MetadataDate>2023-03-07T23:48:24+05:30</xap:MetadataDate>
      </rdf:Description>
      <rdf:Description xmlns:xapRights="http://ns.adobe.com/xap/1.0/rights/" rdf:about="">
         <xapRights:Marked>True</xapRights:Marked>
      </rdf:Description>
      <rdf:Description xmlns:pdf="http://ns.adobe.com/pdf/1.3/" rdf:about="">
         <pdf:Producer>Acrobat Distiller 8.1.0 (Windows)</pdf:Producer>
      </rdf:Description>
      <rdf:Description xmlns:xapMM="http://ns.adobe.com/xap/1.0/mm/" rdf:about="">
         <xapMM:DocumentID>uuid:81b6d753-a810-4613-b207-111111111111</xapMM:DocumentID>
         <xapMM:InstanceID>uuid:0d50ecbf-b7d1-4b76-b4a7-222222222222</xapMM:InstanceID>
      </rdf:Description>
   </rdf:RDF>
</x:xmpmeta>
""".encode(),
    )
    with trivial.open_metadata() as m:
        list(m.items())


@pytest.mark.parametrize(
    'assign,expect', [([], []), ([''], [None]), ([None], [None]), (['Foo'], ['Foo'])]
)
def test_empty_list(graph, outpdf, assign, expect):
    with graph.open_metadata() as m:
        m['dc:creator'] = assign
        assert m['dc:creator'] == expect, (
            f"Before saving, expected {expect}, got {m['dc:creator']}"
        )

    graph.save(outpdf)

    with pikepdf.open(outpdf) as pdf:
        with pdf.open_metadata() as m:
            assert m['dc:creator'] == expect, (
                f"After saving, expected {expect}, got {m['dc:creator']}"
            )


def test_docinfo_wrong_type():
    pdf = pikepdf.Pdf.new()
    pdf.trailer.Info = 42

    assert isinstance(pdf.docinfo, pikepdf.Dictionary)

    pdf.trailer.Info = Dictionary(Key=42)

    assert isinstance(pdf.docinfo, pikepdf.Dictionary)
    assert pdf.docinfo.is_indirect


# --- XmpDocument standalone tests ---


class TestXmpDocumentStandalone:
    """Tests for XmpDocument used independently of PdfMetadata."""

    def test_create_empty(self):
        """Creating XmpDocument with no data creates valid empty XMP."""
        xmp = XmpDocument()
        assert len(xmp) == 0
        xml = xmp.to_bytes()
        assert b'rdf:RDF' in xml
        assert b'xpacket' in xml

    def test_create_from_bytes(self):
        """XmpDocument can parse existing XMP bytes."""
        xmp_bytes = b"""\
<?xpacket begin="\xef\xbb\xbf" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
      xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:format>application/pdf</dc:format>
  </rdf:Description>
</rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>
"""
        xmp = XmpDocument(xmp_bytes)
        assert 'dc:format' in xmp
        assert xmp['dc:format'] == 'application/pdf'

    def test_get_simple_property(self):
        """Get a simple string property."""
        xmp_bytes = b"""\
<x:xmpmeta xmlns:x="adobe:ns:meta/">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:pdf="http://ns.adobe.com/pdf/1.3/">
    <pdf:Producer>TestProducer</pdf:Producer>
  </rdf:Description>
</rdf:RDF>
</x:xmpmeta>
"""
        xmp = XmpDocument(xmp_bytes)
        assert xmp['pdf:Producer'] == 'TestProducer'
        assert xmp.get('pdf:Producer') == 'TestProducer'
        assert xmp.get('pdf:Missing') is None
        assert xmp.get('pdf:Missing', 'default') == 'default'

    def test_get_language_alternative(self):
        """Get a language alternative (rdf:Alt) property."""
        xmp_bytes = b"""\
<x:xmpmeta xmlns:x="adobe:ns:meta/">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>
      <rdf:Alt>
        <rdf:li xml:lang="x-default">My Title</rdf:li>
      </rdf:Alt>
    </dc:title>
  </rdf:Description>
</rdf:RDF>
</x:xmpmeta>
"""
        xmp = XmpDocument(xmp_bytes)
        assert xmp['dc:title'] == 'My Title'

    def test_get_ordered_array(self):
        """Get an ordered array (rdf:Seq) property."""
        xmp_bytes = b"""\
<x:xmpmeta xmlns:x="adobe:ns:meta/">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:creator>
      <rdf:Seq>
        <rdf:li>Author One</rdf:li>
        <rdf:li>Author Two</rdf:li>
      </rdf:Seq>
    </dc:creator>
  </rdf:Description>
</rdf:RDF>
</x:xmpmeta>
"""
        xmp = XmpDocument(xmp_bytes)
        assert xmp['dc:creator'] == ['Author One', 'Author Two']

    def test_get_unordered_array(self):
        """Get an unordered array (rdf:Bag) property."""
        xmp_bytes = b"""\
<x:xmpmeta xmlns:x="adobe:ns:meta/">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:subject>
      <rdf:Bag>
        <rdf:li>keyword1</rdf:li>
        <rdf:li>keyword2</rdf:li>
      </rdf:Bag>
    </dc:subject>
  </rdf:Description>
</rdf:RDF>
</x:xmpmeta>
"""
        xmp = XmpDocument(xmp_bytes)
        assert xmp['dc:subject'] == {'keyword1', 'keyword2'}

    def test_set_simple_property(self):
        """Set a simple string property."""
        xmp = XmpDocument()
        xmp['pdf:Producer'] = 'MyProducer'
        assert xmp['pdf:Producer'] == 'MyProducer'

    def test_set_language_alternative(self):
        """Setting dc:title auto-wraps in rdf:Alt."""
        xmp = XmpDocument()
        xmp['dc:title'] = 'New Title'
        assert xmp['dc:title'] == 'New Title'
        # Verify it's wrapped in Alt
        xml = xmp.to_bytes()
        assert b'rdf:Alt' in xml
        assert b'xml:lang="x-default"' in xml

    def test_set_ordered_array(self):
        """Set an ordered array (list)."""
        xmp = XmpDocument()
        xmp['dc:creator'] = ['Author A', 'Author B']
        assert xmp['dc:creator'] == ['Author A', 'Author B']
        xml = xmp.to_bytes()
        assert b'rdf:Seq' in xml

    def test_set_unordered_array(self):
        """Set an unordered array (set)."""
        xmp = XmpDocument()
        xmp['dc:subject'] = {'tag1', 'tag2'}
        assert xmp['dc:subject'] == {'tag1', 'tag2'}
        xml = xmp.to_bytes()
        assert b'rdf:Bag' in xml

    def test_update_existing_property(self):
        """Update an existing property value."""
        xmp_bytes = b"""\
<x:xmpmeta xmlns:x="adobe:ns:meta/">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:pdf="http://ns.adobe.com/pdf/1.3/">
    <pdf:Producer>OldProducer</pdf:Producer>
  </rdf:Description>
</rdf:RDF>
</x:xmpmeta>
"""
        xmp = XmpDocument(xmp_bytes)
        assert xmp['pdf:Producer'] == 'OldProducer'
        xmp['pdf:Producer'] = 'NewProducer'
        assert xmp['pdf:Producer'] == 'NewProducer'

    def test_delete_property(self):
        """Delete a property."""
        xmp_bytes = b"""\
<x:xmpmeta xmlns:x="adobe:ns:meta/">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:pdf="http://ns.adobe.com/pdf/1.3/">
    <pdf:Producer>ToDelete</pdf:Producer>
  </rdf:Description>
</rdf:RDF>
</x:xmpmeta>
"""
        xmp = XmpDocument(xmp_bytes)
        assert 'pdf:Producer' in xmp
        del xmp['pdf:Producer']
        assert 'pdf:Producer' not in xmp

    def test_delete_returns_success(self):
        """The delete() method returns whether deletion succeeded."""
        xmp = XmpDocument()
        xmp['pdf:Producer'] = 'Test'
        assert xmp.delete('pdf:Producer') is True
        assert xmp.delete('pdf:Producer') is False  # Already deleted

    def test_delete_missing_raises_keyerror(self):
        """Deleting non-existent key with del raises KeyError."""
        xmp = XmpDocument()
        with pytest.raises(KeyError):
            del xmp['pdf:Missing']

    def test_contains(self):
        """Test key membership."""
        xmp = XmpDocument()
        assert 'pdf:Producer' not in xmp
        xmp['pdf:Producer'] = 'Test'
        assert 'pdf:Producer' in xmp

    def test_len(self):
        """Test length."""
        xmp = XmpDocument()
        assert len(xmp) == 0
        xmp['pdf:Producer'] = 'Test'
        assert len(xmp) == 1
        xmp['dc:title'] = 'Title'
        assert len(xmp) == 2

    def test_iter(self):
        """Test iteration over keys."""
        xmp = XmpDocument()
        xmp['pdf:Producer'] = 'Test'
        xmp['dc:title'] = 'Title'
        keys = list(xmp)
        assert len(keys) == 2

    def test_to_bytes_with_xpacket(self):
        """Serialization includes xpacket markers by default."""
        xmp = XmpDocument()
        xmp['pdf:Producer'] = 'Test'
        xml = xmp.to_bytes()
        assert xml.startswith(b'<?xpacket begin')
        assert b'<?xpacket end="w"?>' in xml

    def test_to_bytes_without_xpacket(self):
        """Serialization can exclude xpacket markers."""
        xmp = XmpDocument()
        xmp['pdf:Producer'] = 'Test'
        xml = xmp.to_bytes(xpacket=False)
        assert not xml.startswith(b'<?xpacket')
        assert b'<?xpacket end' not in xml

    def test_str(self):
        """String representation is XML without xpacket."""
        xmp = XmpDocument()
        xmp['pdf:Producer'] = 'Test'
        s = str(xmp)
        assert '<?xpacket' not in s
        assert 'rdf:RDF' in s

    def test_roundtrip(self):
        """Parse -> modify -> serialize -> parse roundtrip."""
        xmp = XmpDocument()
        xmp['dc:title'] = 'Original'
        xmp['dc:creator'] = ['Author']
        xmp['pdf:Producer'] = 'Producer'

        # Serialize and re-parse
        xml = xmp.to_bytes()
        xmp2 = XmpDocument(xml)

        assert xmp2['dc:title'] == 'Original'
        assert xmp2['dc:creator'] == ['Author']
        assert xmp2['pdf:Producer'] == 'Producer'

    def test_qname_conversion(self):
        """Test qualified name conversion."""
        assert (
            XmpDocument.qname('dc:title') == '{http://purl.org/dc/elements/1.1/}title'
        )
        assert (
            XmpDocument.qname('pdf:Producer')
            == '{http://ns.adobe.com/pdf/1.3/}Producer'
        )
        # Already qualified names pass through
        assert XmpDocument.qname('{http://example.com}foo') == '{http://example.com}foo'

    def test_prefix_from_uri(self):
        """Test URI to prefix conversion."""
        xmp = XmpDocument()
        assert (
            xmp.prefix_from_uri('{http://purl.org/dc/elements/1.1/}title') == 'dc:title'
        )
        assert (
            xmp.prefix_from_uri('{http://ns.adobe.com/pdf/1.3/}Producer')
            == 'pdf:Producer'
        )

    def test_register_namespace(self):
        """Test custom namespace registration."""
        XmpDocument.register_xml_namespace('http://example.com/ns/', 'example')
        xmp = XmpDocument()
        xmp['example:custom'] = 'value'
        assert xmp['example:custom'] == 'value'
        xml = xmp.to_bytes()
        assert b'http://example.com/ns/' in xml

    def test_invalid_xml_overwrite_mode(self):
        """Invalid XML is replaced with empty XMP in overwrite mode."""
        xmp = XmpDocument(b'not xml at all', overwrite_invalid_xml=True)
        assert len(xmp) == 0  # Empty XMP created

    def test_invalid_xml_strict_mode(self):
        """Invalid XML raises error in strict mode."""
        with pytest.raises(XMLSyntaxError):
            XmpDocument(b'not xml at all', overwrite_invalid_xml=False)

    def test_valid_xml_but_not_xmp_overwrite_mode(self):
        """Valid XML but not XMP is replaced in overwrite mode."""
        xmp = XmpDocument(b'<root><child/></root>', overwrite_invalid_xml=True)
        assert len(xmp) == 0  # Empty XMP created

    def test_valid_xml_but_not_xmp_strict_mode(self):
        """Valid XML but not XMP raises in strict mode."""
        with pytest.raises(ValueError, match='not XMP'):
            XmpDocument(b'<root><child/></root>', overwrite_invalid_xml=False)

    def test_attribute_style_property(self):
        """Properties can be expressed as XML attributes."""
        xmp_bytes = b"""\
<x:xmpmeta xmlns:x="adobe:ns:meta/">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
      xmlns:pdf="http://ns.adobe.com/pdf/1.3/"
      pdf:Producer="AttributeProducer"/>
</rdf:RDF>
</x:xmpmeta>
"""
        xmp = XmpDocument(xmp_bytes)
        assert xmp['pdf:Producer'] == 'AttributeProducer'


def test_metadata_roundtrip_without_lang_alts(tmp_path):
    """
    Ensure metadata round-trip works without explicitly touching LANG_ALTS,
    and that lazy lxml loading does not break namespace registration.
    """
    out = tmp_path / "out.pdf"

    with pikepdf.Pdf.new() as pdf:
        with pdf.open_metadata(set_pikepdf_as_editor=False) as meta:
            # Use non-LANG_ALT fields
            meta["dc:creator"] = ["Test Author"]
            meta["pdf:Producer"] = "pikepdf-test"

        pdf.save(out)

    # Reload and verify metadata survived
    with pikepdf.open(out) as pdf:
        meta = pdf.open_metadata()
        assert meta["dc:creator"] == ["Test Author"]
        assert meta["pdf:Producer"] == "pikepdf-test"


UNDECLARED_PREFIX_XMP = b"""\
<?xpacket begin="\xef\xbb\xbf" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmp:CreateDate="2024-01-01T00:00:00Z">
    <xmp:MetadataDate>2024-06-01T00:00:00Z</xmp:MetadataDate>
    <dc:title>Untitled</dc:title>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>"""


class TestUndeclaredNamespacePrefix:
    """Issue 634.

    When XMP fails a strict parse, the recovery parser preserves elements
    whose namespace prefix was never declared as literal names such as
    ``xmp:MetadataDate``, with no namespace. Iteration yielded those names
    while lookup resolved the prefix to a URI, so every key iteration
    produced raised KeyError.
    """

    def test_iteration_matches_lookup(self):
        xmp = XmpDocument(UNDECLARED_PREFIX_XMP)
        keys = list(xmp)
        assert keys
        for key in keys:
            assert key in xmp
            xmp[key]  # Must not raise KeyError

    def test_prefixes_are_rebound(self):
        xmp = XmpDocument(UNDECLARED_PREFIX_XMP)
        assert xmp['xmp:MetadataDate'] == '2024-06-01T00:00:00Z'
        assert xmp['xmp:CreateDate'] == '2024-01-01T00:00:00Z'
        assert xmp['dc:title'] == 'Untitled'

    def test_output_is_well_formed(self):
        """Repaired XMP serializes to XML that a strict parser accepts."""
        xmp = XmpDocument(UNDECLARED_PREFIX_XMP)
        ET.fromstring(str(xmp))  # Would raise on an undeclared prefix

    def test_unknown_prefix_is_dropped(self):
        """A prefix we cannot resolve leaves data that cannot be written out."""
        xmp = XmpDocument(
            b"""\
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" nosuchns:Attr="1">
    <nosuchns:Element>value</nosuchns:Element>
    <dc:title>Untitled</dc:title>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>"""
        )
        assert xmp['dc:title'] == 'Untitled'
        assert 'nosuchns:Element' not in xmp
        ET.fromstring(str(xmp))

    def test_truncated_start_tag_is_dropped(self):
        """A truncated start tag yields a prefix with no local name."""
        xmp = XmpDocument(
            b"""\
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="">
    <dc:title>Untitled</dc:title>
    <xmp:>"""
        )
        assert list(xmp) == [XmpDocument.qname('dc:title')]
        ET.fromstring(str(xmp))

    def test_pdf_metadata_items(self, trivial):
        """End to end: pdfarranger iterates metadata.items()."""
        trivial.Root.Metadata = Stream(trivial, UNDECLARED_PREFIX_XMP)
        with trivial.open_metadata() as meta:
            assert dict(meta.items())

    def test_malformed_key_is_not_found(self):
        xmp = XmpDocument()
        assert 'xmp:' not in xmp
        assert xmp.get('xmp:') is None
        with pytest.raises(KeyError):
            xmp['xmp:']

    def test_iteration_includes_empty_attribute_value(self):
        """A key that tests as present must also be produced by iteration."""
        xmp = XmpDocument(
            b"""\
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:pdf="http://ns.adobe.com/pdf/1.3/"
      pdf:Keywords=""/>
 </rdf:RDF>
</x:xmpmeta>"""
        )
        assert 'pdf:Keywords' in xmp
        assert xmp['pdf:Keywords'] == ''
        assert list(xmp) == [XmpDocument.qname('pdf:Keywords')]
        assert len(xmp) == 1

    def test_contains_empty_value(self):
        """A key that iterates and reads back must also test as present."""
        xmp = XmpDocument()
        xmp['dc:format'] = ''
        assert xmp['dc:format'] == ''
        assert 'dc:format' in xmp
        assert list(xmp) == [XmpDocument.qname('dc:format')]


class TestXmpPropertyTypes:
    """Issue 555.

    Well known XMP properties have a type defined by the XMP specification.
    pikepdf used to pick the RDF container from the Python type it was
    handed, so ``m['dc:subject'] = ['a', 'b']`` emitted an rdf:Seq where the
    schema requires an rdf:Bag - metadata that other tools silently discard.
    """

    def test_list_to_bag_property(self):
        xmp = XmpDocument()
        xmp['dc:subject'] = ['keyword1', 'keyword2']
        assert b'rdf:Bag' in xmp.to_bytes()
        assert xmp['dc:subject'] == {'keyword1', 'keyword2'}

    def test_set_to_seq_property(self):
        xmp = XmpDocument()
        xmp['dc:creator'] = {'Only Author'}
        assert b'rdf:Seq' in xmp.to_bytes()
        assert xmp['dc:creator'] == ['Only Author']

    def test_set_to_seq_property_is_sorted(self):
        """A set has no order, so give it a reproducible one."""
        xmp = XmpDocument()
        xmp['dc:creator'] = {'Zed', 'Amy', 'Kim'}
        assert xmp['dc:creator'] == ['Amy', 'Kim', 'Zed']

    def test_set_to_bag_property_is_sorted_in_xml(self):
        xmp = XmpDocument()
        xmp['dc:subject'] = {'zebra', 'apple'}
        out = xmp.to_bytes()
        assert out.index(b'apple') < out.index(b'zebra')

    def test_datetime_with_seconds_offset(self):
        """XMP time zones are whole minutes; an offset with seconds is rounded."""
        xmp = XmpDocument()
        tz = timezone(timedelta(hours=5, minutes=30, seconds=15))
        xmp['xmp:ModifyDate'] = datetime(2024, 6, 1, 12, 0, tzinfo=tz)
        assert xmp['xmp:ModifyDate'] == '2024-06-01T12:00:00+05:30'

    def test_str_to_array_property_warns(self):
        xmp = XmpDocument()
        with pytest.warns(XmpTypeWarning, match='dc:contributor'):
            xmp['dc:contributor'] = 'One Person'
        assert xmp['dc:contributor'] == {'One Person'}
        assert b'rdf:Bag' in xmp.to_bytes()

    def test_str_to_array_property_strict(self):
        xmp = XmpDocument(overwrite_invalid_xml=False)
        with pytest.raises(TypeError, match='dc:contributor'):
            xmp['dc:contributor'] = 'One Person'

    def test_array_to_simple_property_strict(self):
        xmp = XmpDocument(overwrite_invalid_xml=False)
        with pytest.raises(TypeError, match='pdf:Keywords'):
            xmp['pdf:Keywords'] = ['a', 'b']

    def test_array_to_simple_property_merges(self):
        xmp = XmpDocument()
        with pytest.warns(UserWarning, match='Merging elements'):
            xmp['pdf:Keywords'] = ['a', 'b']
        assert xmp['pdf:Keywords'] == 'a; b'

    def test_datetime_to_date_property(self):
        xmp = XmpDocument()
        when = datetime(2024, 6, 1, 12, 30, tzinfo=UTC)
        xmp['xmp:ModifyDate'] = when
        assert xmp['xmp:ModifyDate'] == when.isoformat()
        assert datetime.fromisoformat(xmp['xmp:ModifyDate']) == when

    def test_date_to_date_property(self):
        from datetime import date

        xmp = XmpDocument()
        xmp['xmp:CreateDate'] = date(2024, 6, 1)
        assert xmp['xmp:CreateDate'] == '2024-06-01'

    def test_datetime_in_array_property(self):
        xmp = XmpDocument()
        xmp['dc:date'] = [datetime(2024, 6, 1, tzinfo=UTC)]
        assert xmp['dc:date'] == ['2024-06-01T00:00:00+00:00']

    def test_int_to_integer_property(self):
        xmp = XmpDocument()
        xmp['pdfaid:part'] = 2
        assert xmp['pdfaid:part'] == '2'

    def test_bool_to_boolean_property(self):
        xmp = XmpDocument()
        xmp['xmpRights:Marked'] = True
        assert xmp['xmpRights:Marked'] == 'True'

    def test_datetime_to_text_property_rejected(self):
        xmp = XmpDocument()
        with pytest.raises(TypeError):
            xmp['pdf:Producer'] = datetime(2024, 6, 1)

    def test_unknown_property_infers_container(self):
        """Properties outside the schema keep the legacy behavior."""
        XmpDocument.register_xml_namespace('http://example.com/ns2/', 'example2')
        xmp = XmpDocument()
        xmp['example2:ordered'] = ['a', 'b']
        assert b'rdf:Seq' in xmp.to_bytes()
        xmp['example2:unordered'] = {'a'}
        assert b'rdf:Bag' in xmp.to_bytes()

    def test_unregistered_prefix_rejected(self):
        xmp = XmpDocument()
        with pytest.raises(KeyError, match='register_xml_namespace'):
            xmp['nosuchns:key'] = 'value'

    def test_attribute_form_array_property_rebuilt(self):
        """An array property stored as an attribute becomes a proper array."""
        xmp = XmpDocument(
            b"""\
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/"
      dc:creator="Old Author"/>
 </rdf:RDF>
</x:xmpmeta>"""
        )
        xmp['dc:creator'] = ['New Author']
        assert xmp['dc:creator'] == ['New Author']
        assert b'rdf:Seq' in xmp.to_bytes()
        assert b'dc:creator="' not in xmp.to_bytes()

    def test_pdf_metadata_strict_raises(self, trivial):
        with trivial.open_metadata(strict=True) as meta:
            with pytest.raises(TypeError, match='dc:creator'):
                meta['dc:creator'] = 'A String'

    def test_pdf_metadata_warns(self, trivial):
        with trivial.open_metadata() as meta:
            with pytest.warns(XmpTypeWarning, match='dc:creator'):
                meta['dc:creator'] = 'A String'
            assert meta['dc:creator'] == ['A String']


def _xmp_packet(body: str) -> bytes:
    return (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        f'{body}</rdf:RDF></x:xmpmeta>'
    ).encode()


def _pdf_with_xmp(xmp: bytes) -> Pdf:
    pdf = pikepdf.new()
    pdf.add_blank_page()
    pdf.Root.Metadata = pdf.make_stream(xmp, Type=Name.Metadata, Subtype=Name.XML)
    return pdf


@pytest.mark.parametrize(
    'mode', [pikepdf.implicit_conversion, pikepdf.explicit_conversion]
)
def test_comments_are_not_xmp_array_items(mode):
    packet = _xmp_packet(
        '<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:creator><rdf:Seq>'
        '<rdf:li>Alice</rdf:li><!--draft--><rdf:li>Bob</rdf:li>'
        '</rdf:Seq></dc:creator>'
        '<dc:subject><rdf:Bag><!--tags--><rdf:li>Books</rdf:li></rdf:Bag></dc:subject>'
        '</rdf:Description>'
    )
    with mode(), _pdf_with_xmp(packet) as pdf:
        with pdf.open_metadata(set_pikepdf_as_editor=False) as meta:
            assert meta['dc:creator'] == ['Alice', 'Bob']
            assert meta['dc:subject'] == {'Books'}
            meta['dc:title'] = 'Edited title'
        assert str(pdf.docinfo['/Author']) == 'Alice; Bob'


def test_numbered_rdf_items_are_xmp_array_items():
    packet = _xmp_packet(
        '<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:creator><rdf:Seq><!--draft--><?draft?>'
        '<rdf:_1>Alice</rdf:_1><rdf:_2>Bob</rdf:_2>'
        '</rdf:Seq></dc:creator>'
        '</rdf:Description>'
    )
    with _pdf_with_xmp(packet) as pdf:
        with pdf.open_metadata(set_pikepdf_as_editor=False) as meta:
            assert meta['dc:creator'] == ['Alice', 'Bob']


def _alt_items(xmp: XmpDocument, key: str) -> list[tuple[str | None, str | None]]:
    """Return the (xml:lang, text) of each item of a language alternative."""
    node = next(xmp._get_elements(key))[0]
    alt = node.find('rdf:Alt', XmpDocument.NS)
    lang = '{http://www.w3.org/XML/1998/namespace}lang'
    return [(li.get(lang), li.text) for li in alt]


MULTILINGUAL_TITLE = _xmp_packet(
    '<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/">'
    '<dc:title><rdf:Alt>'
    '<rdf:li xml:lang="en">English title</rdf:li>'
    '<rdf:li xml:lang="fr">Titre</rdf:li>'
    '<rdf:li xml:lang="x-default">Default title</rdf:li>'
    '</rdf:Alt></dc:title>'
    '<dc:description><rdf:Alt>'
    '<rdf:li xml:lang="en">English subject</rdf:li>'
    '<rdf:li xml:lang="x-default">Default subject</rdf:li>'
    '</rdf:Alt></dc:description>'
    '</rdf:Description>'
)


class TestLanguageAlternatives:
    def test_read_x_default_not_first(self):
        xmp = XmpDocument(MULTILINGUAL_TITLE)
        assert xmp['dc:title'] == 'Default title'
        assert xmp['dc:description'] == 'Default subject'

    def test_read_falls_back_to_first_item(self):
        xmp = XmpDocument(
            _xmp_packet(
                '<rdf:Description rdf:about="" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:title><rdf:Alt>'
                '<rdf:li xml:lang="de">Deutsch</rdf:li>'
                '<rdf:li xml:lang="en">English</rdf:li>'
                '</rdf:Alt></dc:title></rdf:Description>'
            )
        )
        assert xmp['dc:title'] == 'Deutsch'

    def test_read_empty_alt(self):
        xmp = XmpDocument(
            _xmp_packet(
                '<rdf:Description rdf:about="" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:title><rdf:Alt/></dc:title></rdf:Description>'
            )
        )
        assert xmp['dc:title'] == ''

    def test_docinfo_synced_from_x_default(self):
        pdf = _pdf_with_xmp(MULTILINGUAL_TITLE)
        with pdf.open_metadata() as m:
            assert m['dc:title'] == 'Default title'
        assert pdf.docinfo.Title == 'Default title'
        assert pdf.docinfo.Subject == 'Default subject'

    def test_write_keeps_other_languages(self):
        xmp = XmpDocument(MULTILINGUAL_TITLE)
        xmp['dc:title'] = 'New title'
        assert xmp['dc:title'] == 'New title'
        assert _alt_items(xmp, 'dc:title') == [
            ('x-default', 'New title'),
            ('en', 'English title'),
            ('fr', 'Titre'),
        ]

    def test_write_updates_copy_of_default(self):
        xmp = XmpDocument(
            _xmp_packet(
                '<rdf:Description rdf:about="" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:title><rdf:Alt>'
                '<rdf:li xml:lang="x-default">Same</rdf:li>'
                '<rdf:li xml:lang="en">Same</rdf:li>'
                '<rdf:li xml:lang="fr">Autre</rdf:li>'
                '</rdf:Alt></dc:title></rdf:Description>'
            )
        )
        xmp['dc:title'] = 'Changed'
        assert _alt_items(xmp, 'dc:title') == [
            ('x-default', 'Changed'),
            ('en', 'Changed'),
            ('fr', 'Autre'),
        ]

    def test_write_adds_missing_x_default_first(self):
        xmp = XmpDocument(
            _xmp_packet(
                '<rdf:Description rdf:about="" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:title><rdf:Alt>'
                '<rdf:li xml:lang="en">English</rdf:li>'
                '</rdf:Alt></dc:title></rdf:Description>'
            )
        )
        xmp['dc:title'] = 'Default'
        assert _alt_items(xmp, 'dc:title') == [
            ('x-default', 'Default'),
            ('en', 'English'),
        ]

    def test_write_subject_through_docinfo(self):
        pdf = _pdf_with_xmp(MULTILINGUAL_TITLE)
        with pdf.open_metadata() as m:
            m['dc:description'] = 'New subject'
        assert pdf.docinfo.Subject == 'New subject'
        with pdf.open_metadata() as m:
            assert _alt_items(m._xmp_doc, 'dc:description') == [
                ('x-default', 'New subject'),
                ('en', 'English subject'),
            ]

    def test_unknown_alt_gets_one_x_default(self):
        from pikepdf.models.metadata._constants import AltList

        xmp = XmpDocument()
        with pytest.warns(UserWarning, match='Merging'):
            xmp['pdf:Unknown'] = AltList(['a', 'b'])
        assert _alt_items(xmp, 'pdf:Unknown') == [('x-default', 'a; b')]


def _descriptions(xmp: XmpDocument) -> list:
    return xmp._get_rdf_root().findall('rdf:Description', XmpDocument.NS)


RDF_ABOUT = '{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about'

DISTILLER_PRODUCER = _xmp_packet(
    '<rdf:Description rdf:about="uuid:12345678-1234-1234-1234-123456789abc" '
    'xmlns:pdf="http://ns.adobe.com/pdf/1.3/">'
    '<pdf:Producer>Acrobat Distiller 9</pdf:Producer>'
    '</rdf:Description>'
)


class TestAllDescriptions:
    def test_read_non_empty_about(self):
        pdf = _pdf_with_xmp(DISTILLER_PRODUCER)
        with pdf.open_metadata() as m:
            assert m['pdf:Producer'] == 'Acrobat Distiller 9'
            assert 'pdf:Producer' in m
            assert list(m.keys()) == ['{http://ns.adobe.com/pdf/1.3/}Producer']
        assert pdf.Root.Metadata.read_bytes().count(b'<pdf:Producer') == 1

    def test_read_missing_about(self):
        xmp = XmpDocument(
            _xmp_packet(
                '<rdf:Description xmlns:pdf="http://ns.adobe.com/pdf/1.3/" '
                'pdf:Keywords="k"><pdf:Producer>P</pdf:Producer></rdf:Description>'
            )
        )
        assert xmp['pdf:Producer'] == 'P'
        assert xmp['pdf:Keywords'] == 'k'

    def test_delete_non_empty_about(self):
        xmp = XmpDocument(DISTILLER_PRODUCER)
        del xmp['pdf:Producer']
        assert 'pdf:Producer' not in xmp
        assert _descriptions(xmp) == []

    def test_set_removes_duplicates(self):
        xmp = XmpDocument(
            _xmp_packet(
                '<rdf:Description rdf:about="" '
                'xmlns:pdf="http://ns.adobe.com/pdf/1.3/" pdf:Producer="A"/>'
                '<rdf:Description rdf:about="" '
                'xmlns:pdf="http://ns.adobe.com/pdf/1.3/">'
                '<pdf:Producer>B</pdf:Producer><pdf:Keywords>k</pdf:Keywords>'
                '</rdf:Description>'
            )
        )
        xmp['pdf:Producer'] = 'C'
        assert list(xmp._get_element_values('pdf:Producer')) == ['C']
        assert xmp['pdf:Keywords'] == 'k'
        assert xmp.to_bytes().count(b'Producer') == 1

    def test_delete_removes_all_duplicates(self):
        xmp = XmpDocument(
            _xmp_packet(
                '<rdf:Description rdf:about="" '
                'xmlns:pdf="http://ns.adobe.com/pdf/1.3/" pdf:Producer="A"/>'
                '<rdf:Description rdf:about="" '
                'xmlns:pdf="http://ns.adobe.com/pdf/1.3/">'
                '<pdf:Producer>B</pdf:Producer></rdf:Description>'
            )
        )
        del xmp['pdf:Producer']
        assert 'pdf:Producer' not in xmp
        assert _descriptions(xmp) == []

    def test_attribute_to_array_leaves_no_duplicate(self):
        xmp = XmpDocument(
            _xmp_packet(
                '<rdf:Description rdf:about="" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/" dc:title="Old"/>'
                '<rdf:Description rdf:about="" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:title><rdf:Alt><rdf:li xml:lang="x-default">Old2</rdf:li>'
                '</rdf:Alt></dc:title></rdf:Description>'
            )
        )
        xmp['dc:title'] = 'New'
        assert list(xmp._get_element_values('dc:title')) == ['New']

    def test_nested_description_is_not_top_level(self):
        xmp = XmpDocument(
            _xmp_packet(
                '<rdf:Description rdf:about="" '
                'xmlns:xmpMM="http://ns.adobe.com/xap/1.0/mm/" '
                'xmlns:stEvt="http://ns.adobe.com/xap/1.0/sType/ResourceEvent#">'
                '<xmpMM:History><rdf:Seq><rdf:li>'
                '<rdf:Description stEvt:action="saved"/>'
                '</rdf:li></rdf:Seq></xmpMM:History></rdf:Description>'
            )
        )
        assert list(xmp) == ['{http://ns.adobe.com/xap/1.0/mm/}History']
        out = xmp.to_bytes()
        assert out.count(b'rdf:about') == 1

    def test_insert_into_existing_description(self):
        xmp = XmpDocument(DISTILLER_PRODUCER)
        xmp['dc:title'] = 'Title'
        descs = _descriptions(xmp)
        assert len(descs) == 1
        assert descs[0].get(RDF_ABOUT) == 'uuid:12345678-1234-1234-1234-123456789abc'

    def test_normalize_about_mixed(self):
        xmp = XmpDocument(
            _xmp_packet(
                '<rdf:Description rdf:about="uuid:X" '
                'xmlns:pdf="http://ns.adobe.com/pdf/1.3/" pdf:Producer="P"/>'
                '<rdf:Description xmlns:xmp="http://ns.adobe.com/xap/1.0/" '
                'xmp:CreatorTool="T"/>'
                '<rdf:Description rdf:about="" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/" dc:format="f"/>'
            )
        )
        reread = XmpDocument(xmp.to_bytes())
        assert [d.get(RDF_ABOUT) for d in _descriptions(reread)] == ['uuid:X'] * 3

    def test_normalize_about_conflicting(self):
        xmp = XmpDocument(
            _xmp_packet(
                '<rdf:Description rdf:about="uuid:X" '
                'xmlns:pdf="http://ns.adobe.com/pdf/1.3/" pdf:Producer="P"/>'
                '<rdf:Description rdf:about="uuid:Y" '
                'xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmp:CreatorTool="T"/>'
            )
        )
        reread = XmpDocument(xmp.to_bytes())
        assert [d.get(RDF_ABOUT) for d in _descriptions(reread)] == ['', '']

    def test_normalize_drops_empty_descriptions(self):
        xmp = XmpDocument(
            _xmp_packet(
                '<rdf:Description rdf:about=""/>'
                '<rdf:Description rdf:about="" '
                'xmlns:pdf="http://ns.adobe.com/pdf/1.3/" pdf:Producer="P"/>'
            )
        )
        reread = XmpDocument(xmp.to_bytes())
        assert len(_descriptions(reread)) == 1


class TestRecovered:
    def test_clean(self):
        assert XmpDocument(DISTILLER_PRODUCER).recovered is False
        assert XmpDocument().recovered is False
        assert XmpDocument(b'').recovered is False

    def test_clean_strict(self):
        xmp = XmpDocument(DISTILLER_PRODUCER, overwrite_invalid_xml=False)
        assert xmp.recovered is False

    def test_illegal_bytes(self):
        xmp = XmpDocument(
            _xmp_packet(
                '<rdf:Description rdf:about="" '
                'xmlns:pdf="http://ns.adobe.com/pdf/1.3/">'
                '<pdf:Producer>a&#0;b</pdf:Producer></rdf:Description>'
            )
        )
        assert xmp.recovered is True
        assert xmp['pdf:Producer'] == 'ab'

    def test_undeclared_prefix(self):
        xmp = XmpDocument(
            _xmp_packet(
                '<rdf:Description rdf:about="">'
                '<pdf:Producer>P</pdf:Producer></rdf:Description>'
            )
        )
        assert xmp.recovered is True
        assert xmp['pdf:Producer'] == 'P'

    def test_garbage_replaced(self):
        assert XmpDocument(b'not xml at all').recovered is True

    def test_not_xmp_replaced(self):
        assert XmpDocument(b'<root><child/></root>').recovered is True

    def test_pdf_metadata(self):
        pdf = _pdf_with_xmp(b'not xml at all')
        assert pdf.open_metadata().recovered is True
        pdf = _pdf_with_xmp(DISTILLER_PRODUCER)
        assert pdf.open_metadata().recovered is False


ACROBAT_SOURCE = _xmp_packet(
    '<rdf:Description rdf:about="uuid:0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0" '
    'xmlns:dc="http://purl.org/dc/elements/1.1/" '
    'xmlns:pdf="http://ns.adobe.com/pdf/1.3/" pdf:Keywords="k1, k2">'
    '<dc:title><rdf:Alt>'
    '<rdf:li xml:lang="en">English title</rdf:li>'
    '<rdf:li xml:lang="x-default">Default title</rdf:li>'
    '</rdf:Alt></dc:title>'
    '<dc:creator><rdf:Seq><rdf:li>Zed</rdf:li><rdf:li>Amy</rdf:li></rdf:Seq>'
    '</dc:creator>'
    '<dc:contributor><rdf:Bag><rdf:li>Bob</rdf:li><rdf:li>Al</rdf:li></rdf:Bag>'
    '</dc:contributor>'
    '</rdf:Description>'
    '<rdf:Description rdf:about="uuid:0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0" '
    'xmlns:xmpMM="http://ns.adobe.com/xap/1.0/mm/" '
    'xmlns:stRef="http://ns.adobe.com/xap/1.0/sType/ResourceRef#" '
    'xmlns:acme="http://example.com/acme/1.0/">'
    '<xmpMM:DerivedFrom rdf:parseType="Resource">'
    '<stRef:documentID>uuid:parent</stRef:documentID>'
    '</xmpMM:DerivedFrom>'
    '<acme:Widget>gizmo</acme:Widget>'
    '</rdf:Description>'
)

DC = '{http://purl.org/dc/elements/1.1/}'
ACME_WIDGET = '{http://example.com/acme/1.0/}Widget'
XMPMM_DERIVED_FROM = '{http://ns.adobe.com/xap/1.0/mm/}DerivedFrom'
ACROBAT_KEYS = list(XmpDocument(ACROBAT_SOURCE))


class TestCopyProperties:
    def test_copies_everything_verbatim(self):
        target = XmpDocument()
        copied = target.copy_properties(XmpDocument(ACROBAT_SOURCE), ACROBAT_KEYS)
        assert set(copied) == {
            f'{DC}title',
            f'{DC}creator',
            f'{DC}contributor',
            '{http://ns.adobe.com/pdf/1.3/}Keywords',
            XMPMM_DERIVED_FROM,
            ACME_WIDGET,
        }
        # Every language kept, in the source's order
        assert _alt_items(target, 'dc:title') == [
            ('en', 'English title'),
            ('x-default', 'Default title'),
        ]
        assert target['dc:title'] == 'Default title'
        assert target['dc:creator'] == ['Zed', 'Amy']
        assert target['dc:contributor'] == {'Bob', 'Al'}
        assert target['pdf:Keywords'] == 'k1, k2'

    def test_struct_and_unregistered_namespace(self):
        target = XmpDocument()
        target.copy_properties(ACROBAT_SOURCE, ACROBAT_KEYS)
        # An unregistered namespace is readable by its Clark name
        assert target[ACME_WIDGET] == 'gizmo'
        xml = target.to_bytes()
        assert b'xmlns:acme="http://example.com/acme/1.0/"' in xml
        assert b'<stRef:documentID>uuid:parent</stRef:documentID>' in xml
        reread = XmpDocument(xml)
        assert ACME_WIDGET in reread
        assert XMPMM_DERIVED_FROM in reread

    def test_single_consistent_description(self):
        target = XmpDocument(
            _xmp_packet(
                '<rdf:Description rdf:about="" '
                'xmlns:xmp="http://ns.adobe.com/xap/1.0/">'
                '<xmp:CreatorTool>Tool</xmp:CreatorTool></rdf:Description>'
            )
        )
        target.copy_properties(ACROBAT_SOURCE, ACROBAT_KEYS)
        reread = XmpDocument(target.to_bytes())
        descriptions = _descriptions(reread)
        assert len(descriptions) == 1
        assert descriptions[0].get(RDF_ABOUT) == ''
        assert reread['xmp:CreatorTool'] == 'Tool'

    def test_missing_only_by_default(self):
        target = XmpDocument()
        target['dc:title'] = 'Mine'
        copied = target.copy_properties(ACROBAT_SOURCE, ACROBAT_KEYS)
        assert f'{DC}title' not in copied
        assert _alt_items(target, 'dc:title') == [('x-default', 'Mine')]

    def test_overwrite_replaces_all_occurrences(self):
        target = XmpDocument(
            _xmp_packet(
                '<rdf:Description rdf:about="" '
                'xmlns:pdf="http://ns.adobe.com/pdf/1.3/" pdf:Keywords="A"/>'
                '<rdf:Description rdf:about="" '
                'xmlns:pdf="http://ns.adobe.com/pdf/1.3/">'
                '<pdf:Keywords>B</pdf:Keywords></rdf:Description>'
            )
        )
        copied = target.copy_properties(
            ACROBAT_SOURCE, ['pdf:Keywords'], overwrite=True
        )
        assert copied == ['{http://ns.adobe.com/pdf/1.3/}Keywords']
        assert list(target._get_element_values('pdf:Keywords')) == ['k1, k2']
        assert target.to_bytes().count(b'Keywords') == 2  # open and close tag

    def test_keys_and_exclude(self):
        target = XmpDocument()
        copied = target.copy_properties(
            ACROBAT_SOURCE,
            ['dc:title', f'{DC}creator', 'dc:contributor'],
            exclude={'dc:contributor'},
        )
        assert sorted(copied) == [f'{DC}creator', f'{DC}title']
        assert 'dc:contributor' not in target

    def test_copy_from_self(self):
        xmp = XmpDocument(ACROBAT_SOURCE)
        before = {key: xmp[key] for key in xmp}
        assert xmp.copy_properties(xmp, list(xmp)) == []
        assert len(xmp.copy_properties(xmp, list(xmp), overwrite=True)) == 6
        assert {key: xmp[key] for key in xmp} == before
        assert _alt_items(xmp, 'dc:title') == [
            ('en', 'English title'),
            ('x-default', 'Default title'),
        ]

    def test_mismatched_form_warns_and_copies(self):
        source = _xmp_packet(
            '<rdf:Description rdf:about="" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:subject><rdf:Seq><rdf:li>b</rdf:li><rdf:li>a</rdf:li></rdf:Seq>'
            '</dc:subject><dc:creator>Solo</dc:creator></rdf:Description>'
        )
        target = XmpDocument()
        with pytest.warns(XmpTypeWarning) as record:
            copied = target.copy_properties(source, list(XmpDocument(source)))
        messages = sorted(str(w.message) for w in record)
        assert len(messages) == 2
        assert 'dc:creator' in messages[0]
        assert 'dc:subject' in messages[1]
        assert sorted(copied) == [f'{DC}creator', f'{DC}subject']
        assert target['dc:subject'] == ['b', 'a']  # copied verbatim, as a Seq

    def test_mismatched_form_strict_raises_and_changes_nothing(self):
        source = _xmp_packet(
            '<rdf:Description rdf:about="" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:title>Plain title</dc:title>'
            '<dc:creator><rdf:Seq><rdf:li>A</rdf:li></rdf:Seq></dc:creator>'
            '</rdf:Description>'
        )
        target = XmpDocument(overwrite_invalid_xml=False)
        before = target.to_bytes()
        with pytest.raises(TypeError, match='dc:title'):
            target.copy_properties(source, list(XmpDocument(source)))
        assert target.to_bytes() == before
        # Lax on request, although the document is strict
        with pytest.warns(XmpTypeWarning, match='dc:title'):
            target.copy_properties(source, list(XmpDocument(source)), strict=False)
        assert target['dc:creator'] == ['A']

    def test_struct_for_known_simple_property_mismatches(self):
        source = _xmp_packet(
            '<rdf:Description rdf:about="" '
            'xmlns:xmp="http://ns.adobe.com/xap/1.0/">'
            '<xmp:CreatorTool rdf:parseType="Resource"><rdf:value>T</rdf:value>'
            '</xmp:CreatorTool></rdf:Description>'
        )
        with pytest.raises(TypeError, match='xmp:CreatorTool'):
            XmpDocument().copy_properties(source, ['xmp:CreatorTool'], strict=True)

    def test_unknown_property_not_checked(self, recwarn):
        XmpDocument().copy_properties(ACROBAT_SOURCE, [ACME_WIDGET], strict=True)
        assert not [w for w in recwarn if issubclass(w.category, XmpTypeWarning)]

    def test_pdf_metadata(self):
        original = _pdf_with_xmp(ACROBAT_SOURCE)
        pdf = _pdf_with_xmp(
            _xmp_packet(
                '<rdf:Description rdf:about="" '
                'xmlns:pdf="http://ns.adobe.com/pdf/1.3/">'
                '<pdf:Producer>GPL Ghostscript</pdf:Producer></rdf:Description>'
            )
        )
        with (
            original.open_metadata(
                set_pikepdf_as_editor=False, update_docinfo=False
            ) as meta_original,
            pdf.open_metadata(set_pikepdf_as_editor=False) as meta,
        ):
            copied = meta.copy_properties(
                meta_original, list(meta_original), exclude={'pdf:Keywords'}
            )
        assert '{http://ns.adobe.com/pdf/1.3/}Keywords' not in copied
        assert pdf.docinfo.Title == 'Default title'
        assert pdf.docinfo.Author == 'Zed; Amy'
        assert pdf.docinfo.Producer == 'GPL Ghostscript'
        with pdf.open_metadata() as meta:
            assert _alt_items(meta._xmp_doc, 'dc:title')[0] == (
                'en',
                'English title',
            )

    def test_pdf_metadata_requires_with_block(self):
        pdf = _pdf_with_xmp(DISTILLER_PRODUCER)
        with pytest.raises(RuntimeError, match='with block'):
            pdf.open_metadata().copy_properties(ACROBAT_SOURCE, ['dc:title'])

    def test_pdf_metadata_as_source_of_xmp_document(self):
        original = _pdf_with_xmp(ACROBAT_SOURCE)
        target = XmpDocument()
        target.copy_properties(original.open_metadata(), ['dc:title'])
        assert target['dc:title'] == 'Default title'
