#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Pin the SHA-256 of the qpdf archives that pyproject.toml tells CI to download.

Run without arguments after changing QPDF_VERSION or QPDF_MIN_VERSION. This
rewrites build-scripts/qpdf.sha256 from the checksum files published with those
qpdf releases, after verifying their signature. Needs gpg.

With --check, only confirm that the file covers exactly the pinned versions.
That needs neither gpg nor network access, so it runs as a commit hook.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RELEASE_URL = 'https://github.com/qpdf/qpdf/releases/download/v{0}/qpdf-{0}.sha256'

# Jay Berkenbilt's key, as given in qpdf's README.md. The key is downloaded, but
# only a signature by this fingerprint is accepted.
SIGNING_KEY = 'C2C96B10011FE009E6D1DF828A75D10998012C7E'
SIGNING_KEY_URL = 'https://q.ql.org/pubkey.asc'


class ChecksumError(Exception):
    """The checksums are inconsistent or cannot be trusted."""


def required_archives(root: Path) -> dict[str, str]:
    """Map each archive that CI downloads to its qpdf version."""
    with open(root / 'pyproject.toml', 'rb') as f:
        env = tomllib.load(f)['tool']['cibuildwheel']['environment']
    minimum, version = env['QPDF_MIN_VERSION'], env['QPDF_VERSION']
    return {
        f'qpdf-{minimum}.tar.gz': minimum,
        f'qpdf-{version}.tar.gz': version,
        f'qpdf-{version}-msvc64.zip': version,
        f'qpdf-{version}-msvc-arm64.zip': version,
    }


def parse_checksums(text: str) -> dict[str, str]:
    """Parse the output format of sha256sum into a map of file name to hash."""
    checksums: dict[str, str] = {}
    for line in text.splitlines():
        match = re.fullmatch(r'([0-9a-f]{64})  (\S+)', line)
        if not match:
            raise ChecksumError(f'not a SHA-256 line: {line!r}')
        digest, name = match.groups()
        if name in checksums:
            raise ChecksumError(f'{name} is listed more than once')
        checksums[name] = digest
    return checksums


def read_pinned(root: Path) -> dict[str, str]:
    """Read build-scripts/qpdf.sha256; a file that doesn't exist is empty."""
    path = root / 'build-scripts' / 'qpdf.sha256'
    return parse_checksums(path.read_text(encoding='utf8')) if path.exists() else {}


def is_signed_by_qpdf(gpg_status: str) -> bool:
    """Return True if gpg reported a valid signature by qpdf's primary key."""
    for line in gpg_status.splitlines():
        fields = line.split()
        if fields[:2] == ['[GNUPG:]', 'VALIDSIG'] and fields[-1] == SIGNING_KEY:
            return True
    return False


def _download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=30) as response:
        content: bytes = response.read()
        return content


def signed_checksums(version: str) -> str:
    """Download the checksum file of a qpdf release and verify its signature."""
    signed = _download(RELEASE_URL.format(version))
    key = _download(SIGNING_KEY_URL)
    # A temporary keyring leaves the user's own alone
    with tempfile.TemporaryDirectory() as home:
        gpg = ['gpg', '--batch', '--no-autostart', '--homedir', home]
        subprocess.run([*gpg, '--import'], input=key, check=True, capture_output=True)
        status_file, content_file = Path(home, 'status'), Path(home, 'content')
        result = subprocess.run(
            [
                *gpg,
                '--status-file',
                str(status_file),
                '--output',
                str(content_file),
                '--decrypt',
            ],
            input=signed,
            capture_output=True,
        )
        if result.returncode != 0 or not is_signed_by_qpdf(status_file.read_text()):
            raise ChecksumError(
                f'qpdf-{version}.sha256 has no valid signature by {SIGNING_KEY}:\n'
                + result.stderr.decode(errors='replace')
            )
        # Use what gpg verified: text outside the signed block is not covered
        return content_file.read_text(encoding='utf8')


def check(root: Path) -> None:
    """Raise ChecksumError unless exactly the pinned archives have a hash."""
    required, pinned = required_archives(root), read_pinned(root)
    problems = [f'{name} is missing' for name in required if name not in pinned]
    problems += [f'{name} is not pinned' for name in pinned if name not in required]
    if problems:
        raise ChecksumError('\n'.join(problems))


def update(root: Path) -> None:
    """Rewrite build-scripts/qpdf.sha256 for the versions in pyproject.toml."""
    required, pinned = required_archives(root), read_pinned(root)
    published: dict[str, str] = {}
    for version in dict.fromkeys(required.values()):
        published |= parse_checksums(signed_checksums(version))

    for name in required:
        if name not in published:
            raise ChecksumError(f'the qpdf release has no checksum for {name}')
        if pinned.get(name, published[name]) != published[name]:
            raise ChecksumError(
                f'the published hash of {name} has changed since it was pinned. '
                'Find out why before removing its line to accept the new one.'
            )
    path = root / 'build-scripts' / 'qpdf.sha256'
    path.write_text(
        ''.join(f'{published[name]}  {name}\n' for name in required),
        encoding='utf8',
        newline='\n',
    )


def main() -> int:
    """Run the command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='only check the file')
    parser.add_argument('--root', type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.check:
            check(args.root)
        else:
            update(args.root)
    except ChecksumError as e:
        print(f'build-scripts/qpdf.sha256: {e}', file=sys.stderr)
        if args.check:
            print('To fix: uv run bin/update_qpdf_sha256.py', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
