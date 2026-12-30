# SPDX-FileCopyrightText: 2024 ennamarie19
# SPDX-License-Identifier: MIT

import io
import sys
from contextlib import contextmanager

import atheris
from fuzz_helpers import EnhancedFuzzedDataProvider

with atheris.instrument_imports(exclude=['pikepdf.settings']):
    import pikepdf
    from pikepdf import PikepdfError, settings  # type: ignore

# qpdf does not limit the memory used to decode a stream unless asked to, so a
# tiny file can request gigabytes and exceed the fuzzer's own memory limit.
# Decoding that much data also takes a long time without reaching new code.
MAX_DECODE_MEMORY = 512 * 1024 * 1024

# qpdf checks its run length limit between writes to the decoder, not during one.
# In a chain of run length filters, each passes all of its output to the next in
# one write, which can expand it 64 times, so allow for that expansion.
MAX_RUN_LENGTH_INPUT = MAX_DECODE_MEMORY // 64


@contextmanager
def silence():
    so = sys.stdout
    se = sys.stderr
    sys.stdout = io.StringIO()
    sys.stderr = io.StringIO()
    yield
    sys.stdout = so
    sys.stderr = se


def TestOneInput(data):
    fdp = EnhancedFuzzedDataProvider(data)
    try:
        with fdp.ConsumeMemoryFile(all_data=True) as pdf_f, io.BytesIO() as out_f:
            with pikepdf.Pdf.open(pdf_f) as my_pdf:
                for page in my_pdf.pages:
                    page.rotate(180, relative=True)
                my_pdf.save(out_f)
    except PikepdfError:
        # The base of every error that pikepdf raises deliberately
        return -1
    except SystemError:
        return -1


def main():
    settings.set_qpdf_limits(
        dct_max_memory=MAX_DECODE_MEMORY,
        flate_max_memory=MAX_DECODE_MEMORY,
        png_max_memory=MAX_DECODE_MEMORY,
        run_length_max_memory=MAX_RUN_LENGTH_INPUT,
        tiff_max_memory=MAX_DECODE_MEMORY,
    )
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
