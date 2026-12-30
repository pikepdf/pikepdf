# SPDX-FileCopyrightText: 2026 qooxzuub
# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: CC0-1.0

import subprocess
import sys

import pytest


@pytest.mark.abi3_smoke
def test_pikepdf_import_does_not_eagerly_load_heavy_deps():
    """
    Guard against regressions that eagerly import lxml or Pillow at
    pikepdf import time.

    This test runs in a subprocess for accuracy and safety.
    """
    code = r"""
import sys
import pikepdf

assert 'pikepdf' in sys.modules
assert 'pikepdf._core' in sys.modules

for mod in sys.modules:
    if mod.startswith(("lxml", "PIL")):
        raise SystemExit(f"eager import detected: {mod}")
print("OK")
"""

    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr or result.stdout


def test_lang_alts_works():
    from pikepdf.models.metadata import LANG_ALTS  # noqa: F401

    with pytest.raises(ImportError):
        from pikepdf.models.metadata import THIS_DOES_NOT_EXIST  # noqa: F401


def test_lazy_xml_works():
    from pikepdf._xml import _Element, _ElementTree  # noqa: F401

    with pytest.raises(ImportError):
        from pikepdf._xml import THIS_DOES_NOT_EXIST  # noqa: F401
