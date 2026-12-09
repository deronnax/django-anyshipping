"""Enforce branch-coverage gates from an existing ``.coverage`` data file.

* core (everything except provider adapters): >= 90 %
* each implemented provider adapter, measured separately: >= 90 %

Usage: python scripts/coverage_gates.py [--threshold 90]
"""

from __future__ import annotations

import argparse
import io
import sys

from coverage import Coverage

ADAPTERS = {
    "easypost": "*/anyshipping/backends/easypost.py",
    "shippo": "*/anyshipping/backends/shippo.py",
    "ship24": "*/anyshipping/tracking/ship24.py",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--threshold", type=float, default=90.0)
    args = parser.parse_args(argv)
    cov = Coverage()
    cov.load()
    failures = []
    core = cov.report(omit=list(ADAPTERS.values()), file=io.StringIO())
    print(f"core: {core:.1f}%")
    if core < args.threshold:
        failures.append("core")
    for name, pattern in ADAPTERS.items():
        pct = cov.report(include=[pattern], file=io.StringIO())
        print(f"adapter {name}: {pct:.1f}%")
        if pct < args.threshold:
            failures.append(name)
    if failures:
        print(f"coverage below {args.threshold}% for: {', '.join(failures)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
