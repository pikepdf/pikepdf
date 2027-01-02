# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Producing a base image from a PDF image: filter analysis and extraction.

Two strategies live here:

* **Direct extraction** copies the compressed stream into a standalone image
  file (``.jpg``/``.jp2``/``.tif``) without decoding pixels, when the codec
  permits it (:func:`extract_direct`, :func:`extract_direct_jpx`).
* **Transcoding** decodes the stream to pixels and builds a Pillow image
  (:func:`extract_transcoded` and its ``_transcoded_*`` helpers).

Each function takes the image (``pim``) and reads its metadata through the
properties, so :class:`PdfJpxImage`'s overrides flow through. Pillow is imported
lazily so that ``import pikepdf`` does not import Pillow.
"""

from __future__ import annotations

import warnings
from io import BytesIO
from typing import TYPE_CHECKING, BinaryIO, cast

from pikepdf._core import Pdf, StreamDecodeLevel
from pikepdf.models import _transcoding
from pikepdf.models._image_exceptions import (
    HifiPrintImageNotTranscodableError,
    ImageDecompressionError,
    InvalidPdfImageError,
    UnsupportedImageTypeError,
)
from pikepdf.models.image._bomb import _pillow_pixel_limit
from pikepdf.models.image._colorspace import (
    apply_decode_array_to_palette,
    icc_ncomponents,
)
from pikepdf.models.image._shared import (
    TERMINAL_FILTERS,
    PaletteData,
    RGBDecodeArray,
    _decodeparms_list,
    _metadata_from_obj,
)
from pikepdf.objects import Array, Name

if TYPE_CHECKING:
    from PIL import Image

    from pikepdf.models.image._classes import PdfImage


def remove_simple_filters(pim: PdfImage) -> tuple[bytes, list[str]]:
    """Strip generalized/specialized filters, leaving the terminal codec.

    Returns ``(data, remaining_filters)``. Any number of simple
    (qpdf-decodable) filters wrapping a single terminal codec are peeled
    away; if there is no terminal codec, every filter is decoded. Two or
    more terminal codecs in one chain cannot be decoded by any reader.
    """
    indices = [n for n, filt in enumerate(pim.filters) if filt in TERMINAL_FILTERS]
    if len(indices) > 1:
        raise UnsupportedImageTypeError(
            f"Object {pim.obj.objgen} has two or more terminal image codecs "
            f"in one filter chain: {pim.filters}. Such a chain cannot be "
            "decoded, because each codec produces final image samples."
        )
    if len(indices) == 0:
        # No terminal codec, so every filter is simple - decode them all
        return pim.obj.read_bytes(StreamDecodeLevel.specialized), []

    n = indices[0]
    if n == 0:
        # The only filter is the terminal codec, so return it untouched
        return pim.obj.read_raw_bytes(), pim.filters

    # Put a copy in a temporary PDF so we don't permanently modify pim.
    # qpdf tolerates a /DecodeParms array that is absent or shorter than
    # /Filter (it treats the missing entries as null), so a plain slice is
    # safe; explicit empty <<>> entries, by contrast, make it unfilterable.
    with Pdf.new() as tmp_pdf:
        obj_copy = tmp_pdf.copy_foreign(pim.obj)
        obj_copy.Filter = Array([Name(str(filt)) for filt in pim.filters[:n]])
        # Take the parameters from the copy: those of pim belong to pim's Pdf.
        parms = _metadata_from_obj(obj_copy, 'DecodeParms', _decodeparms_list, [])
        obj_copy.DecodeParms = Array(parms[:n])
        return obj_copy.read_bytes(StreamDecodeLevel.specialized), pim.filters[n:]


# For each base colour space of a palette, the entries that are black and white.
_BLACK_AND_WHITE = {
    'L': (b'\x00', b'\xff'),
    'RGB': (b'\x00\x00\x00', b'\xff\xff\xff'),
    'CMYK': (b'\x00\x00\x00\xff', b'\x00\x00\x00\x00'),
}


def _sample_palette(pim: PdfImage, *, apply_decode_array: bool) -> PaletteData | None:
    """Return the palette, indexed by the stored samples."""
    palette = pim.palette
    if palette is None or not apply_decode_array:
        return palette
    return apply_decode_array_to_palette(pim, palette)


def _ccitt_palette(pim: PdfImage, *, apply_decode_array: bool) -> PaletteData | None:
    """Return the palette of a CCITT image if it changes the image's colours.

    Without a palette, sample 0 is black and sample 1 is white. Returns None
    when the image has no palette or when its palette says the same. A palette
    that cannot be interpreted is taken to be black and white.
    """
    if not pim.indexed:
        return None
    try:
        palette = pim.palette
    except (NotImplementedError, UnsupportedImageTypeError, ValueError):
        palette = None
    if (
        palette is None
        or palette.base_colorspace not in _BLACK_AND_WHITE
        or len(palette.palette) < 2 * len(_BLACK_AND_WHITE[palette.base_colorspace][0])
    ):
        palette = PaletteData('L', b'\x00\xff')
    if apply_decode_array:
        palette = apply_decode_array_to_palette(pim, palette)
    black, white = _BLACK_AND_WHITE[palette.base_colorspace]
    # A 1-bit image uses two entries; the lookup string may be longer.
    entries = palette.palette[: 2 * len(black)]
    if entries == black + white:
        return None
    return PaletteData(palette.base_colorspace, entries)


def _is_white_and_black(palette: PaletteData) -> bool:
    """Return True if palette entry 0 is white and entry 1 is black."""
    black, white = _BLACK_AND_WHITE[palette.base_colorspace]
    return palette.palette == white + black


def extract_direct(
    pim: PdfImage, *, stream: BinaryIO, apply_decode_array: bool = True
) -> str | None:
    """Attempt to extract the image directly to a usable image file.

    Returns the file extension and writes the file to *stream* if the image
    can be produced without transcoding (honoring *apply_decode_array*),
    otherwise returns None so the caller can transcode. CCITTFax can always
    honor /Decode by setting the TIFF photometry tag, which also covers a
    black and white palette, but it declines when the palette has other
    colours. DCT/JPX cannot represent a non-identity /Decode in a copied
    stream, so they decline when one must be applied.

    Args:
        pim: the image to extract
        stream: Writable file stream to write data to, e.g. an open file
        apply_decode_array: Whether the produced file should reflect the
            image's /Decode array.
    """

    def normal_dct_rgb() -> bool:
        # Normal DCTDecode RGB images have the default value of
        # /ColorTransform 1 and are actually in YUV. Such a file can be
        # saved as a standard JPEG. RGB JPEGs without YUV conversion can't
        # be saved as JPEGs, and are probably bugs. Some software in the
        # wild actually produces RGB JPEGs in PDFs (probably a bug).
        DEFAULT_CT_RGB = 1
        ct = DEFAULT_CT_RGB
        if pim.filter_decodeparms[0][1] is not None:
            ct = pim.filter_decodeparms[0][1].get('/ColorTransform', DEFAULT_CT_RGB)
        return pim.mode == 'RGB' and ct == DEFAULT_CT_RGB

    def normal_dct_cmyk() -> bool:
        # Normal DCTDecode CMYKs have /ColorTransform 0 and can be saved.
        # There is a YUVK colorspace but CMYK JPEGs don't generally use it
        DEFAULT_CT_CMYK = 0
        ct = DEFAULT_CT_CMYK
        if pim.filter_decodeparms[0][1] is not None:
            ct = pim.filter_decodeparms[0][1].get('/ColorTransform', DEFAULT_CT_CMYK)
        return pim.mode == 'CMYK' and ct == DEFAULT_CT_CMYK

    data, filters = remove_simple_filters(pim)

    if filters == ['/CCITTFaxDecode']:
        palette = _ccitt_palette(pim, apply_decode_array=apply_decode_array)
        if palette is not None and not _is_white_and_black(palette):
            return None  # A bilevel TIFF cannot hold the palette's colours
        # A bilevel TIFF is grayscale. A black and white palette may be based on a
        # profile for another colour space, which is not valid for it.
        if pim.colorspace == '/ICCBased' and icc_ncomponents(pim) == 1:
            icc = pim._iccstream.read_bytes()
        else:
            icc = None
        stream.write(
            generate_ccitt_header_from_image(
                pim, data, icc=icc, apply_decode_array=apply_decode_array
            )
        )
        stream.write(data)
        return '.tif'
    if filters == ['/DCTDecode'] and (
        pim.mode == 'L' or normal_dct_rgb() or normal_dct_cmyk()
    ):
        # A JPEG file cannot say that its samples need to be remapped. A CMYK
        # file is copied anyway: programs that open one expect the reversed
        # samples that a PDF marks with /Decode [1 0 1 0 1 0 1 0].
        decode = pim._decode_array
        identity = decode == (0.0, 1.0) * (len(decode) // 2)
        if apply_decode_array and not identity and pim.mode != 'CMYK':
            return None
        stream.write(data)
        return '.jpg'

    return None


# The Pillow format to decode each direct-extraction file type with. Pillow
# otherwise picks a decoder by sniffing the bytes, so a stream that declares a
# PDF filter but holds some other format (e.g. EPS, which Pillow hands to
# Ghostscript) would be decoded as that format. Only the encodings a PDF image
# stream can carry are listed: the bytes must match what the filter declares.
# '.tif' is a TIFF wrapper pikepdf builds around /CCITTFaxDecode data.
PIL_FORMAT_FOR_DIRECT_EXTENSION: dict[str, str] = {
    '.jpg': 'JPEG',
    '.jp2': 'JPEG2000',
    '.tif': 'TIFF',
}


def restore_jpeg_samples(im: Image.Image) -> Image.Image:
    """Return a JPEG opened by Pillow with the samples that the file stores.

    Pillow reverses every CMYK JPEG, since Adobe programs write them reversed.
    PDF viewers do not: they use the stored samples, and a PDF whose JPEG is
    reversed has a /Decode array that says so (ISO 32000-2, 8.9.5.2).
    """
    from PIL import ImageChops

    if im.mode != 'CMYK':
        return im
    out = ImageChops.invert(im)
    out.info.update(im.info)
    im.close()
    return out


def extract_direct_jpx(
    pim: PdfImage, *, stream: BinaryIO, apply_decode_array: bool = True
) -> str | None:
    """Direct extraction for JPEG 2000 (JPXDecode) images."""
    # apply_decode_array is accepted for signature compatibility; /Decode is
    # deferred to the JPEG 2000 codec (see _postprocess.apply_decode_array).
    data, filters = remove_simple_filters(pim)
    if filters != ['/JPXDecode']:
        return None
    stream.write(data)
    return '.jp2'


def _transcoded_1248bits(pim: PdfImage, *, apply_decode_array: bool) -> Image.Image:
    """Extract an image when there are 1/2/4/8 bits packed in byte data."""
    stride = 0  # tell Pillow to calculate stride from line width
    scale = 0 if pim.mode == 'L' else 1
    if pim.bits_per_component in (2, 4):
        buffer, stride = _transcoding.unpack_subbyte_pixels(
            pim.read_bytes(), pim.size, pim.bits_per_component, scale
        )
    elif pim.bits_per_component == 8:
        buffer = cast(memoryview, pim.get_stream_buffer())
    else:
        raise InvalidPdfImageError("BitsPerComponent must be 1, 2, 4, or 8")

    sample_palette = _sample_palette(pim, apply_decode_array=apply_decode_array)
    if pim.mode == 'P' and sample_palette is not None:
        base_mode, palette = sample_palette
        im = _transcoding.image_from_buffer_and_palette(
            buffer,
            pim.size,
            stride,
            base_mode,
            palette,
        )
    else:
        im = _transcoding.image_from_byte_buffer(buffer, pim.size, stride)
    return im


def _transcoded_16bit(pim: PdfImage) -> Image.Image:
    """Extract a 16-bit-per-component image.

    16-bit grayscale is produced losslessly as Pillow ``I;16``. Pillow has no
    48/64-bit raw mode, so 16-bit RGB/CMYK are reduced to 8-bit (high byte)
    with a warning.
    """
    from PIL import Image

    if pim.indexed:
        raise UnsupportedImageTypeError("16-bit indexed images are not supported")
    if pim.mode == 'I;16':
        return _transcoding.image_from_int16_buffer(pim.read_bytes(), pim.size)
    if pim.mode in ('RGB', 'CMYK'):
        warnings.warn(
            f"16-bit {pim.mode} image reduced to 8-bit: Pillow has no "
            "48/64-bit-per-pixel mode.",
            UserWarning,
            stacklevel=3,
        )
        data8 = _transcoding.downconvert_int16_to_8bit(pim.read_bytes())
        return Image.frombuffer(pim.mode, pim.size, data8, 'raw', pim.mode, 0, 1)
    raise UnsupportedImageTypeError(repr(pim) + ", " + repr(pim.obj))


def _transcoded_lab(pim: PdfImage) -> Image.Image:
    """Extract a /Lab image as a Pillow ``LAB`` image.

    PDF Lab samples decode (via the /Decode array) to physical L in [0, 100]
    and a*/b* in the colour space's /Range. Pillow's ``LAB`` mode instead
    stores L as 0..255 and a*/b* as 0..255 (with 128 representing zero), so
    each band is remapped with a lookup table. The /Decode remap is therefore
    baked in here and skipped by ``_postprocess.apply_decode_array``.
    """
    from PIL import Image

    if pim.bits_per_component == 16:
        raw = _transcoding.downconvert_int16_to_8bit(pim.read_bytes())
    elif pim.bits_per_component == 8:
        raw = pim.read_bytes()
    else:
        raise UnsupportedImageTypeError("Lab images must be 8 or 16 bits per component")

    decode = cast(RGBDecodeArray, pim._decode_array)

    def lut(dmin: float, dmax: float, *, lightness: bool) -> list[int]:
        out = []
        for s in range(256):
            phys = dmin + (s / 255.0) * (dmax - dmin)
            val = phys / 100.0 * 255.0 if lightness else phys + 128.0
            out.append(round(min(255.0, max(0.0, val))))
        return out

    # Interpret the interleaved L,a,b bytes as a 3-band image and split.
    src = Image.frombuffer('RGB', pim.size, raw, 'raw', 'RGB', 0, 1)
    l_band, a_band, b_band = src.split()
    return Image.merge(
        'LAB',
        (
            l_band.point(lut(decode[0], decode[1], lightness=True)),
            a_band.point(lut(decode[2], decode[3], lightness=False)),
            b_band.point(lut(decode[4], decode[5], lightness=False)),
        ),
    )


def _transcoded_1bit(pim: PdfImage, *, apply_decode_array: bool) -> Image.Image:
    from PIL import Image

    if not pim.image_mask and pim.mode in ('RGB', 'CMYK'):
        raise UnsupportedImageTypeError("1-bit RGB and CMYK are not supported")
    data = pim.read_bytes()

    # Pillow's '1' mode stores a byte per pixel, and Image.frombytes allocates
    # the whole image before it discovers the data is short -- so, as in
    # unpack_subbyte_pixels, the declared /Width and /Height must be backed by
    # real data first. A 1-bit row occupies ceil(width / 8) bytes (rows begin on
    # a byte boundary, ISO 32000-2 §8.9.3).
    width, height = pim.size
    if width <= 0 or height <= 0:
        raise InvalidPdfImageError(f"Image has invalid dimensions {width}x{height}")
    expected = ((width + 7) // 8) * height
    if len(data) < expected:
        raise ImageDecompressionError(
            f"Image data is {len(data)} bytes, but a {width}x{height} image "
            f"at 1 bit per component requires {expected} bytes"
        )

    im = Image.frombytes('1', pim.size, data)

    sample_palette = _sample_palette(pim, apply_decode_array=apply_decode_array)
    if sample_palette is not None:
        base_mode, palette = sample_palette
        im = _transcoding.fix_1bit_palette_image(im, base_mode, palette)

    return im


def _transcoded_mask(pim: PdfImage) -> Image.Image:
    return _transcoded_1bit(pim, apply_decode_array=False)


def _transcoded_jpeg(pim: PdfImage) -> Image.Image:
    """Decode a DCTDecode (JPEG) image with Pillow.

    Used when the JPEG cannot be copied out as a standalone file -- for
    example a non-default /ColorTransform (a YCCK CMYK or a non-YCbCr RGB
    JPEG) -- so it must be decoded to pixels. Pillow's decoder honours the
    JPEG's own markers (the Adobe APP14 transform that signals YCbCr/YCCK),
    which the raw PDF parameters cannot convey.
    """
    from PIL import Image

    data, filters = remove_simple_filters(pim)
    if filters != ['/DCTDecode']:
        raise UnsupportedImageTypeError(repr(pim) + ", " + repr(pim.obj))
    with _pillow_pixel_limit(None):
        im = Image.open(BytesIO(data), formats=('JPEG',))
    try:
        # The JPEG header, not /Width and /Height, determines how much memory
        # decoding allocates, so check its size before loading any pixels.
        # The caller has already checked /Width and /Height; don't warn twice.
        if im.size != (pim.width, pim.height):
            pim._check_pixels(im.width, im.height)
        im.load()
    except Exception:
        im.close()
        raise
    return restore_jpeg_samples(im)


def _transcoded_ccitt(pim: PdfImage, *, apply_decode_array: bool) -> Image.Image:
    """Decode a CCITTFaxDecode image with Pillow and apply its palette.

    Used when the palette holds colours other than black and white, so that the
    image cannot be copied out as a bilevel TIFF.
    """
    from PIL import Image

    data, filters = remove_simple_filters(pim)
    palette = _ccitt_palette(pim, apply_decode_array=apply_decode_array)
    if filters != ['/CCITTFaxDecode'] or palette is None:
        raise UnsupportedImageTypeError(repr(pim) + ", " + repr(pim.obj))
    header = generate_ccitt_header_from_image(pim, data, apply_decode_array=False)
    with (
        _pillow_pixel_limit(None),
        Image.open(BytesIO(header + data), formats=('TIFF',)) as im,
    ):
        return _transcoding.fix_1bit_palette_image(
            im, palette.base_colorspace, palette.palette
        )


def extract_transcoded(
    pim: PdfImage, *, apply_decode_array: bool = True
) -> Image.Image:
    """Decode the image to pixels and build a Pillow image.

    Dispatches to the format-specific helper based on the image's mode, bit
    depth and filters, then attaches an ICC profile (real or synthesized from
    Cal* parameters) when one applies. *apply_decode_array* only concerns
    Indexed images, whose /Decode is applied to the palette. For other images,
    /Decode is applied by ``as_pil_image`` (the pixel-space chokepoint), not
    here, so it is applied exactly once.
    """
    from PIL import Image

    if pim.image_mask:
        return _transcoded_mask(pim)

    if pim.mode in {'DeviceN', 'Separation'}:
        raise HifiPrintImageNotTranscodableError()

    if '/DCTDecode' in pim.filters:
        # A JPEG that declined direct extraction (e.g. a non-default
        # /ColorTransform) is decoded by Pillow rather than read as raw
        # samples, which qpdf cannot produce for DCTDecode at this level.
        im = _transcoded_jpeg(pim)
    elif '/CCITTFaxDecode' in pim.filters:
        im = _transcoded_ccitt(pim, apply_decode_array=apply_decode_array)
    elif pim.colorspace == '/Lab' and not pim.indexed:
        im = _transcoded_lab(pim)
    elif pim.bits_per_component == 16:
        im = _transcoded_16bit(pim)
    elif pim.mode == 'RGB' and pim.bits_per_component == 8:
        # Cannot use the zero-copy .get_stream_buffer here, we have 3-byte
        # RGB and Pillow needs RGBX.
        im = Image.frombuffer('RGB', pim.size, pim.read_bytes(), 'raw', 'RGB', 0, 1)
    elif pim.mode == 'CMYK' and pim.bits_per_component == 8:
        im = Image.frombuffer(
            'CMYK', pim.size, pim.get_stream_buffer(), 'raw', 'CMYK', 0, 1
        )
    # elif pim.mode == '1':
    elif pim.bits_per_component == 1:
        im = _transcoded_1bit(pim, apply_decode_array=apply_decode_array)
    elif pim.mode in ('L', 'P') and pim.bits_per_component <= 8:
        im = _transcoded_1248bits(pim, apply_decode_array=apply_decode_array)
    else:
        raise UnsupportedImageTypeError(repr(pim) + ", " + repr(pim.obj))

    # Note: except for the palette of an Indexed image, /Decode is applied by
    # as_pil_image (the pixel-space chokepoint), not here, so that it is applied
    # exactly once across all code paths.
    if pim.colorspace == '/ICCBased' and pim.icc is not None:
        # Pillow's palettes are RGB, so a gray profile is not valid for them
        if im.mode != 'P' or icc_ncomponents(pim) == 3:
            # types-Pillow leaves ImageCmsProfile.tobytes unannotated
            im.info['icc_profile'] = pim.icc.tobytes()  # type: ignore[no-untyped-call]
    else:
        cal_icc = pim._synthesize_cal_icc()
        if cal_icc is not None:
            im.info['icc_profile'] = cal_icc

    return im


def generate_ccitt_header_from_image(
    pim: PdfImage,
    data: bytes,
    icc: bytes | None = None,
    *,
    apply_decode_array: bool = True,
) -> bytes:
    """Construct a CCITT G3 or G4 header from the PDF metadata."""
    # https://stackoverflow.com/questions/2641770/
    # https://www.itu.int/itudoc/itu-t/com16/tiff-fx/docs/tiff6.pdf

    # Use the /DecodeParms that belong to the /CCITTFaxDecode filter itself.
    # When simple filters are stripped from in front of it, CCITTFaxDecode is
    # no longer at index 0, so its parameters are not decode_parms[0].
    ccitt_parms = next(
        (parms for filt, parms in pim.filter_decodeparms if filt == '/CCITTFaxDecode'),
        None,
    )
    if not ccitt_parms:
        raise ValueError("/CCITTFaxDecode without /DecodeParms")

    expected_defaults = [
        ("/EncodedByteAlign", False),
    ]
    for name, val in expected_defaults:
        if ccitt_parms.get(name, val) != val:
            raise UnsupportedImageTypeError(
                f"/CCITTFaxDecode with decode parameter {name} not equal {val}"
            )

    k = int(ccitt_parms.get("/K", 0))
    t4_options = None
    if k < 0:
        ccitt_group = 4  # Group 4
    elif k > 0:
        ccitt_group = 3  # Group 3 2-D
        t4_options = 1
    else:
        ccitt_group = 3  # Group 3 1-D
    black_is_one = ccitt_parms.get("/BlackIs1", False)
    decode = pim._decode_array
    # PDF spec says:
    # BlackIs1: A flag indicating whether 1 bits shall be interpreted as black
    # pixels and 0 bits as white pixels, the reverse of the normal
    # PDF convention for image data. Default value: false.
    # TIFF spec says:
    # use 0 for white_is_zero (=> black is 1) MINISWHITE
    # use 1 for black_is_zero (=> white is 1) MINISBLACK
    photometry = 1 if black_is_one else 0

    # If Decode is [1, 0] then the photometry is inverted. BlackIs1 is part
    # of CCITT decoding itself and always honored; the /Decode remap is
    # only baked in when the caller wants it applied. That of an Indexed image
    # is part of the palette below.
    if apply_decode_array and not pim.indexed and decode == (1.0, 0.0):
        photometry = 1 - photometry

    # A palette whose entry 0 is white and entry 1 is black inverts it too.
    palette = _ccitt_palette(pim, apply_decode_array=apply_decode_array)
    if palette is not None and _is_white_and_black(palette):
        photometry = 1 - photometry

    img_size = len(data)
    if icc is None:
        icc = b''

    return _transcoding.generate_ccitt_header(
        pim.size,
        data_length=img_size,
        ccitt_group=ccitt_group,
        t4_options=t4_options,
        photometry=photometry,
        icc=icc,
    )
