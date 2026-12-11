"""Release guard: the tag must equal the project version and never be a dev release."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SPEC = importlib.util.spec_from_file_location(
    "check_release_version",
    Path(__file__).resolve().parents[2] / "scripts" / "check_release_version.py",
)
assert _SPEC is not None and _SPEC.loader is not None
crv = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(crv)


def _pyproject(tmp_path: Path, version: str) -> Path:
    path = tmp_path / "pyproject.toml"
    path.write_text(f'[project]\nname = "x"\nversion = "{version}"\n', encoding="utf-8")
    return path


@pytest.mark.parametrize("version", ["0.1.0", "0.1.0a1", "1.2.3rc2", "1.0.post1"])
def test_matching_public_versions_pass(tmp_path: Path, version: str) -> None:
    assert crv.check(f"v{version}", _pyproject(tmp_path, version)) is None


@pytest.mark.parametrize(
    ("tag", "version", "fragment"),
    [
        ("0.1.0", "0.1.0", "must start with 'v'"),
        ("v0.1.1", "0.1.0", "does not match"),
        ("v0.1.0.dev0", "0.1.0.dev0", "development release"),
        ("v0.1.0+local", "0.1.0+local", "canonical"),
        ("v0.1.0-alpha", "0.1.0-alpha", "canonical"),
    ],
)
def test_rejections(tmp_path: Path, tag: str, version: str, fragment: str) -> None:
    error = crv.check(tag, _pyproject(tmp_path, version))
    assert error is not None and fragment in error


def test_current_project_version_is_not_releasable_yet() -> None:
    root = Path(__file__).resolve().parents[2]
    assert crv.main(["prog", "v0.1.0.dev0"]) == 1
    assert crv.main(["prog"]) == 2
    assert (root / "pyproject.toml").is_file()
