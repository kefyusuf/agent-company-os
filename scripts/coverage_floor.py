"""Per-module branch-coverage floor check (#52).

Usage: coverage json -o .local/cov.json && python scripts/coverage_floor.py

Floors sit a few points below the measured baseline when branch coverage
was enabled; raising a floor is monotonic, lowering needs explicit review
with the same discipline as scripts/verify.py's test floor.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

FLOORS = {
    "company_os/__init__.py": 100.0,
    "company_os/fixtures.py": 100.0,
    "company_os/gateway.py": 85.0,
    "company_os/operations.py": 78.0,
    "company_os/policy.py": 90.0,
    "company_os/policy_store.py": 80.0,
    "company_os/store.py": 85.0,
    "company_os/transport.py": 82.0,
    "company_os/workflow.py": 78.0,
}


def main() -> int:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".local/cov.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    files = {k.replace("\\", "/"): v for k, v in data["files"].items()}
    failed = False
    for module, floor in sorted(FLOORS.items()):
        entry = files.get(module)
        if entry is None:
            print(f"{module}: MISSING from coverage report")
            failed = True
            continue
        covered = entry["summary"]["percent_covered"]
        status = "PASS" if covered >= floor else "FAIL"
        if covered < floor:
            failed = True
        print(f"{module}: {covered:.1f}% (floor {floor:.1f}%) {status}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
