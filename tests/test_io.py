# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: CC0-1.0

from __future__ import annotations

import errno
import io
import logging
import os
import os.path
import pathlib
import stat
import subprocess
import sys
import tempfile
import threading
from io import BytesIO, FileIO
from shutil import copy

import pytest

import pikepdf
from pikepdf import Pdf, PdfError
from pikepdf._io import atomic_overwrite, atomic_write_verified, input_fd, output_fd

# pylint: disable=redefined-outer-name


@pytest.fixture
def sandwich(resources):
    # Has XMP, docinfo, <?adobe-xap-filters esc="CRLF"?>, shorthand attribute XMP
    with Pdf.open(resources / 'sandwich.pdf') as pdf:
        yield pdf


class LimitedBytesIO(BytesIO):
    """Version of BytesIO that only accepts small reads/writes."""

    def write(self, b):
        amt = min(len(b), 100)
        return super().write(b[:amt])


def test_weird_output_stream(sandwich):
    bio = BytesIO()
    lbio = LimitedBytesIO()
    sandwich.save(bio, static_id=True)
    sandwich.save(lbio, static_id=True)
    assert bio.getvalue() == lbio.getvalue()


def test_overwrite_with_memory_file(outdir):
    (outdir / 'example.pdf').touch()
    pdf = Pdf.new()
    pdf.save(outdir / 'example.pdf')


def test_overwrite_input(resources, outdir):
    copy(resources / 'sandwich.pdf', outdir / 'sandwich.pdf')
    with Pdf.open(outdir / 'sandwich.pdf') as p:
        with pytest.raises(ValueError, match=r'overwrite input file'):
            p.save(outdir / 'sandwich.pdf')


def test_overwrite_input_stream_bytesio(resources):
    bio = BytesIO((resources / 'sandwich.pdf').read_bytes())
    original = bio.getvalue()
    with Pdf.open(bio) as p:
        with pytest.raises(ValueError, match=r'overwrite input file'):
            p.save(bio)
        assert bio.getvalue() == original
        # The Pdf is still readable from its input
        assert len(p.pages[0].Contents.read_bytes()) > 0


def test_overwrite_input_stream_file(resources, tmp_path):
    copy(resources / 'sandwich.pdf', tmp_path / 'sandwich.pdf')
    original = (tmp_path / 'sandwich.pdf').read_bytes()
    with open(tmp_path / 'sandwich.pdf', 'r+b') as f, Pdf.open(f) as p:
        with pytest.raises(ValueError, match=r'overwrite input file'):
            p.save(f)
    assert (tmp_path / 'sandwich.pdf').read_bytes() == original


@pytest.mark.parametrize('open_by', ['path', 'stream'])
def test_overwrite_input_via_other_stream(resources, tmp_path, open_by):
    """A different stream on the input file is refused too."""
    path = tmp_path / 'sandwich.pdf'
    copy(resources / 'sandwich.pdf', path)
    original = path.read_bytes()
    with open(path, 'rb') as fin:
        with Pdf.open(path if open_by == 'path' else fin) as p:
            with open(path, 'r+b') as fout:
                with pytest.raises(ValueError, match=r'overwrite input file'):
                    p.save(fout)
    assert path.read_bytes() == original


def test_overwrite_input_stream_allowed_with_allow_overwriting_input(
    resources, tmp_path
):
    path = tmp_path / 'sandwich.pdf'
    copy(resources / 'sandwich.pdf', path)
    with Pdf.open(path, allow_overwriting_input=True) as p:
        with open(path, 'r+b') as fout:
            p.save(fout)
            fout.truncate()
    with Pdf.open(path) as p:
        assert len(p.pages) == 1


def test_save_to_unrelated_stream_after_opening_stream(resources):
    bio = BytesIO((resources / 'sandwich.pdf').read_bytes())
    with Pdf.open(bio) as p:
        out = BytesIO()
        p.save(out)
        assert out.getvalue().startswith(b'%PDF-')


def test_fail_only_overwrite_input_check(monkeypatch, resources, outdir):
    copy(resources / 'sandwich.pdf', outdir / 'sandwich.pdf')
    with Pdf.open(outdir / 'sandwich.pdf') as p:

        def mockraise(*args):
            raise OSError("samefile mocked")

        monkeypatch.setattr(pathlib.Path, 'samefile', mockraise)
        with pytest.raises(OSError, match=r'samefile mocked'):
            p.save(outdir / 'wouldwork.pdf')


class BadBytesIO(BytesIO):
    """Version of BytesIO that reports more bytes written than actual."""

    def write(self, b):
        super().write(b)
        return len(b) + 1


class WrongTypeBytesIO(BytesIO):
    """Returns wrong type."""

    def write(self, b):  # pylint: disable=unused-argument
        return None  # most likely wrong return type


class NegativeOneBytesIO(BytesIO):
    def write(self, b):  # pylint: disable=unused-argument
        return -1


@pytest.mark.parametrize(
    'bio_class,exc_type',
    [
        (BadBytesIO, ValueError),
        (WrongTypeBytesIO, TypeError),
        (NegativeOneBytesIO, PdfError),
    ],
)
def test_invalid_output_stream(sandwich, bio_class, exc_type):
    bio = bio_class()
    with pytest.raises(exc_type):
        sandwich.save(bio, static_id=True)


class ExpectedError(Exception):
    pass


def test_file_without_fileno(resources):
    class FileWithoutFileNo(FileIO):
        def fileno(self):
            raise ExpectedError("nope!")

    f = FileWithoutFileNo(resources / 'pal.pdf', 'rb')
    with pytest.raises(ExpectedError):
        Pdf.open(f, access_mode=pikepdf._core.AccessMode.mmap_only)

    # Confirm we automatically fallback to stream
    with Pdf.open(f, access_mode=pikepdf._core.AccessMode.mmap) as pdf:
        assert pdf.filename


def test_file_deny_mmap(resources, monkeypatch):
    import mmap

    def raises_oserror(*args, **kwargs):
        raise OSError("This file is temporarily not mmap-able")

    monkeypatch.setattr(mmap, 'mmap', raises_oserror)
    with pytest.raises(OSError):
        Pdf.open(resources / 'pal.pdf', access_mode=pikepdf._core.AccessMode.mmap_only)

    with Pdf.open(
        resources / 'pal.pdf', access_mode=pikepdf._core.AccessMode.default
    ) as pdf:
        assert len(pdf.pages) == 1


def test_mmap_only_file(resources):
    class UnreadableFile(FileIO):
        def readinto(self, *args):
            raise ExpectedError("can't read, you have to mmap me")

        read = readinto  # PyPy uses read() not readinto()

    f = UnreadableFile(resources / 'pal.pdf', 'rb')
    with pytest.raises(ExpectedError):
        Pdf.open(f, access_mode=pikepdf._core.AccessMode.stream)


def _everything(pdf):
    """Read every object and stream, so that the whole input is consumed."""
    out = []
    for obj in pdf.objects:
        out.append(repr(obj))
        if isinstance(obj, pikepdf.Stream):
            out.append(obj.read_raw_bytes())
    return out


def test_input_fd(resources, tmp_path):
    with open(resources / 'pal.pdf', 'rb') as f:
        assert input_fd(f) == f.fileno()
    assert input_fd(f) is None  # closed
    with open(resources / 'pal.pdf', 'rb', buffering=0) as f:
        assert input_fd(f) == f.fileno()
    with open(tmp_path / 'rw.pdf', 'w+b') as f:
        assert input_fd(f) == f.fileno()
    with open(tmp_path / 'w.pdf', 'wb') as f:
        assert input_fd(f) is None  # not readable
    assert input_fd(BytesIO()) is None

    class Subclass(FileIO):
        pass

    with Subclass(resources / 'pal.pdf', 'rb') as f:
        assert input_fd(f) is None  # may override read methods


@pytest.mark.skipif(not hasattr(os, 'mkfifo'), reason="needs FIFOs")
def test_input_fd_rejects_non_regular_file(tmp_path):
    fifo = tmp_path / 'fifo'
    os.mkfifo(fifo)
    fd = os.open(fifo, os.O_RDWR)  # read-write, so opening does not block
    with open(fd, 'rb') as f:
        assert input_fd(f) is None


@pytest.fixture
def input_fd_results(monkeypatch):
    """Record what input_fd() returned each time opening a Pdf consulted it."""
    results = []

    def spy(stream):
        results.append(input_fd(stream))
        return results[-1]

    monkeypatch.setattr(pikepdf._io, 'input_fd', spy)
    return results


def _assert_stream_unmoved(stream):
    # POSIX reads are positioned, so they leave the Python stream we created
    # where it was. Windows has to seek the descriptor to read from it.
    if os.name != 'nt':
        assert stream.tell() == 0


@pytest.mark.parametrize('access_mode', ['default', 'stream'])
def test_open_filename_reads_descriptor_directly(
    resources, access_mode, input_fd_results
):
    # When pikepdf opens the file itself, it reads through the descriptor
    with Pdf.open(
        resources / 'pal.pdf', access_mode=getattr(pikepdf.AccessMode, access_mode)
    ) as pdf:
        _everything(pdf)
        assert input_fd_results == [pdf._input_stream.fileno()]
        _assert_stream_unmoved(pdf._input_stream)


def test_open_stream_is_read_through_python(resources, input_fd_results):
    # A stream the caller passed in is only ever used through its methods,
    # even if it is a plain file that would otherwise qualify.
    with open(resources / 'pal.pdf', 'rb') as f:
        with Pdf.open(f) as pdf:
            _everything(pdf)
            assert input_fd_results == []
            assert f.tell() != 0


def test_open_filename_falls_back_from_mmap_to_descriptor(
    resources, monkeypatch, input_fd_results
):
    import mmap

    def raises_oserror(*args, **kwargs):
        raise OSError("This file is temporarily not mmap-able")

    monkeypatch.setattr(mmap, 'mmap', raises_oserror)
    with Pdf.open(resources / 'pal.pdf', access_mode=pikepdf.AccessMode.mmap) as pdf:
        _everything(pdf)
        assert input_fd_results == [pdf._input_stream.fileno()]
        _assert_stream_unmoved(pdf._input_stream)


@pytest.mark.parametrize('access_mode', ['mmap', 'mmap_only'])
def test_open_filename_prefers_mmap(resources, access_mode, input_fd_results):
    with Pdf.open(
        resources / 'pal.pdf', access_mode=getattr(pikepdf.AccessMode, access_mode)
    ) as pdf:
        _everything(pdf)
        assert input_fd_results == []


def test_open_filename_unqualified_stream_uses_python(
    resources, monkeypatch, input_fd_results
):
    # If the stream we opened is not a plain file, fall back to its methods.
    monkeypatch.setattr(
        pikepdf._methods, 'open', lambda f, mode: FileIOSubclass(f, mode), raising=False
    )
    with Pdf.open(resources / 'pal.pdf') as pdf:
        _everything(pdf)
        assert input_fd_results == [None]
        assert pdf._input_stream.tell() != 0


class FileIOSubclass(FileIO):
    pass


@pytest.mark.parametrize(
    'name',
    [
        'pal.pdf',
        'newline-buffer-test.pdf',
        'fourpages.pdf',
        'outlines.pdf',
        'sandwich.pdf',
        'content-stream-errors.pdf',
    ],
)
def test_descriptor_reads_match_stream_reads(resources, name):
    with open(resources / name, 'rb') as f:
        with Pdf.open(resources / name) as by_fd, Pdf.open(f) as by_stream:
            assert _everything(by_fd) == _everything(by_stream)
            assert by_fd.get_warnings() == by_stream.get_warnings()


def _outcome(filename_or_stream, description):
    try:
        with Pdf.open(filename_or_stream) as pdf:
            return (
                _everything(pdf),
                [w.replace(description, 'INPUT') for w in pdf.get_warnings()],
            )
    except PdfError as e:
        return str(e).replace(description, 'INPUT')


@pytest.mark.parametrize('padding', [0, 1, 4000, 16300, 16384, 16390, 70000])
@pytest.mark.parametrize('truncate', [None, 0, 1, 9, -40])
def test_descriptor_reads_match_stream_reads_damaged(tmp_path, padding, truncate):
    # There is no xref table, so qpdf scans the whole file line by line to
    # recover objects, exercising end of file and line ending handling with
    # line endings of all kinds falling on and around buffer boundaries.
    path = tmp_path / 'damaged.pdf'
    data = (
        b'%PDF-1.4\r\n'
        + b'%' * padding
        + b'\r\n\r1 0 obj\r<< /Type /Catalog /Pages 2 0 R >>\n\nendobj\n\r'
        + b'2 0 obj\r\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\rendobj\r\r\n\n'
        + b'3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 9 9] >> endobj\n'
        + b'%\n' * 5000
        + b'trailer << /Root 1 0 R >>\r\n'
    )
    path.write_bytes(data[:truncate])

    with open(path, 'rb') as f:
        by_stream = _outcome(f, f'stream {f}')
    assert _outcome(path, str(path)) == by_stream


def test_descriptor_reads_from_threads(resources):
    # Reads release the GIL and do not share a file position
    def work():
        with Pdf.open(resources / 'fourpages.pdf') as pdf:
            _everything(pdf)

    threads = [threading.Thread(target=work) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


class _MisbehavingStream(io.RawIOBase):
    def __init__(self, data):
        self._bio = BytesIO(data)

    def readable(self):
        return True

    def seekable(self):
        return True

    def seek(self, offset, whence=io.SEEK_SET):
        return self._bio.seek(offset, whence)

    def tell(self):
        return self._bio.tell()


class _OverReportingStream(_MisbehavingStream):
    # Consumes more of the underlying data than was requested and says so,
    # as a broken wrapper that reads to the end of its own chunk might.
    def readinto(self, b):
        n = self._bio.readinto(b)
        self._bio.seek(100, io.SEEK_CUR)
        return n + 100 if n else n


class _NonBlockingStream(_MisbehavingStream):
    # A non-blocking stream signals "no data available right now" with None.
    def readinto(self, b):
        return None


def test_stream_read_overreport(resources):
    # A file object that reports more bytes than were requested must raise,
    # not make qpdf read past its buffer or silently skip consumed bytes.
    data = (resources / 'pal-1bit-trivial.pdf').read_bytes()
    with pytest.raises(ValueError, match='more bytes than requested'):
        Pdf.open(
            _OverReportingStream(data), access_mode=pikepdf._core.AccessMode.stream
        )


def test_stream_read_nonblocking(resources):
    data = (resources / 'pal-1bit-trivial.pdf').read_bytes()
    with pytest.raises(ValueError, match='non-blocking'):
        Pdf.open(_NonBlockingStream(data), access_mode=pikepdf._core.AccessMode.stream)


def test_save_bytesio(resources, outpdf):
    with Pdf.open(resources / 'fourpages.pdf') as input_:
        pdf = Pdf.new()
        for page in input_.pages:
            pdf.pages.append(page)
        bio = BytesIO()
        pdf.save(bio, static_id=True)
        bio_value = bio.getvalue()
        assert bio_value != b''
        pdf.save(outpdf, static_id=True)
        assert outpdf.read_bytes() == bio_value


@pytest.mark.skipif(
    hasattr(os, 'geteuid') and os.geteuid() == 0, reason="root can override permissions"
)
def test_save_failure(sandwich, outdir):
    dest = outdir / 'notwritable.pdf'

    # This should work on Windows since Python maps the read-only bit
    dest.touch(mode=0o444, exist_ok=False)
    if dest.stat().st_mode & 0o400 != 0o400:
        pytest.skip("Couldn't create a read-only file")

    # Now try to overwrite
    with pytest.raises(PermissionError, match="denied"):
        sandwich.save(dest)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
def test_stop_iteration_on_close(resources):
    class StopIterationOnClose(BytesIO):
        def close(self):
            raise StopIteration('To simulate weird generator behavior')

    # Inspired by https://github.com/pikepdf/pikepdf/issues/114
    stream = StopIterationOnClose((resources / 'pal-1bit-trivial.pdf').read_bytes())
    pdf = Pdf.open(stream)  # no with clause
    pdf.close()


def test_read_after_close(resources):
    pdf = Pdf.open(resources / 'pal.pdf')  # no with clause
    contents = pdf.pages[0].Contents
    pdf.close()
    with pytest.raises(PdfError, match="closed input source"):
        contents.read_raw_bytes()


# Regression for https://github.com/pikepdf/pikepdf/issues/732
#
# Opening a Pdf from a filename makes pikepdf open the file as a Python stream;
# the input source's destructor then calls back into Python to close it. If the
# Pdf is held only by a transient on the evaluation stack (the list literal
# below) and a *later* element raises, the Pdf is deallocated while a Python
# exception is still in flight. The destructor must neither let an exception
# escape (which calls std::terminate -> SIGABRT) nor swallow the in-flight
# exception.
_UNWIND_REPRO = """
import sys
import pikepdf

path = sys.argv[1]
access_mode = getattr(pikepdf.AccessMode, sys.argv[2])

def boom():
    raise ValueError("oops")

# The freshly-opened Pdf is a transient list element; boom() raises while the
# Pdf is still only referenced by the half-built list, so it is freed mid-unwind
# with the Python error indicator set.
[pikepdf.open(path, access_mode=access_mode), boom()]
"""


@pytest.mark.parametrize("access_mode", ["stream", "mmap_only"])
def test_close_during_exception_unwind(resources, access_mode):
    result = subprocess.run(
        [sys.executable, "-c", _UNWIND_REPRO, str(resources / 'pal.pdf'), access_mode],
        capture_output=True,
        text=True,
        check=False,
    )
    # Must not abort: SIGABRT shows up as a negative return code (e.g. -6).
    assert result.returncode == 1, (
        f"expected clean ValueError exit, got returncode={result.returncode}\n"
        f"stderr:\n{result.stderr}"
    )
    # The in-flight exception must propagate normally, not be swallowed.
    assert "ValueError: oops" in result.stderr


def test_logging(caplog):
    caplog.set_level(logging.INFO)
    pikepdf._core._test.log_info("test log message")
    assert [("pikepdf._core", logging.INFO)] == [
        (rec[0], rec[1]) for rec in caplog.record_tuples
    ]


def test_atomic_overwrite_new(tmp_path):
    new_file = tmp_path / 'new.pdf'
    assert not new_file.exists()

    with pytest.raises(ValueError, match='oops'), atomic_overwrite(new_file) as f:
        f.write(b'a failed write should not produce an invalid file')
        raise ValueError('oops')
    assert not new_file.exists()

    assert list(tmp_path.glob('*.pikepdf')) == [], "Temporary files were not cleaned up"


def test_atomic_overwrite_existing(tmp_path):
    existing_file = tmp_path / 'existing.pdf'
    existing_file.write_bytes(b'existing')

    with atomic_overwrite(existing_file) as f:
        f.write(b'new')
    assert existing_file.read_bytes() == b'new'

    with pytest.raises(ValueError, match='oops'), atomic_overwrite(existing_file) as f:
        f.write(b'a failed update should not corrupt the file')
        raise ValueError('oops')
    assert existing_file.read_bytes() == b'new'

    assert list(tmp_path.glob('*.pikepdf')) == [], "Temporary files were not cleaned up"


def test_atomic_ovewrite_stat_preservation(tmp_path):
    existing_file = tmp_path / 'existing.pdf'
    existing_file.touch(0o755)
    os.utime(existing_file, ns=(0, 0))

    ctime = existing_file.stat().st_ctime
    with atomic_overwrite(existing_file) as f:
        f.write(b'new')
    stat = existing_file.stat()
    assert stat.st_ctime >= ctime
    assert stat.st_mtime > 0
    if os.name != 'nt':
        # st_mode is not preserved on Windows
        assert stat.st_mode & 0o777 == 0o755


def test_memory_to_path(resources, tmp_path):
    bio = BytesIO((resources / 'sandwich.pdf').read_bytes())
    with Pdf.open(bio) as pdf:
        assert len(pdf.pages) == 1
        pdf.save(str(tmp_path / 'out.pdf'))


def test_newline_handling(resources):
    # The file has no pages, which is the only problem it should have.
    no_pages = ['ERROR: file does not contain any pages']
    with Pdf.open(
        resources / 'newline-buffer-test.pdf',
        access_mode=pikepdf._core.AccessMode.mmap_only,
    ) as pdf:
        assert pdf.check_pdf_syntax() == no_pages
    with Pdf.open(
        resources / 'newline-buffer-test.pdf',
        access_mode=pikepdf._core.AccessMode.stream,
    ) as pdf:
        assert pdf.check_pdf_syntax() == no_pages


def test_save_to_dev_null():
    with Pdf.new() as pdf:
        pdf.save(os.devnull)
    assert not pathlib.Path(os.devnull).is_file()


@pytest.mark.skipif(not hasattr(os, 'mkfifo'), reason="needs FIFOs")
def test_save_to_fifo_writes_into_it(tmp_path):
    fifo = tmp_path / 'out.pdf'
    os.mkfifo(fifo)
    received = []
    reader = threading.Thread(target=lambda: received.append(fifo.read_bytes()))
    reader.start()
    with Pdf.new() as pdf:
        pdf.save(fifo)
    reader.join(timeout=10)
    assert stat.S_ISFIFO(fifo.stat().st_mode)
    assert received and received[0].startswith(b'%PDF')


def _pikepdf_temps(directory):
    return list(pathlib.Path(directory).glob('.pikepdf.*'))


def test_atomic_write_verified_new(tmp_path):
    dest = tmp_path / 'new.pdf'
    seen = {}

    def verify(tmp):
        seen['path'] = tmp
        seen['exists'] = tmp.exists()
        seen['content'] = tmp.read_bytes()
        seen['dest_exists'] = dest.exists()

    with atomic_write_verified(dest, verify) as f:
        assert f.seekable()
        f.write(b'hello')

    assert dest.read_bytes() == b'hello'
    assert seen['path'].parent == tmp_path
    assert seen['path'].name.startswith('.pikepdf.new.pdf.')
    assert seen['exists']
    assert seen['content'] == b'hello'
    assert not seen['dest_exists']
    assert _pikepdf_temps(tmp_path) == []


def test_atomic_write_verified_existing(tmp_path):
    dest = tmp_path / 'existing.pdf'
    dest.write_bytes(b'old')
    if os.name != 'nt':
        dest.chmod(0o640)
    os.utime(dest, (1_000_000, 1_000_000))

    with atomic_write_verified(dest, lambda tmp: None) as f:
        f.write(b'new')

    assert dest.read_bytes() == b'new'
    st = dest.stat()
    assert st.st_mtime > 1_000_000
    if os.name != 'nt':
        assert st.st_mode & 0o777 == 0o640
    assert _pikepdf_temps(tmp_path) == []


class VerifyRejected(Exception):
    pass


def _reject(tmp):
    raise VerifyRejected('bad bytes')


def test_atomic_write_verified_reject_new(tmp_path):
    dest = tmp_path / 'new.pdf'
    with pytest.raises(VerifyRejected), atomic_write_verified(dest, _reject) as f:
        f.write(b'unverified')
    assert not dest.exists()
    assert _pikepdf_temps(tmp_path) == []


def test_atomic_write_verified_reject_existing(tmp_path):
    dest = tmp_path / 'existing.pdf'
    dest.write_bytes(b'original')
    os.utime(dest, (1_000_000, 1_000_000))
    with pytest.raises(VerifyRejected), atomic_write_verified(dest, _reject) as f:
        f.write(b'unverified')
    assert dest.read_bytes() == b'original'
    assert dest.stat().st_mtime == 1_000_000
    assert _pikepdf_temps(tmp_path) == []


@pytest.mark.parametrize('exists', [False, True])
def test_atomic_write_verified_body_raises(tmp_path, exists):
    dest = tmp_path / 'dest.pdf'
    if exists:
        dest.write_bytes(b'original')
        os.utime(dest, (1_000_000, 1_000_000))
    called = []
    with (
        pytest.raises(ValueError, match='oops'),
        atomic_write_verified(dest, called.append) as f,
    ):
        f.write(b'partial')
        raise ValueError('oops')
    assert called == []
    if exists:
        assert dest.read_bytes() == b'original'
        assert dest.stat().st_mtime == 1_000_000
    else:
        assert not dest.exists()
    assert _pikepdf_temps(tmp_path) == []


def test_atomic_write_verified_keyboard_interrupt(tmp_path):
    dest = tmp_path / 'dest.pdf'
    with pytest.raises(KeyboardInterrupt), atomic_write_verified(dest, _reject) as f:
        f.write(b'partial')
        raise KeyboardInterrupt
    assert not dest.exists()
    assert _pikepdf_temps(tmp_path) == []


_UMASK_REPRO = """
import os, sys
from pathlib import Path
from pikepdf._io import atomic_write_verified

os.umask(0o027)
dest = Path(sys.argv[1])
with atomic_write_verified(dest, lambda tmp: None) as f:
    f.write(b'x')
print(oct(dest.stat().st_mode & 0o777))
"""


@pytest.mark.skipif(os.name == 'nt', reason="POSIX permissions")
def test_atomic_write_verified_umask(tmp_path):
    dest = tmp_path / 'umask.pdf'
    result = subprocess.run(
        [sys.executable, '-c', _UMASK_REPRO, str(dest)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == '0o640'
    assert dest.stat().st_mode & 0o777 == 0o640


@pytest.mark.skipif(os.name == 'nt', reason="no /dev/null semantics on Windows")
def test_atomic_write_verified_devnull():
    verified = []
    with atomic_write_verified(pathlib.Path(os.devnull), verified.append) as f:
        f.write(b'discard me')
    assert len(verified) == 1
    assert pathlib.Path(os.devnull).exists()
    assert not pathlib.Path(os.devnull).is_file()


def test_atomic_write_verified_exdev(tmp_path, monkeypatch):
    dest = tmp_path / 'dest.pdf'
    dest.write_bytes(b'original')
    real_replace = os.replace
    calls = []

    def fake_replace(src, dst, *args, **kwargs):
        if not calls:
            calls.append((src, dst))
            raise OSError(errno.EXDEV, 'Invalid cross-device link')
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, 'replace', fake_replace)
    with atomic_write_verified(dest, lambda tmp: None) as f:
        f.write(b'verified bytes')
    assert calls
    assert dest.read_bytes() == b'verified bytes'
    assert _pikepdf_temps(tmp_path) == []


def test_atomic_write_verified_permission_fallback(tmp_path, monkeypatch):
    dest = tmp_path / 'dest.pdf'
    real_open = os.open
    opened = []

    def fake_open(path, flags, *args, **kwargs):
        p = pathlib.Path(path)
        if p.parent == tmp_path and p.name.startswith('.pikepdf.'):
            raise PermissionError(errno.EACCES, 'denied', str(path))
        opened.append(p)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, 'open', fake_open)
    seen = []
    with atomic_write_verified(dest, seen.append) as f:
        f.write(b'via tempdir')
    assert dest.read_bytes() == b'via tempdir'
    assert seen[0].parent == pathlib.Path(tempfile.gettempdir())
    assert seen[0].name.startswith('.pikepdf.dest.pdf.')
    assert not seen[0].exists()
    assert _pikepdf_temps(tmp_path) == []


@pytest.mark.skipif(os.name == 'nt', reason="symlinks need privileges on Windows")
def test_atomic_write_verified_symlink(tmp_path):
    target = tmp_path / 'target.pdf'
    target.write_bytes(b'target')
    link = tmp_path / 'link.pdf'
    link.symlink_to(target)
    with atomic_write_verified(link, lambda tmp: None) as f:
        f.write(b'new')
    assert not link.is_symlink()
    assert link.is_file()
    assert link.read_bytes() == b'new'
    assert target.read_bytes() == b'target'
    assert _pikepdf_temps(tmp_path) == []


class _SubclassedWriter(io.BufferedWriter):
    pass


@pytest.mark.parametrize(
    'opener',
    [
        lambda p: open(p, 'wb'),
        lambda p: open(p, 'w+b'),
        lambda p: open(p, 'ab'),
        lambda p: open(p, 'wb', buffering=0),
    ],
    ids=['wb', 'w+b', 'ab', 'unbuffered'],
)
def test_output_fd_plain_files(tmp_path, opener):
    with opener(tmp_path / 'out.pdf') as f:
        assert output_fd(f) == f.fileno()


def test_output_fd_rejects(tmp_path):
    path = tmp_path / 'out.pdf'
    path.write_bytes(b'')
    assert output_fd(BytesIO()) is None
    with open(path, 'w') as f:
        assert output_fd(f) is None  # text stream
    with open(path, 'rb') as f:
        assert output_fd(f) is None  # BufferedReader
    with FileIO(path, 'rb') as f:
        assert output_fd(f) is None  # not writable
    with _SubclassedWriter(FileIO(path, 'wb')) as f:
        assert output_fd(f) is None  # write() may be overridden
    closed = open(path, 'wb')
    closed.close()
    assert output_fd(closed) is None


@pytest.mark.skipif(not hasattr(os, 'pipe'), reason="needs pipes")
def test_output_fd_rejects_pipe():
    r, w = os.pipe()
    with open(r, 'rb'), open(w, 'wb') as writer:
        assert output_fd(writer) is None


def test_atomic_overwrite_existing_yields_plain_file(tmp_path):
    existing = tmp_path / 'existing.pdf'
    existing.write_bytes(b'existing')
    with atomic_overwrite(existing) as f:
        assert output_fd(f) is not None


def _reference_bytes(pdf):
    bio = BytesIO()
    pdf.save(bio, static_id=True)
    return bio.getvalue()


@pytest.mark.parametrize('mode', ['wb', 'w+b', 'ab'])
@pytest.mark.parametrize('buffering', [-1, 0])
def test_save_to_file_object_uses_fd(sandwich, tmp_path, monkeypatch, mode, buffering):
    import pikepdf._io

    calls = []
    real_output_fd = pikepdf._io.output_fd

    def spy(stream):
        fd = real_output_fd(stream)
        calls.append(fd)
        return fd

    monkeypatch.setattr(pikepdf._io, 'output_fd', spy)
    expected = _reference_bytes(sandwich)
    path = tmp_path / 'out.pdf'
    if mode == 'ab':
        path.write_bytes(b'existing')
    with open(path, mode, buffering=buffering) as f:
        f.write(b'prefix')  # left in the Python buffer, unflushed
        sandwich.save(f, static_id=True)
        assert calls and calls[-1] == f.fileno()
        start = len(b'existing') if mode == 'ab' else 0
        assert f.tell() == start + len(b'prefix') + len(expected)
        f.write(b'suffix')
    head = b'existing' if mode == 'ab' else b''
    assert path.read_bytes() == head + b'prefix' + expected + b'suffix'


def test_save_to_file_object_mid_file(sandwich, tmp_path):
    expected = _reference_bytes(sandwich)
    path = tmp_path / 'out.pdf'
    path.write_bytes(b'x' * 100)
    with open(path, 'r+b') as f:
        f.read(10)  # BufferedRandom has read ahead past the logical position
        sandwich.save(f, static_id=True)
        assert f.tell() == 10 + len(expected)
    data = path.read_bytes()
    assert data[:10] == b'x' * 10
    assert data[10 : 10 + len(expected)] == expected


@pytest.mark.skipif(sys.platform != 'linux', reason="needs RLIMIT_FSIZE semantics")
@pytest.mark.parametrize('deterministic_id', [False, True])
@pytest.mark.parametrize('target', ['file_object', 'path'])
def test_save_write_error(resources, tmp_path, target, deterministic_id):
    # With a deterministic ID, qpdf finishes its output pipeline while the
    # write error unwinds, so flushing the output fails a second time; that
    # must not abort the process.
    out = str(tmp_path / 'out.pdf')
    if target == 'file_object':
        save = f"pdf.save(open({out!r}, 'wb'), deterministic_id={deterministic_id})"
    else:
        save = f"pdf.save({out!r}, deterministic_id={deterministic_id})"
    script = f"""
import errno, resource, signal
import pikepdf
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (1000, 1000))
with pikepdf.open({str(resources / 'sandwich.pdf')!r}) as pdf:
    try:
        {save}
    except OSError as e:
        assert e.errno == errno.EFBIG, e
        print('OK')
"""
    result = subprocess.run(
        [sys.executable, '-c', script], capture_output=True, text=True, check=False
    )
    assert result.stdout.strip() == 'OK', result.stderr
