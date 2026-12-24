# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Integrate JBIG2 image decoding.

pikepdf normally has a built-in decoder. If it was built from source without
one, it falls back to an external program, jbig2dec, which must be installed
separately.
"""

from __future__ import annotations

import os
import sys
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from subprocess import DEVNULL, PIPE, CalledProcessError, CompletedProcess, run
from tempfile import TemporaryDirectory
from typing import Any

from packaging.version import InvalidVersion, Version

from pikepdf._core import (
    DataDecodingError,
    _jbig2_builtin_available,
    _jbig2_builtin_decode,
)
from pikepdf._exceptions import DependencyError

if sys.platform == 'win32':
    from subprocess import CREATE_NO_WINDOW

    CREATION_FLAGS: int = CREATE_NO_WINDOW
else:
    CREATION_FLAGS = 0


class JBIG2DecoderInterface(ABC):
    """pikepdf's C++ expects this Python interface to be available for JBIG2."""

    @abstractmethod
    def check_available(self) -> None:
        """Check if decoder is available. Throws DependencyError if not."""

    @abstractmethod
    def decode_jbig2(self, jbig2: bytes, jbig2_globals: bytes) -> bytes:
        """Decode JBIG2 from jbig2 and globals, returning decoded bytes.

        Raise :class:`pikepdf.DataDecodingError` if the data cannot be decoded.
        An exception raised here reaches the caller of
        :meth:`pikepdf.Object.read_bytes`, :meth:`pikepdf.PdfImage.as_pil_image`
        and similar methods unchanged. Where the stream is decoded as a side
        effect of something else, such as saving, only ``DataDecodingError``
        is reported as a decoding problem.
        """

    def available(self) -> bool:
        """Return True if decoder is available."""
        try:
            self.check_available()
        except DependencyError:
            return False
        else:
            return True


class BuiltinJBIG2Decoder(JBIG2DecoderInterface):
    """JBIG2 decoder that is part of pikepdf.

    It is missing if pikepdf was built from source without a suitable Rust
    toolchain.

    .. versionadded:: 10.20
    """

    def check_available(self) -> None:
        """Check if pikepdf was built with this decoder."""
        if not _jbig2_builtin_available():
            raise DependencyError("pikepdf was built without its JBIG2 decoder")

    def decode_jbig2(self, jbig2: bytes, jbig2_globals: bytes) -> bytes:
        """Decode JBIG2 from binary data, returning decoded bytes."""
        self.check_available()
        return _jbig2_builtin_decode(jbig2, jbig2_globals)


class JBIG2Decoder(JBIG2DecoderInterface):
    """JBIG2 decoder that runs the external program jbig2dec."""

    def __init__(
        self,
        *,
        subprocess_run: Callable[..., CompletedProcess[Any]] = run,
        creationflags: int = CREATION_FLAGS,
    ) -> None:
        """Initialize the decoder."""
        self._run = subprocess_run
        self._creationflags = creationflags

    def check_available(self) -> None:
        """Check if jbig2dec is installed and usable."""
        version = self._version()
        if version is not None and version < Version('0.15'):
            raise DependencyError("jbig2dec is too old (older than version 0.15)")

    def decode_jbig2(self, jbig2: bytes, jbig2_globals: bytes) -> bytes:
        """Decode JBIG2 from binary data, returning decode bytes."""
        with TemporaryDirectory(prefix='pikepdf-', suffix='.jbig2') as tmpdir:
            image_path = Path(tmpdir) / "image"
            global_path = Path(tmpdir) / "global"
            output_path = Path(tmpdir) / "outfile"

            args = [
                "jbig2dec",
                "--embedded",
                "--format",
                "png",
                "--output",
                os.fspath(output_path),
            ]

            # Get the raw stream, because we can't decode im_obj
            # (that is why we're here).
            # (Strictly speaking we should remove any non-JBIG2 filters if double
            # encoded).
            image_path.write_bytes(jbig2)

            if len(jbig2_globals) > 0:
                global_path.write_bytes(jbig2_globals)
                args.append(os.fspath(global_path))

            args.append(os.fspath(image_path))

            try:
                self._run(
                    args,
                    stdout=DEVNULL,
                    stderr=PIPE,
                    check=True,
                    creationflags=self._creationflags,
                )
            except FileNotFoundError as e:
                raise DependencyError("jbig2dec - not installed or not found") from e
            except CalledProcessError as e:
                detail = e.stderr
                if isinstance(detail, bytes):
                    detail = detail.decode("utf-8", errors="replace")
                detail = (detail or "").strip()
                msg = (
                    "jbig2dec failed to decode JBIG2 image data"
                    f" (exit status {e.returncode})"
                )
                if detail:
                    msg = f"{msg}: {detail}"
                raise DataDecodingError(msg) from e
            from PIL import Image

            # jbig2dec writes PNG as asked, or PBM if it was built without
            # libpng. Accept only those, never a format sniffed from the bytes.
            with Image.open(output_path, formats=('PNG', 'PPM')) as im:
                return im.tobytes()

    def _version(self) -> Version | None:
        try:
            proc = self._run(
                ['jbig2dec', '--version'],
                stdout=PIPE,
                check=True,
                encoding='ascii',
                creationflags=self._creationflags,
            )
        except (CalledProcessError, FileNotFoundError) as e:
            raise DependencyError("jbig2dec - not installed or not found") from e
        else:
            result = proc.stdout
            version_str = result.replace(
                'jbig2dec', ''
            ).strip()  # returns "jbig2dec 0.xx"
            try:
                return Version(version_str)
            except InvalidVersion:
                return None


def _default_decoder() -> JBIG2DecoderInterface:
    if _jbig2_builtin_available():
        return BuiltinJBIG2Decoder()
    return JBIG2Decoder()


_jbig2_decoder: JBIG2DecoderInterface = _default_decoder()


def get_decoder() -> JBIG2DecoderInterface:
    """Return an instance of a JBIG2 decoder."""
    return _jbig2_decoder


def set_decoder(jbig2_decoder: JBIG2DecoderInterface) -> None:
    """Set the JBIG2 decoder to use."""
    global _jbig2_decoder
    _jbig2_decoder = jbig2_decoder
