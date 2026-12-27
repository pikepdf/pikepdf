---
paths:
  - "pyproject.toml"
  - "build-scripts/qpdf.sha256"
---

# pyproject.toml

## Moving the qpdf version pins

`QPDF_VERSION` is the qpdf bundled in wheels. `QPDF_MIN_VERSION` is the oldest
qpdf we support; the `sdist` and `docs` CI jobs build against it. Raise it only
when pikepdf needs something from a newer qpdf.

After changing either one:

1. Run `uv run bin/update_qpdf_sha256.py`. It verifies the signature of qpdf's
   published checksums and rewrites `build-scripts/qpdf.sha256`. Commit that
   file together with `pyproject.toml`.
2. If `QPDF_VERSION` changed, update the qpdf version in
   `third-party-licenses/README.md`.
3. Add a release note.

Never edit `build-scripts/qpdf.sha256` by hand, and never copy a hash from a
failed build or compute it from a downloaded archive: that pins whatever was
served. If the script reports a bad signature, or that the hash of a pinned
archive has changed, stop and tell the maintainer.

## New dependencies

See also `docs/references/contributing.md`. Ask before adding a dependency.
What it must satisfy depends on where it is used:

- **Runtime and build** (`[project] dependencies`,
  `[project.optional-dependencies]`, `[build-system] requires`): prefer one
  already packaged by Debian or Red Hat, because downstream packagers must ship
  it. Its license must be compatible with pikepdf's (MPL-2.0). First consider
  the standard library, qpdf, and what we already depend on. Set a lower bound
  where we need one; don't pin an exact version.
- **Tests and development scripts** (`[dependency-groups]`): more relaxed. A
  maintained package from PyPI is fine, whether or not a distribution has it.
  The `test` group is installed for every wheel we build, so a package without
  wheels for some platform or Python version needs an environment marker.

Code in `src/pikepdf/` must not import a package that is only in a dependency
group.

`[build-system] requires` is repeated in the `build` group and in the `sdist`
job of `build.yml`; change them together. After changing any dependency, run
`uv lock` and commit `uv.lock`.
