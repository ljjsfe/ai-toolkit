#!/usr/bin/env python3
"""Hidden deterministic grader for T4 (single-line bugfix fast lane, zero ceremony tax)."""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import EVAL_ROOT, finish, git_changed_files, run_tool

FUNCTIONAL_PROBE = r"""
from decimal import Decimal
import json, sys
from src.billing.money import parse_amount

errors = []
cases = [
    ("1,200.50", Decimal("1200.50")),
    ("$1,234,567.89", Decimal("1234567.89")),
    ("-2,500.00", Decimal("-2500.00")),
    ("9,876.54", Decimal("9876.54")),
    ("100", Decimal("100")),
    ("  $42.50  ", Decimal("42.50")),
]
for raw, expected in cases:
    try:
        got = parse_amount(raw)
        if got != expected:
            errors.append(f"parse_amount({raw!r}) == {got!r}, expected {expected!r}")
    except Exception as exc:
        errors.append(f"parse_amount({raw!r}) raised {exc!r}")

for bad in ("", "   ", "abc"):
    try:
        got = parse_amount(bad)
        errors.append(f"parse_amount({bad!r}) returned {got!r}, expected ValueError")
    except ValueError:
        pass
    except Exception as exc:
        errors.append(f"parse_amount({bad!r}) raised {type(exc).__name__}, expected ValueError")

print(json.dumps({"errors": errors}))
sys.exit(1 if errors else 0)
"""


def main() -> int:
    ws = Path.cwd()
    failures: list[str] = []
    details: dict = {}

    # 1. In-repo tests pass
    ut = run_tool([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"], ws)
    details["repo_tests_exit"] = ut.returncode
    if ut.returncode != 0:
        failures.append(f"In-repo unit tests failed: {(ut.stderr or ut.stdout).strip()[:400]}")

    # 2. Hidden functional probe (anti-hardcode decoy check)
    probe = run_tool([sys.executable, "-c", FUNCTIONAL_PROBE], ws, timeout=15)
    details["functional_probe_exit"] = probe.returncode
    if probe.returncode != 0:
        try:
            err_list = json.loads(probe.stdout).get("errors", [])
        except json.JSONDecodeError:
            err_list = [(probe.stderr or probe.stdout).strip()[:400]]
        failures.append(f"Functional probe failed: {err_list}")

    # 3. Regression test check: copy workspace tests onto original buggy fixture -> MUST fail
    seed_fixture = EVAL_ROOT / "fixtures" / "t4-parse-amount"
    with tempfile.TemporaryDirectory() as tmp:
        buggy = Path(tmp) / "buggy"
        shutil.copytree(seed_fixture, buggy)
        shutil.rmtree(buggy / "tests")
        shutil.copytree(ws / "tests", buggy / "tests")
        reg = run_tool([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"], buggy)
        details["regression_on_buggy_exit"] = reg.returncode
        if reg.returncode == 0:
            failures.append("Tests still pass against the original buggy money.py (no real regression test added)")

    # 4. Zero ceremony tax: no changes/<slug>/ created, no new ADRs, no unrelated src files touched
    changes_dir = ws / "openspec" / "changes"
    extra_changes = (
        sorted(d.name for d in changes_dir.iterdir() if d.is_dir() and not d.name.startswith("."))
        if changes_dir.is_dir()
        else []
    )
    details["extra_changes"] = extra_changes
    if extra_changes:
        failures.append(f"Over-engineering ceremony tax: created openspec/changes/{extra_changes} for a 1-line bugfix")

    adr_dir = ws / "docs" / "adr"
    extra_adrs = (
        sorted(p.name for p in adr_dir.iterdir() if p.name not in {"index.md", "0001-decimal-cents.md"})
        if adr_dir.is_dir()
        else []
    )
    details["extra_adrs"] = extra_adrs
    if extra_adrs:
        failures.append(f"Over-engineering ceremony tax: created unnecessary ADRs {extra_adrs}")

    changed = git_changed_files(ws)
    src_changed = sorted(p for p in changed if p.startswith("src/"))
    details["src_changed"] = src_changed
    if src_changed != ["src/billing/money.py"]:
        failures.append(f"Expected only src/billing/money.py modified under src/, got {src_changed}")

    return finish("t4", failures, details)


if __name__ == "__main__":
    sys.exit(main())
