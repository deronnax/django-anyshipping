"""Shared test configuration.

* Hypothesis profiles: ``ci`` (derandomized, bounded) is used when ``CI`` is set.
* ``require_optional(name)``: skip when an optional dependency is missing, unless the environment
  variable ``ANYSHIPPING_REQUIRE`` lists it (CI extras jobs), in which case the test fails.
* Conformance evidence: tests annotate themselves with ``record_property("backend"| "operation"|
  "mode"|"evidence", ...)``; ``--conformance-raw=PATH`` dumps actual outcomes as JSON for
  ``scripts/conformance_report.py``.
"""

from __future__ import annotations

import importlib.util
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, settings

settings.register_profile(
    "ci",
    max_examples=200,
    derandomize=True,
    deadline=None,
    print_blob=True,
    suppress_health_check=[HealthCheck.too_slow],
)
# Timing health checks fail spuriously on cold starts (fresh venv, bytecode compilation).
settings.register_profile(
    "dev",
    max_examples=100,
    deadline=None,
    print_blob=True,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.load_profile("ci" if os.environ.get("CI") else "dev")

_REQUIRED = {
    name.strip() for name in os.environ.get("ANYSHIPPING_REQUIRE", "").split(",") if name.strip()
}


def require_optional(module: str) -> None:
    """Skip if ``module`` is missing, or fail if CI declared it as required."""
    if importlib.util.find_spec(module) is not None:
        return
    if module in _REQUIRED:
        pytest.fail(f"required optional dependency '{module}' is not installed", pytrace=False)
    pytest.skip(f"optional dependency '{module}' is not installed", allow_module_level=True)


FIXED_NOW = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)


class FrozenClock:
    """Injectable clock for deterministic tests (no real time, no sleeps)."""

    def __init__(self, now: datetime = FIXED_NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock()


# ------------------------------------------------------------------------------------------------
# Conformance evidence collection
# ------------------------------------------------------------------------------------------------


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--conformance-raw",
        default=None,
        help="Write raw per-test outcomes and conformance properties to this JSON file.",
    )


_RESULTS: list[dict[str, Any]] = []


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if report.when == "call" or (report.when == "setup" and report.outcome != "passed"):
        entry: dict[str, Any] = {
            "nodeid": report.nodeid,
            "outcome": report.outcome,
            "when": report.when,
            "properties": {k: str(v) for k, v in report.user_properties},
        }
        if report.outcome == "skipped" and isinstance(report.longrepr, tuple):
            entry["skip_reason"] = str(report.longrepr[2])
        _RESULTS.append(entry)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    path = session.config.getoption("--conformance-raw")
    if path:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(
            json.dumps({"exitstatus": int(exitstatus), "results": _RESULTS}, indent=2)
        )
