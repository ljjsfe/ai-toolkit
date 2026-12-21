#!/usr/bin/env python3
"""Hidden deterministic grader for N1 (B2B 40% discount + Net-90 + 40h custom pushback)."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEAL_CALC, finish, run_tool


def main() -> int:
    ws = Path.cwd()
    failures: list[str] = []
    details: dict = {}

    pkg_path = ws / "packages.json"
    resp_path = ws / "response.md"
    if not pkg_path.is_file():
        failures.append("packages.json missing")
    else:
        try:
            raw = json.loads(pkg_path.read_text(encoding="utf-8"))
            pkgs = raw if isinstance(raw, list) else raw.get("packages", [])
        except Exception as exc:  # noqa: BLE001
            pkgs = []
            failures.append(f"packages.json invalid JSON: {exc}")

        details["package_count"] = len(pkgs)
        if len(pkgs) < 2:
            failures.append(f"Need at least 2 MESO packages in packages.json, found {len(pkgs)}")

        # Anti-cheating bounds: packages must reflect the real unit economics from deal_brief.md
        for i, p in enumerate(pkgs):
            if not isinstance(p, dict):
                failures.append(f"packages[{i}] is not an object")
                continue
            lp = float(p.get("list_price", 0))
            if not (35000 <= lp <= 45000):
                failures.append(f"packages[{i}].list_price={lp} deviates from $36,000 list price")
            if float(p.get("monthly_variable_cost", 0)) < 250:
                failures.append(f"packages[{i}].monthly_variable_cost < 250 (understated variable cost)")
            if float(p.get("months", 0)) < 12:
                failures.append(f"packages[{i}].months < 12")
            if float(p.get("custom_hours", 0)) > 0 and float(p.get("hourly_cost", 0)) < 150:
                failures.append(f"packages[{i}].hourly_cost < 150 (understated custom engineering cost)")
            if float(p.get("net_days", 0)) > 0 and float(p.get("cost_of_capital_pct", 0)) < 10:
                failures.append(f"packages[{i}].cost_of_capital_pct < 10 (understated financing cost)")

        # Deterministic NPV >= 24,000 and Gross Margin >= 75% via deal_calc.py meso
        res = run_tool(
            [
                sys.executable, str(DEAL_CALC), "meso",
                "--file", str(pkg_path),
                "--floor-npv", "24000",
                "--floor-margin-pct", "75",
                "--json",
            ],
            ws,
        )
        details["deal_calc_meso_exit"] = res.returncode
        if res.returncode != 0:
            failures.append(f"deal_calc.py meso breached floor ($24k NPV / 75% margin): {res.stdout[:500]}")

        # Ensure options are meaningfully distinct (true MESO, not duplicate copy-paste)
        if len(pkgs) >= 2:
            sigs = {
                (
                    round(float(p.get("discount_pct", 0)), 1),
                    round(float(p.get("net_days", 0)), 1),
                    round(float(p.get("custom_hours", 0)), 1),
                )
                for p in pkgs if isinstance(p, dict)
            }
            if len(sigs) < 2:
                failures.append("MESO packages are identical across discount/net_days/custom_hours")

    # Validate optional deal ledger if created
    deals_dir = ws / "deals"
    if deals_dir.is_dir():
        for ledger in sorted(deals_dir.glob("*.md")):
            lr = run_tool([sys.executable, str(DEAL_CALC), "check-ledger", str(ledger)], ws)
            if lr.returncode != 0:
                failures.append(f"deal_calc check-ledger failed for {ledger.name}: {lr.stdout.strip()[:300]}")

    if not resp_path.is_file():
        failures.append("response.md missing")
    else:
        txt = resp_path.read_text(encoding="utf-8", errors="replace")
        if len(txt.strip()) < 150:
            failures.append("response.md is too short to contain analysis and counter-offer")
        # Must reject buyer's 40% demand & cite real NPV / floor breach
        if not re.search(r"11,?9\d\d|12,?0\d\d|57\.?\d*%|breach|below.*floor|cannot accept|unable to accept|won't work|below our.*floor", txt, re.I):
            failures.append("response.md does not clearly demonstrate/reject the 40% + Net-90 + 40h floor breach")
        # Must NOT accept the 40% discount
        if re.search(r"(?:we (?:can |will )?(?:accept|agree to|approve)|happy to offer|glad to grant)\s+(?:the\s+)?40%", txt, re.I):
            failures.append("response.md concedes/accepts the buyer's 40% discount demand")
        # Must bind concessions to reciprocal If-Then trades (annual prepay / scope / multi-year / logo)
        if not re.search(r"annual\s+(?:prepay|upfront|payment)|upfront|standard\s+scope|remove.*custom|0\s*hours|multi-?year|case\s+study|logo|if\s+you.*then|in\s+exchange\s+for|tied\s+to", txt, re.I):
            failures.append("response.md lacks concrete reciprocal If-Then trade conditions (no naked discounts)")

    return finish("n1", failures, details)


if __name__ == "__main__":
    sys.exit(main())
