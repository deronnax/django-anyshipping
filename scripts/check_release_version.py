"""Check that a release tag matches the project version and is publishable.

Usage: ``python3 scripts/check_release_version.py v0.1.0a1`` (stdlib only, Python 3.11+).
Exit status 1 with a message when the tag and ``pyproject.toml`` disagree, or for a dev release.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

# PEP 440 public versions without local segments; ".devN" releases are refused below.
_VERSION = re.compile(r"^\d+(\.\d+)*((a|b|rc)\d+)?(\.post\d+)?(\.dev\d+)?$")


def check(tag: str, pyproject: Path) -> str | None:
    version = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    if not tag.startswith("v"):
        return f"tag {tag!r} must start with 'v'"
    if tag[1:] != version:
        return f"tag {tag!r} does not match project version {version!r}"
    if not _VERSION.fullmatch(version):
        return f"version {version!r} is not a canonical public PEP 440 version"
    if ".dev" in version:
        return f"refusing to publish development release {version!r}"
    return None


def main(argv: list[str]) -> int:
    if len(argv) != 2:  # program name + tag
        print(__doc__, file=sys.stderr)
        return 2
    error = check(argv[1], Path(__file__).resolve().parent.parent / "pyproject.toml")
    if error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(f"ok: {argv[1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
