"""The README quickstart must keep working (it is executed verbatim)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

README = Path(__file__).resolve().parents[2] / "README.md"


def test_readme_quickstart_runs(capsys: pytest.CaptureFixture[str]) -> None:
    text = README.read_text(encoding="utf-8")
    block = re.search(
        r"<!-- quickstart:start -->\s*```python\n(.*?)```\s*<!-- quickstart:end -->", text, re.S
    )
    assert block is not None
    exec(compile(block.group(1), "README.md", "exec"), {"__name__": "readme"})  # noqa: S102
    out = capsys.readouterr().out
    assert "FAKE-ECONOMY" in out
    assert "purchased application/vnd.anyshipping.fake-label+text" in out
    assert "quoted 2" in out
