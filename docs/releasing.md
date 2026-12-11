# Releasing

Releases are published by `.github/workflows/release.yml` with PyPI
[Trusted Publishing](https://docs.pypi.org/trusted-publishers/) (OpenID Connect). No PyPI token is created
or stored. Each upload carries PEP 740 attestations, which `pypa/gh-action-pypi-publish` produces by
default.

## Before the first release (one-time)

1. **Confirm the decisions** that publication makes durable:
   - the distribution name `anyshipping`, still provisional; it was free on PyPI and TestPyPI on
     2026-12-11;
   - the licence: MIT.
2. **PyPI**: on <https://pypi.org/manage/account/publishing/>, add a *pending publisher*:
   - project `anyshipping`, owner `deronnax`, repository `django-anyshipping`;
   - workflow `release.yml`, environment `pypi`.
3. **TestPyPI**: same on <https://test.pypi.org/manage/account/publishing/>, with environment `testpypi`.
4. **GitHub**: the environments `testpypi` and `pypi` must exist, each with a required reviewer and a
   deployment rule limited to `v*` tags.

## Each release

1. Make sure CI is green on `main`.
2. Set `version` in `pyproject.toml` to a public PEP 440 version, for example `0.1.0a1`. Run `uv lock`, then
   move the `Unreleased` section of `CHANGELOG.md` under that version with the date.
3. Commit, then tag and push:
   ```bash
   git tag -a v0.1.0a1 -m "anyshipping 0.1.0a1"
   git push origin main v0.1.0a1
   ```
4. The `Release` workflow:
   - refuses a tag that differs from the project version, or a `.devN` version;
   - runs the full offline test suite;
   - builds the sdist and a wheel from it, then checks them with `twine check --strict`;
   - smoke-tests the wheel in clean environments and prints SHA-256 checksums.
5. Approve the `testpypi` deployment. Check the page and install from TestPyPI:
   ```bash
   uv venv /tmp/anyshipping-check && uv pip install --python /tmp/anyshipping-check/bin/python \
     --index-url https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple/ \
     "anyshipping==0.1.0a1"
   ```
6. Approve the `pypi` deployment.
7. Set the version back to the next `.dev0`, for example `0.1.0a2.dev0`.

A version uploaded to PyPI can never be uploaded again, even after deletion. Fix forward with a new version,
and yank a broken one rather than deleting it.
