# SPDX-FileCopyrightText: 2023 James R. Barlow
# SPDX-License-Identifier: CC0-1.0

from __future__ import annotations

import hashlib
import struct
import subprocess
import zlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

import pikepdf
from pikepdf import (
    DataDecodingError,
    DependencyError,
    Dictionary,
    Name,
    Object,
    Pdf,
    PdfError,
    PdfImage,
    UnsupportedImageTypeError,
    _core,
)
from pikepdf.jbig2 import (
    BuiltinJBIG2Decoder,
    JBIG2Decoder,
    JBIG2DecoderInterface,
)


@pytest.fixture
def first_image_in(resources, request):
    pdf = None

    def opener(filename):
        nonlocal pdf
        pdf = Pdf.open(resources / filename)
        pdfimagexobj = next(iter(pdf.pages[0].get_images(recursive=False).values()))
        return pdfimagexobj, pdf

    def closer():
        if pdf:
            pdf.close()

    request.addfinalizer(closer)

    return opener


@pytest.fixture
def jbig2(first_image_in):
    return first_image_in('jbig2.pdf')


@pytest.fixture
def patch_jbig2dec():
    original = pikepdf.jbig2.get_decoder()

    def _patch_jbig2dec(runner):
        pikepdf.jbig2.set_decoder(JBIG2Decoder(subprocess_run=runner))

    yield _patch_jbig2dec
    pikepdf.jbig2.set_decoder(original)


@pytest.mark.parametrize('source_date_epoch', [None, '1612969439'])
def test_check_specialized_decoder_fallback(
    resources: Path,
    patch_jbig2dec: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    source_date_epoch: str | None,
):
    # qpdf 12.4.3 enables deterministic IDs when SOURCE_DATE_EPOCH is set.
    if source_date_epoch is None:
        monkeypatch.delenv('SOURCE_DATE_EPOCH', raising=False)
    else:
        monkeypatch.setenv('SOURCE_DATE_EPOCH', source_date_epoch)

    def run_claim_notfound(args, *pargs, **kwargs):
        raise FileNotFoundError(args[0])

    patch_jbig2dec(run_claim_notfound)

    with pikepdf.open(resources / 'jbig2.pdf') as pdf:
        with pytest.warns(UserWarning, match=r".*missing some specialized.*"):
            progress: list[int] = []
            problems = pdf.check_pdf_syntax(progress=progress.append)
        assert len(problems) == 0
        assert progress == sorted(progress)
        assert progress[-1] == 100


def test_jbig2_not_available(jbig2: Any, patch_jbig2dec: Callable[..., None]):
    xobj, _pdf = jbig2
    pim = PdfImage(xobj)

    def run_claim_notfound(args, *pargs, **kwargs):
        raise FileNotFoundError('jbig2dec')

    patch_jbig2dec(run_claim_notfound)

    assert not pikepdf.jbig2.get_decoder().available()

    with pytest.raises(DependencyError):
        pim.as_pil_image()


needs_decoder = pytest.mark.skipif(
    not pikepdf.jbig2.get_decoder().available(), reason="no JBIG2 decoder available"
)

needs_builtin = pytest.mark.skipif(
    not _core._jbig2_builtin_available(), reason="built without the JBIG2 decoder"
)

needs_jbig2dec = pytest.mark.skipif(
    not JBIG2Decoder().available(), reason="jbig2dec not installed"
)


@needs_decoder
def test_jbig2_extractor(jbig2: Any):
    xobj, _pdf = jbig2
    pikepdf.jbig2.get_decoder().decode_jbig2(xobj.read_raw_bytes(), b'')


@needs_decoder
def test_jbig2(jbig2: Any):
    xobj, _pdf = jbig2
    pim = PdfImage(xobj)
    im = pim.as_pil_image()
    assert im.size == (1000, 1520)
    assert im.getpixel((0, 0)) == 0  # Ensure loaded


@needs_decoder
def test_jbig2_decodeparms_null_issue317(jbig2: Any):
    xobj, _pdf = jbig2
    xobj.stream_dict = Object.parse(
        b'''<< /BitsPerComponent 1
               /ColorSpace /DeviceGray
               /Filter [ /JBIG2Decode ]
               /DecodeParms null
               /Height 1520
               /Length 19350
               /Subtype /Image
               /Type /XObject
               /Width 1000
            >>'''
    )
    pim = PdfImage(xobj)
    im = pim.as_pil_image()
    assert im.size == (1000, 1520)
    assert im.getpixel((0, 0)) == 0  # Ensure loaded


@needs_decoder
def test_jbig2_global(first_image_in):
    xobj, _pdf = first_image_in('jbig2global.pdf')
    pim = PdfImage(xobj)
    im = pim.as_pil_image()
    assert im.size == (4000, 2864)
    assert im.getpixel((0, 0)) == 255  # Ensure loaded


@needs_decoder
def test_jbig2_global_palette(first_image_in):
    xobj, _pdf = first_image_in('jbig2global.pdf')
    xobj.ColorSpace = pikepdf.Array(
        [Name.Indexed, Name.DeviceRGB, 1, b'\x00\x00\x00\xff\xff\xff']
    )
    pim = PdfImage(xobj)
    im = pim.as_pil_image()
    assert im.size == (4000, 2864)
    assert im.getpixel((0, 0)) == 255  # Ensure loaded


def test_jbig2_error(first_image_in, patch_jbig2dec: Callable[..., None]):
    xobj, _pdf = first_image_in('jbig2global.pdf')
    pim = PdfImage(xobj)

    def run_claim_broken(args, *pargs, **kwargs):
        if args[1] == '--version':
            return subprocess.CompletedProcess(args, 0, stdout='0.15', stderr='')
        raise subprocess.CalledProcessError(1, 'jbig2dec')

    patch_jbig2dec(run_claim_broken)

    pim = PdfImage(xobj)
    with pytest.raises(DataDecodingError, match="jbig2dec failed to decode"):
        pim.as_pil_image()


def test_jbig2_too_old(first_image_in, patch_jbig2dec: Callable[..., None]):
    xobj, _pdf = first_image_in('jbig2global.pdf')
    pim = PdfImage(xobj)

    def run_claim_old(args, *pargs, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout='0.12', stderr='')

    patch_jbig2dec(run_claim_old)

    pim = PdfImage(xobj)
    with pytest.raises(DependencyError, match='too old'):
        pim.as_pil_image()


def test_jbig2_reports_no_version(first_image_in, patch_jbig2dec: Callable[..., None]):
    xobj, _pdf = first_image_in('jbig2global.pdf')
    pim = PdfImage(xobj)

    # We patch jbig2dec to return a blank version string, or raise an error.
    # Some compiled versions of jbig2dec in the wild such as DietPi OS don't
    # return a version string.
    def run_claim_no_version(args, *pargs, **kwargs):
        if args[1] == '--version':
            return subprocess.CompletedProcess(args, 0, stdout='', stderr='')
        raise subprocess.CalledProcessError(1, 'jbig2dec')

    patch_jbig2dec(run_claim_no_version)

    # Blank version is treated as unknown-but-present; decode then fails.
    pim = PdfImage(xobj)
    with pytest.raises(DataDecodingError, match="jbig2dec failed to decode"):
        pim.as_pil_image()


def test_decode_jbig2_wraps_called_process_error(patch_jbig2dec: Callable[..., None]):
    def run_claim_broken(args, *pargs, **kwargs):
        if args[1] == '--version':
            return subprocess.CompletedProcess(args, 0, stdout='0.15', stderr='')
        raise subprocess.CalledProcessError(1, 'jbig2dec', stderr=b'segment too short')

    patch_jbig2dec(run_claim_broken)
    decoder = pikepdf.jbig2.get_decoder()
    with pytest.raises(DataDecodingError, match="segment too short") as excinfo:
        decoder.decode_jbig2(b'\x00' * 20, b'')
    assert isinstance(excinfo.value.__cause__, subprocess.CalledProcessError)


def invalid_jbig2_image(pdf: Pdf) -> pikepdf.Stream:
    """Build the in-memory JBIG2 image from the #735 report.

    A stream whose data was set from memory (rather than read from a file) is
    the case where qpdf does *not* trap what Pl_JBIG2 throws during
    Pipeline::finish(), so whatever the decoder raised reaches the caller.
    """
    st = pdf.make_stream(b'\x00' * 50)
    st.Type, st.Subtype = Name.XObject, Name.Image
    st.Width, st.Height, st.BitsPerComponent = 20, 20, 1
    st.ColorSpace = Name.DeviceGray
    st.Filter = pikepdf.Array([Name.JBIG2Decode])
    return st


@needs_decoder
def test_jbig2_invalid_payload_is_data_decoding_error():
    """Owner repro from #735: invalid JBIG2 data must not leak RuntimeError."""
    pdf = Pdf.new()
    with pytest.raises(DataDecodingError) as excinfo:
        PdfImage(invalid_jbig2_image(pdf)).as_pil_image()

    # The message must be the decoder's complaint, not a Python traceback smuggled
    # through as text (which is what python_error::what() would have given us).
    msg = str(excinfo.value)
    assert 'failed to decode JBIG2 image data' in msg
    assert 'Traceback' not in msg


class _RaisingDecoder(pikepdf.jbig2.JBIG2DecoderInterface):
    """A decoder that is available but fails with a caller-chosen exception."""

    def __init__(self, exc: BaseException):
        self.exc = exc

    def check_available(self) -> None:
        return None

    def decode_jbig2(self, jbig2: bytes, jbig2_globals: bytes) -> bytes:
        raise self.exc


@pytest.fixture
def raising_decoder():
    original = pikepdf.jbig2.get_decoder()

    def _set(exc: BaseException):
        pikepdf.jbig2.set_decoder(_RaisingDecoder(exc))

    yield _set
    pikepdf.jbig2.set_decoder(original)


@pytest.mark.parametrize(
    'exc',
    [
        DependencyError("my decoder went missing"),
        KeyboardInterrupt(),
        ValueError("decoder bug"),
    ],
    ids=['dependency', 'keyboard-interrupt', 'decoder-bug'],
)
def test_jbig2_non_decoding_errors_keep_their_type(raising_decoder, exc):
    """Only DataDecodingError is relabeled on its way out of Pl_JBIG2.

    Everything else keeps its own type, so an unrelated failure is not reported
    as corrupt JBIG2 data. See JBIG2_DECODE_ERROR_PREFIX in src/core/pikepdf.h.
    """
    raising_decoder(exc)
    pdf = Pdf.new()
    with pytest.raises(type(exc)) as excinfo:
        PdfImage(invalid_jbig2_image(pdf)).as_pil_image()
    assert excinfo.value is exc


def test_jbig2_decoding_error_is_relabeled(raising_decoder):
    raising_decoder(DataDecodingError("decoder said no"))
    pdf = Pdf.new()
    with pytest.raises(DataDecodingError, match="decoder said no"):
        PdfImage(invalid_jbig2_image(pdf)).as_pil_image()


def file_backed_jbig2_image(resources) -> tuple[Pdf, pikepdf.Stream]:
    """A JBIG2 image whose data is read from a file.

    This is the case where qpdf *does* trap what Pl_JBIG2 throws, turning it
    into a warning and an "unfilterable stream" error. Compare
    invalid_jbig2_image().
    """
    pdf = Pdf.open(resources / 'jbig2.pdf')
    return pdf, next(iter(pdf.pages[0].get_images(recursive=False).values()))


@pytest.mark.parametrize(
    'exc',
    [
        DependencyError("my decoder went missing"),
        ValueError("decoder bug"),
        DataDecodingError("decoder said no"),
    ],
    ids=['dependency', 'decoder-bug', 'decoding'],
)
@pytest.mark.parametrize('method', ['as_pil_image', 'read_bytes', 'extract_to'])
def test_jbig2_file_backed_errors_keep_their_identity(
    resources, raising_decoder, exc, method
):
    """The decoder's own exception reaches the caller, whatever qpdf did. #182."""
    raising_decoder(exc)
    pdf, xobj = file_backed_jbig2_image(resources)
    with pdf:
        pim = PdfImage(xobj)
        call = {
            'as_pil_image': pim.as_pil_image,
            'read_bytes': pim.read_bytes,
            'extract_to': lambda: pim.extract_to(stream=BytesIO()),
        }[method]
        with pytest.raises(type(exc)) as excinfo:
            call()
        assert excinfo.value is exc


def test_jbig2_file_backed_keyboard_interrupt_is_not_swallowed(
    resources, raising_decoder
):
    exc = KeyboardInterrupt()
    raising_decoder(exc)
    pdf, xobj = file_backed_jbig2_image(resources)
    with pdf:
        with pytest.raises(KeyboardInterrupt) as excinfo:
            PdfImage(xobj).read_bytes()
        assert excinfo.value is exc


def test_jbig2_stale_decoder_error_is_not_reported_later(resources, raising_decoder):
    # A failure recorded during one read must not resurface from a later,
    # unrelated one.
    raising_decoder(ValueError("decoder bug"))
    pdf, xobj = file_backed_jbig2_image(resources)
    with pdf:
        with pytest.raises(ValueError, match="decoder bug"):
            PdfImage(xobj).read_bytes()
        other = pdf.make_stream(b'not flate data at all', Filter=Name.FlateDecode)
        with pytest.raises(DataDecodingError, match="incorrect header check"):
            other.read_bytes()


def jbig2_globals_cycle(pdf: Pdf, length: int) -> list[pikepdf.Stream]:
    """JBIG2 images that each name the next as /JBIG2Globals, the last the first."""
    streams = [
        pdf.make_stream(
            b'\x00' * 10,
            Filter=Name.JBIG2Decode,
            Type=Name.XObject,
            Subtype=Name.Image,
            Width=8,
            Height=10,
            BitsPerComponent=1,
            ColorSpace=Name.DeviceGray,
        )
        for _ in range(length)
    ]
    for st, globals_ in zip(streams, streams[1:] + streams[:1], strict=True):
        st.DecodeParms = Dictionary(JBIG2Globals=globals_)
    return streams


@pytest.mark.parametrize('length', [1, 2], ids=['self', 'pair'])
def test_jbig2_globals_cycle_is_an_error(length):
    # This used to overflow the native stack, killing the interpreter, before
    # the JBIG2 decoder was even consulted.
    pdf = Pdf.new()
    image = jbig2_globals_cycle(pdf, length)[0]
    with pytest.raises(PdfError, match="unfilterable"):
        image.read_bytes()


@pytest.mark.parametrize('length', [1, 2], ids=['self', 'pair'])
def test_jbig2_globals_cycle_specialized(recording_decoder, length):
    # Asking for JBIG2 decoding reads the globals, which cannot themselves be
    # JBIG2-decoded, so the cycle ends there without reaching the decoder.
    pdf = Pdf.new()
    image = jbig2_globals_cycle(pdf, length)[0]
    with pytest.raises(PdfError):
        image.read_bytes(pikepdf.StreamDecodeLevel.specialized)
    assert recording_decoder.seen == []


@pytest.mark.parametrize('length', [0, 1, 2], ids=['acyclic', 'self', 'pair'])
def test_jbig2_encoded_globals_extract_is_unsupported(recording_decoder, length):
    # Globals that are themselves JBIG2-encoded cannot be read, with or
    # without a cycle; extraction reports the image as unsupported.
    pdf = Pdf.new()
    if length == 0:
        globals_, image = jbig2_globals_cycle(pdf, 2)
        del globals_.DecodeParms
    else:
        image = jbig2_globals_cycle(pdf, length)[0]
    with pytest.raises(UnsupportedImageTypeError):
        PdfImage(image).extract_to(stream=BytesIO())


def test_jbig2_globals_cycle_save_and_reopen():
    pdf = Pdf.new()
    image = jbig2_globals_cycle(pdf, 1)[0]
    pdf.Root.Image = image
    raw = image.read_raw_bytes()
    bio = BytesIO()
    pdf.save(bio)  # qpdf writes the stream unchanged
    with Pdf.open(bio) as reopened:
        reimage = reopened.Root.Image
        assert reimage.Filter == Name.JBIG2Decode
        assert reimage.read_raw_bytes() == raw
        with pytest.raises(PdfError, match="unfilterable"):
            reimage.read_bytes()


def test_jbig2_globals_cycle_array_filter(recording_decoder):
    # The same self-cycle, but the /Filter of the globals is an array that
    # names /JBIG2Decode among other filters, not a bare /JBIG2Decode name.
    pdf = Pdf.new()
    image = pdf.make_stream(b'\x00' * 10)
    image.Filter = pikepdf.Array([Name.FlateDecode, Name.JBIG2Decode])
    image.DecodeParms = Dictionary(JBIG2Globals=image)
    with pytest.raises(PdfError):
        image.read_bytes(pikepdf.StreamDecodeLevel.specialized)
    assert recording_decoder.seen == []


class _RecordingDecoder(JBIG2DecoderInterface):
    """A decoder that records what it was given and returns fixed bytes."""

    def __init__(self):
        self.seen: list[tuple[bytes, bytes]] = []

    def check_available(self) -> None:
        return None

    def decode_jbig2(self, jbig2: bytes, jbig2_globals: bytes) -> bytes:
        self.seen.append((jbig2, jbig2_globals))
        return b'\x42' * 10


@pytest.fixture
def recording_decoder():
    original = pikepdf.jbig2.get_decoder()
    decoder = _RecordingDecoder()
    pikepdf.jbig2.set_decoder(decoder)

    yield decoder
    pikepdf.jbig2.set_decoder(original)


@pytest.mark.parametrize(
    'globals_filter',
    [Name.FlateDecode, pikepdf.Array([Name.FlateDecode])],
    ids=['name', 'array'],
)
def test_jbig2_globals_compressed_reach_decoder(recording_decoder, globals_filter):
    # Globals compressed by a /Filter array that does not name /JBIG2Decode
    # are as legitimate as a bare /FlateDecode name: either way they must be
    # read and reach the decoder.
    pdf = Pdf.new()
    globals_ = pdf.make_stream(zlib.compress(b'globals'), Filter=globals_filter)
    image = pdf.make_stream(b'\x00' * 10, Filter=Name.JBIG2Decode)
    image.DecodeParms = Dictionary(JBIG2Globals=globals_)
    assert image.read_bytes(pikepdf.StreamDecodeLevel.specialized) == b'\x42' * 10
    assert recording_decoder.seen == [(b'\x00' * 10, b'globals')]


def jbig2_segment(number: int, segment_type: int, data: bytes) -> bytes:
    """Build a segment of page 1 that refers to no other segments."""
    return struct.pack('>IBBBI', number, segment_type, 0, 1, len(data)) + data


def blank_jbig2_page(width: int, height: int, *, black: bool = False) -> bytes:
    """Build a page that has no regions, only its default pixel value."""
    flags = 0x04 if black else 0
    return jbig2_segment(0, 48, struct.pack('>IIIIBH', width, height, 0, 0, flags, 0))


def image_streams(xobj: pikepdf.Object) -> tuple[bytes, bytes]:
    parms = xobj.get(Name.DecodeParms)
    if parms is None or Name.JBIG2Globals not in parms:
        return xobj.read_raw_bytes(), b''
    return xobj.read_raw_bytes(), parms.JBIG2Globals.read_bytes()


@needs_builtin
def test_builtin_decoder_is_default():
    assert isinstance(pikepdf.jbig2._default_decoder(), BuiltinJBIG2Decoder)
    assert BuiltinJBIG2Decoder().available()


def test_default_decoder_falls_back_to_jbig2dec(monkeypatch):
    monkeypatch.setattr(pikepdf.jbig2, '_jbig2_builtin_available', lambda: False)
    assert isinstance(pikepdf.jbig2._default_decoder(), JBIG2Decoder)
    assert not BuiltinJBIG2Decoder().available()
    with pytest.raises(DependencyError, match='built without'):
        BuiltinJBIG2Decoder().check_available()


@pytest.mark.skipif(
    _core._jbig2_builtin_available(), reason="built with the JBIG2 decoder"
)
def test_builtin_missing_raises_dependency_error():
    with pytest.raises(DependencyError, match='built without'):
        BuiltinJBIG2Decoder().decode_jbig2(blank_jbig2_page(8, 1), b'')


# Digests of the output of jbig2dec 0.20
@needs_builtin
@pytest.mark.parametrize(
    'filename, digest',
    [
        (
            'jbig2.pdf',
            '364846329dcfdbb02df6c16c50bffafc24c4f6ed5d0a43e83cda0b195ae79eb5',
        ),
        (
            'jbig2global.pdf',
            'e208504bbdc95fc27c97b8e331b4334f954a4782ecd8d65c371a21a5d3bfb9b4',
        ),
    ],
)
def test_builtin_decodes_known_images(first_image_in, filename, digest):
    xobj, _pdf = first_image_in(filename)
    decoded = BuiltinJBIG2Decoder().decode_jbig2(*image_streams(xobj))
    assert hashlib.sha256(decoded).hexdigest() == digest


@needs_builtin
@needs_jbig2dec
@pytest.mark.parametrize('filename', ['jbig2.pdf', 'jbig2global.pdf'])
def test_builtin_agrees_with_jbig2dec(first_image_in, filename):
    xobj, _pdf = first_image_in(filename)
    streams = image_streams(xobj)
    assert BuiltinJBIG2Decoder().decode_jbig2(*streams) == JBIG2Decoder().decode_jbig2(
        *streams
    )


@needs_builtin
@pytest.mark.parametrize(
    'width, black, row',
    [
        (8, False, b'\xff'),
        (8, True, b'\x00'),
        (10, False, b'\xff\xc0'),
        (10, True, b'\x00\x00'),
        (33, False, b'\xff\xff\xff\xff\x80'),
    ],
)
def test_builtin_polarity_and_padding(width, black, row):
    # PDF wants 0 for black, the opposite of JBIG2, and rows padded to a byte.
    page = blank_jbig2_page(width, 3, black=black)
    assert BuiltinJBIG2Decoder().decode_jbig2(page, b'') == row * 3


@needs_builtin
@pytest.mark.parametrize(
    'data, globals_',
    [
        (b'', b''),
        (b'\x00' * 50, b''),
        (blank_jbig2_page(0, 0), b''),
        (blank_jbig2_page(0x3FFFFF, 0x3FFFFF), b''),
        (blank_jbig2_page(8, 8)[:-4], b''),
    ],
    ids=['empty', 'zeros', 'no-pixels', 'huge', 'truncated'],
)
def test_builtin_invalid_data(data, globals_):
    with pytest.raises(DataDecodingError, match='failed to decode JBIG2 image data'):
        BuiltinJBIG2Decoder().decode_jbig2(data, globals_)


@needs_builtin
def test_builtin_tolerates_missing_globals(first_image_in):
    # Like jbig2dec, leave out what cannot be decoded, but keep the page size.
    xobj, _pdf = first_image_in('jbig2global.pdf')
    page, globals_ = image_streams(xobj)
    decoder = BuiltinJBIG2Decoder()
    size = len(decoder.decode_jbig2(page, globals_))
    for damaged in (b'', b'\x01\x02\x03', globals_[:1000]):
        assert decoder.decode_jbig2(page, damaged) == b'\xff' * size


@needs_builtin
def test_builtin_concurrent(first_image_in):
    xobj, _pdf = first_image_in('jbig2global.pdf')
    streams = image_streams(xobj)
    decoder = BuiltinJBIG2Decoder()
    expected = decoder.decode_jbig2(*streams)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: decoder.decode_jbig2(*streams), range(16)))
    assert all(result == expected for result in results)
