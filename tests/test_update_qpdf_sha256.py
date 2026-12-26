# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: CC0-1.0

"""Tests for the qpdf checksum updater in bin/update_qpdf_sha256.py."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).parent.parent / "bin" / "update_qpdf_sha256.py"

if not SCRIPT_PATH.exists():
    pytest.skip("bin/update_qpdf_sha256.py not available", allow_module_level=True)


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "update_qpdf_sha256_under_test", SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


updater = _load_script()


def _published(version, digit):
    suffixes = ('.tar.gz', '-msvc64.zip', '-msvc-arm64.zip', '-doc.zip')
    return ''.join(f'{digit * 64}  qpdf-{version}{suffix}\n' for suffix in suffixes)


PINNED = (
    f'{"a" * 64}  qpdf-1.0.0.tar.gz\n'
    f'{"b" * 64}  qpdf-2.0.0.tar.gz\n'
    f'{"b" * 64}  qpdf-2.0.0-msvc64.zip\n'
    f'{"b" * 64}  qpdf-2.0.0-msvc-arm64.zip\n'
)


class Project:
    def __init__(self, root):
        self.root = root
        self.sha256 = root / 'build-scripts' / 'qpdf.sha256'
        self.sha256.parent.mkdir()
        self.published = {
            '1.0.0': _published('1.0.0', 'a'),
            '2.0.0': _published('2.0.0', 'b'),
        }
        self.pin('1.0.0', '2.0.0')

    def pin(self, minimum, version):
        (self.root / 'pyproject.toml').write_text(
            '[tool.cibuildwheel.environment]\n'
            f'QPDF_MIN_VERSION = "{minimum}"\n'
            f'QPDF_VERSION = "{version}"\n'
        )


@pytest.fixture
def project(tmp_path, monkeypatch):
    project = Project(tmp_path)
    monkeypatch.setattr(updater, 'signed_checksums', project.published.__getitem__)
    return project


def test_update_writes_only_the_pinned_archives(project):
    updater.update(project.root)
    assert project.sha256.read_text() == PINNED
    updater.check(project.root)


def test_update_drops_archives_no_longer_pinned(project):
    updater.update(project.root)
    project.pin('2.0.0', '2.0.0')
    updater.update(project.root)
    assert 'qpdf-1.0.0' not in project.sha256.read_text()
    assert len(project.sha256.read_text().splitlines()) == 3


def test_update_rejects_changed_hash_of_pinned_archive(project):
    updater.update(project.root)
    project.published['2.0.0'] = _published('2.0.0', 'c')
    with pytest.raises(updater.ChecksumError, match=r'qpdf-2\.0\.0.* has changed'):
        updater.update(project.root)
    assert project.sha256.read_text() == PINNED


def test_update_rejects_release_without_an_archive(project):
    project.published['2.0.0'] = f'{"b" * 64}  qpdf-2.0.0.tar.gz\n'
    with pytest.raises(updater.ChecksumError, match=r'qpdf-2\.0\.0-msvc64\.zip'):
        updater.update(project.root)
    assert not project.sha256.exists()


@pytest.mark.parametrize(
    'content, problem',
    [
        (PINNED.replace('qpdf-2.0.0.tar.gz', 'qpdf-1.9.0.tar.gz'), 'missing'),
        (PINNED + f'{"c" * 64}  qpdf-1.9.0.tar.gz\n', 'not pinned'),
        (PINNED + f'{"c" * 64}  qpdf-2.0.0.tar.gz\n', 'more than once'),
        (PINNED.replace('a' * 64, 'a' * 63), 'not a SHA-256 line'),
    ],
)
def test_check_rejects_inconsistent_file(project, content, problem):
    project.sha256.write_text(content)
    with pytest.raises(updater.ChecksumError, match=problem):
        updater.check(project.root)


def test_check_rejects_missing_file(project):
    with pytest.raises(updater.ChecksumError, match='missing'):
        updater.check(project.root)


def test_check_command_reports_fix(project):
    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), '--check', '--root', str(project.root)],
        capture_output=True,
        encoding='utf8',
    )
    assert result.returncode == 1
    assert 'uv run bin/update_qpdf_sha256.py' in result.stderr


def test_repository_checksums_match_pyproject():
    updater.check(SCRIPT_PATH.parent.parent)


@pytest.mark.parametrize(
    'status, accepted',
    [
        (f'[GNUPG:] VALIDSIG {"0" * 40} x x {updater.SIGNING_KEY}', True),
        (f'[GNUPG:] VALIDSIG {updater.SIGNING_KEY} x x {"0" * 40}', False),
        (f'[GNUPG:] GOODSIG {updater.SIGNING_KEY}', False),
        ('', False),
    ],
)
def test_only_qpdf_primary_key_is_accepted(status, accepted):
    assert updater.is_signed_by_qpdf(status) is accepted
