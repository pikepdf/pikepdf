# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Pixel-space post-processing of a decoded image: /Decode array and masks.

These run after a base Pillow image has been produced (by direct extraction or
transcoding). They read the image's metadata through ``pim``'s properties, so
they apply uniformly across all extraction paths. Pillow is imported lazily so
that ``import pikepdf`` does not import Pillow.
"""

from __future__ import annotations

import warnings
from typing import TYPE_CHECKING

from pikepdf.models import _transcoding
from pikepdf.models.image._shared import _array_list
from pikepdf.objects import Array, Stream

if TYPE_CHECKING:
    from PIL import Image

    from pikepdf.models.image._classes import PdfImage


def apply_decode_array(pim: PdfImage, im: Image.Image) -> Image.Image:
    """Apply the /Decode array to a decoded image, in pixel space.

    The /Decode array linearly remaps each stored sample value to an output
    color value (PDF 1.7 §8.9.5.2). The default array is the identity map
    and a no-op. This operates in Pillow's 8-bit-per-band space via a
    per-band lookup table, so it works uniformly whether the pixels came
    from transcoding or from decoding a JPEG/JPX stream.

    Indexed images are skipped: their /Decode array remaps palette
    *indices*, not color values, so it was applied to the palette when the
    image was extracted.
    """
    from PIL import ImageChops

    # Only images carrying an explicit /Decode need adjustment; without one
    # the default (identity) map applies and the data is already correct.
    raw_decode = pim._metadata('Decode', _array_list, [])
    if not raw_decode:
        return im

    # /Decode is ignored for JPEG 2000 images (ISO 32000-2, 7.4.9).
    if '/JPXDecode' in pim.filters:
        return im

    # /Lab images bake their /Decode remap into the LAB transcode.
    if pim.colorspace == '/Lab':
        return im

    # Indexed images apply /Decode to the palette.
    if pim.indexed:
        return im

    decode = pim._decode_array
    nbands = len(im.getbands())
    if len(decode) != 2 * nbands:
        # Length disagrees with the decoded image; refuse to guess.
        return im

    # Identity map: nothing to do.
    if all(decode[2 * i : 2 * i + 2] == (0.0, 1.0) for i in range(nbands)):
        return im

    # 16-bit grayscale cannot use the 8-bit lookup table below. Honour the
    # only common non-identity map, the reversal [1, 0] (via a 32-bit
    # intermediate, since Pillow cannot point() an I;16 image); warn and skip
    # any arbitrary map.
    if im.mode == 'I;16':
        if decode == (1.0, 0.0):
            out = im.convert('I').point(lambda p: 65535 - p).convert('I;16')
            out.info.update(im.info)
            return out
        warnings.warn(
            "A non-trivial /Decode array on a 16-bit grayscale image is not applied.",
            UserWarning,
            stacklevel=2,
        )
        return im

    # Bilevel images can only represent two values, so the sole meaningful
    # non-identity map is the reversal [1, 0]; handle it without leaving
    # mode '1'. Any other map requires the 8-bit lookup-table path below.
    if im.mode == '1' and decode == (1.0, 0.0):
        out = ImageChops.invert(im)
        out.info.update(im.info)
        return out

    if im.mode == '1':
        im = im.convert('L')
        nbands = 1

    lut: list[int] = []
    for i in range(nbands):
        dmin, dmax = decode[2 * i], decode[2 * i + 1]
        lut.extend(
            round(min(1.0, max(0.0, dmin + (p / 255.0) * (dmax - dmin))) * 255)
            for p in range(256)
        )
    out = im.point(lut)
    out.info.update(im.info)
    return out


def _mask_grayscale(im: Image.Image) -> Image.Image:
    # Pillow clips 16-bit samples above 255 on conversion to L or RGB.
    # Keep the high byte, as for 16-bit RGB and CMYK images.
    if im.mode == 'I;16':
        im = im.convert('I').point(lambda p: p / 256)
    return im.convert('L')


def apply_mask(pim: PdfImage, im: Image.Image) -> Image.Image:
    """Composite an attached /SMask or /Mask into an alpha channel.

    Returns *im* unchanged when no mask is present. A colour-key mask of a palette
    image makes entries of the palette transparent instead, which keeps the image's
    mode and pixels. Pillow has no 16-bit grayscale mode with an alpha channel, so
    I;16 is reduced to LA with a warning. A bilevel image becomes LA if it has a
    colour-key mask. Other modes that cannot carry an alpha channel (CMYK, LAB, and 1
    with other masks) are converted to RGBA with a warning.
    """
    if im.mode == 'P' and pim.indexed and not isinstance(pim.obj.get('/SMask'), Stream):
        mask = pim.obj.get('/Mask')
        if isinstance(mask, Array):
            return _apply_colorkey_to_palette(pim, mask, im)

    alpha = build_alpha_band(pim, im.size)
    if alpha is None:
        return im

    info = dict(im.info)
    if im.mode == 'L':
        im.putalpha(alpha)
    elif im.mode == 'I;16':
        # Stay grayscale: a gray ICC profile is not valid for an RGB image.
        warnings.warn(
            "16-bit grayscale image with a mask reduced to 8-bit: Pillow has no "
            "16-bit grayscale mode with an alpha channel.",
            UserWarning,
            stacklevel=3,
        )
        im = _mask_grayscale(im)
        im.putalpha(alpha)
    elif im.mode == '1' and not (
        isinstance(pim.obj.get('/SMask'), Stream)
        or isinstance(pim.obj.get('/Mask'), Stream)
    ):
        # Only a colour-key mask, since soft and explicit masks return RGBA until v11
        im = im.convert('L')
        im.putalpha(alpha)
    elif im.mode == 'RGB':
        im.putalpha(alpha)
    elif im.mode == 'P':
        im = im.convert('RGB')
        im.putalpha(alpha)
    else:
        warnings.warn(
            f"A {im.mode} image carries a mask but that mode cannot hold an "
            "alpha channel; converting to RGBA.",
            UserWarning,
            stacklevel=3,
        )
        if im.mode == 'CMYK':
            # The profile is not valid for an RGB image. convert() copies im.info.
            info.pop('icc_profile', None)
            im.info.pop('icc_profile', None)
        im = im.convert('RGB')
        im.putalpha(alpha)
    im.info.update(info)
    return im


def _apply_colorkey_to_palette(
    pim: PdfImage, mask: Array, im: Image.Image
) -> Image.Image:
    """Mark the palette entries in a colour-key /Mask range as transparent.

    Uses ``info['transparency']`` like Pillow does for a PNG or GIF: the index of the
    entry if there is only one, or else the alpha of each entry as bytes.
    """
    ranges = _colorkey_ranges(mask)
    if ranges is None or len(ranges) != 2:
        return im
    low, high = max(ranges[0], 0), min(ranges[1], (1 << pim.bits_per_component) - 1)
    masked = list(range(low, high + 1))
    if pim.bits_per_component == 1:
        # Pillow gives the pixels of these images the values 0 and 255
        masked = [255 * n for n in masked]
    if len(masked) == 1:
        im.info['transparency'] = masked[0]
    elif masked:
        im.info['transparency'] = bytes(0 if n in masked else 255 for n in range(256))
    return im


def _colorkey_ranges(mask: Array) -> list[int] | None:
    """Return the numbers of a colour-key /Mask, or None if it is malformed."""
    try:
        return [int(v) for v in mask]
    except (TypeError, ValueError):
        return None


def build_alpha_band(pim: PdfImage, base_size: tuple[int, int]) -> Image.Image | None:
    """Build an ``L`` alpha band from /SMask or /Mask, resized to *base_size*.

    Precedence: a soft mask (/SMask) wins over an explicit or colour-key
    /Mask; combining both is not supported. /SMaskInData (JPEG 2000) is left
    to the codec and handled when Pillow surfaces the alpha itself. Returns
    None when no usable mask is present.
    """
    from PIL import ImageChops

    # Deferred import to avoid an import cycle: PdfImage (in this package)
    # constructs the mask sub-images, but this module is imported while the
    # class module is still loading.
    from pikepdf.models.image import PdfImage

    smask = pim.obj.get('/SMask')
    if isinstance(smask, Stream):
        if '/Matte' in smask:
            warnings.warn(
                "/SMask has a /Matte entry (pre-multiplied alpha) which "
                "pikepdf does not undo; colours near edges may be off.",
                UserWarning,
                stacklevel=4,
            )
        smask_pim = PdfImage(smask)
        alpha = _mask_grayscale(smask_pim.as_pil_image(apply_mask=False))
        if alpha.size != base_size:
            alpha = alpha.resize(base_size)
        return alpha

    mask = pim.obj.get('/Mask')
    if isinstance(mask, Stream):
        mask_pim = PdfImage(mask)
        mask_im = mask_pim.as_pil_image(apply_mask=False).convert('L')
        # A stencil mask paints where the decoded sample is 0 and masks out
        # where it is 1, so alpha is the inverse of the mask's luminance.
        alpha = ImageChops.invert(mask_im)
        if alpha.size != base_size:
            alpha = alpha.resize(base_size)
        return alpha
    if isinstance(mask, Array):
        return colorkey_alpha(pim, mask, base_size)

    return None


# The filters that qpdf cannot decode, so read_bytes() does not return samples
_IMAGE_CODECS = {'/DCTDecode', '/JPXDecode', '/CCITTFaxDecode', '/JBIG2Decode'}


def colorkey_alpha(
    pim: PdfImage, mask: Array, base_size: tuple[int, int]
) -> Image.Image | None:
    """Build an alpha band from a colour-key /Mask range array.

    The ranges are of samples as they are stored, before /Decode is applied. In an
    indexed image they are palette indices.
    """
    ranges = _colorkey_ranges(mask)
    if ranges is None:
        return None
    if pim.indexed or pim.mode in ('1', 'L'):
        if len(ranges) != 2:
            return None
        samples = _single_component_samples(pim)
        if samples is not None:
            low, high = ranges
            return samples.point([0 if low <= n <= high else 255 for n in range(256)])
    elif pim.bits_per_component == 8 and pim.mode in ('RGB', 'CMYK'):
        nbands = {'RGB': 3, 'CMYK': 4}[pim.mode]
        if len(ranges) != 2 * nbands:
            return None
        if _IMAGE_CODECS.isdisjoint(pim.filters):
            data = pim.read_bytes()
        else:
            im = pim.as_pil_image(apply_decode_array=False, apply_mask=False)
            data = im.tobytes() if im.mode == pim.mode else b''
        if data:
            return _transcoding.colorkey_alpha(data, base_size, nbands, ranges)
    warnings.warn(
        f"Colour-key /Mask is not supported for this {pim.bits_per_component}-bit "
        f"{pim.mode} image; it was not applied.",
        UserWarning,
        stacklevel=4,
    )
    return None


def _single_component_samples(pim: PdfImage) -> Image.Image | None:
    """Return the stored samples of a gray or indexed image as an ``L`` image."""
    from PIL import Image

    bits = pim.bits_per_component
    if not _IMAGE_CODECS.isdisjoint(pim.filters):
        im = pim.as_pil_image(apply_decode_array=False, apply_mask=False)
        if im.mode == '1':
            return im.convert('L').point(lambda p: p // 255)
        return im if im.mode == 'L' and bits == 8 else None
    if bits == 1:
        im = Image.frombytes('1', pim.size, pim.read_bytes())
        return im.convert('L').point(lambda p: p // 255)
    if bits in (2, 4):
        unpacked, stride = _transcoding.unpack_subbyte_pixels(
            pim.read_bytes(), pim.size, bits, scale=1
        )
        return _transcoding.image_from_byte_buffer(unpacked, pim.size, stride)
    if bits == 8:
        return _transcoding.image_from_byte_buffer(pim.read_bytes(), pim.size, 0)
    return None
