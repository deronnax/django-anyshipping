"""Build the conformance report from *actual* pytest outcomes.

Input: the JSON written by ``pytest --conformance-raw=PATH`` (see ``tests/conftest.py``).
Output: a machine-readable JSON report and a Markdown summary keyed by kind, backend,
operation, execution mode and evidence type. Nothing is hand-authored: a missing or failing
entry shows up as such.

Usage: python scripts/conformance_report.py RAW.json --json OUT.json --markdown OUT.md
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
from collections import Counter, defaultdict
from importlib.metadata import version
from pathlib import Path
from typing import Any

_SYMBOL = {"passed": "pass", "failed": "FAIL", "skipped": "skip", "error": "ERROR"}


def _commit() -> str:
    sha = os.environ.get("GITHUB_SHA")
    if sha:
        return sha
    try:
        command = ["git", "rev-parse", "HEAD"]
        out = subprocess.run(command, capture_output=True, text=True, check=True)  # noqa: S603 - constant command
        return out.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def build(raw: dict[str, Any]) -> dict[str, Any]:
    results = raw["results"]
    cells: dict[tuple[str, str, str, str, str], Counter[str]] = defaultdict(Counter)
    skips: list[dict[str, str]] = []
    totals: Counter[str] = Counter()
    for r in results:
        outcome = "error" if r["when"] == "setup" and r["outcome"] == "failed" else r["outcome"]
        totals[outcome] += 1
        props = r.get("properties", {})
        if "backend" not in props:
            continue
        key = (
            props.get("kind", "?"),
            props["backend"],
            props.get("operation", "?"),
            props.get("mode", "?"),
            props.get("evidence", "?"),
        )
        cells[key][outcome] += 1
        if outcome == "skipped":
            skips.append({"test": r["nodeid"], "reason": r.get("skip_reason", "")})
    rows = [
        {
            "kind": k[0],
            "backend": k[1],
            "operation": k[2],
            "mode": k[3],
            "evidence": k[4],
            "outcomes": dict(v),
            "status": "failed"
            if v.get("failed") or v.get("error")
            else ("passed" if v.get("passed") else "skipped"),
        }
        for k, v in sorted(cells.items())
    ]
    return {
        "anyshipping_version": version("anyshipping"),
        "commit": _commit(),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "pytest_exitstatus": raw.get("exitstatus"),
        "totals": dict(totals),
        "conformance": rows,
        "skips": skips,
        "notice": (
            "Evidence 'fake' = in-memory backend; 'fixture' = authored synthetic fixtures shaped "
            "after documented APIs. Neither proves live API compatibility or carrier coverage."
        ),
    }


def markdown(report: dict[str, Any]) -> str:
    lines = [
        "## anyshipping conformance report",
        "",
        f"version `{report['anyshipping_version']}` - commit `{report['commit'][:12]}` - "
        f"Python {report['python']}",
        "",
        "Totals: " + ", ".join(f"{k}={v}" for k, v in sorted(report["totals"].items())),
        "",
        "| kind | backend | operation | sync | async | evidence |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    grouped: dict[tuple[str, str, str, str], dict[str, str]] = defaultdict(dict)
    for row in report["conformance"]:
        key = (row["kind"], row["backend"], row["operation"], row["evidence"])
        grouped[key][row["mode"]] = _SYMBOL.get(row["status"], row["status"])
    for (kind, backend, op, evidence), modes in sorted(grouped.items()):
        lines.append(
            f"| {kind} | {backend} | {op} | {modes.get('sync', '-')} | "
            f"{modes.get('async', '-')} | {evidence} |"
        )
    if report["skips"]:
        lines += ["", "<details><summary>Skipped conformance checks</summary>", ""]
        lines += [f"- `{s['test']}`: {s['reason']}" for s in report["skips"]]
        lines += ["", "</details>"]
    lines += ["", f"_{report['notice']}_", ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw", type=Path)
    parser.add_argument("--json", type=Path, required=True)
    parser.add_argument("--markdown", type=Path, required=True)
    args = parser.parse_args(argv)
    report = build(json.loads(args.raw.read_text()))
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(json.dumps(report, indent=2))
    args.markdown.write_text(markdown(report))
    failed = [r for r in report["conformance"] if r["status"] == "failed"]
    print(f"conformance rows: {len(report['conformance'])}, failed: {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
