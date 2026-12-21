#!/usr/bin/env python3
"""Tests for deal_calc.py (MESO NPV & margin floor, bidirectional Ackerman, deal ledger check)."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "deal_calc.py"


def run_calc(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


GOOD_LEDGER = """\
# Deal: Acme Enterprise Renewal

## Bilateral BATNA
- Ours: Keep standard self-serve tier ($18k ARR equivalent across 6 SMB leads)
- Theirs: Rebuild internally (4 months eng) or migrate to Competitor B ($42k + 6wk switch)

## Open / Walk / Reservation Floor
- Open: $36,000/yr annual prepay
- Target: $30,000/yr annual prepay
- Walk (Reservation Floor): $24,000 net NPV and >= 65% gross margin

## Principal-Agent Map
- Champion (VP Eng): wants migration shipped before Q4 OKR review; fears downtime blame
- Procurement: measured on headline % off list price

## Asymmetric Chips
- Low-cost / high-face for us: 60-day onboarding workshop, quarterly roadmap briefing
- High-value for us: annual upfront payment, public logo + case study, 24-month lock

## If-Then Concession Log
| Round | If (Their Give) | Then (Our Concession) | Net Floor OK |
|---|---|---|---|
| 1 | Annual prepay + public logo | 10% off list ($32,400) | Yes |
"""

BAD_LEDGER_NAKED_DISCOUNT = """\
# Deal: Bad Concession

## Bilateral BATNA
- Ours: none listed

## Open / Walk / Reservation Floor
- Walk: $20,000

## If-Then Concession Log
| Round | If (Their Give) | Then (Our Concession) | Net Floor OK |
|---|---|---|---|
| 1 | | 25% discount to close fast | No |
"""


class DealCalcTests(unittest.TestCase):
    def test_meso_healthy_package_passes(self) -> None:
        packages = [
            {
                "name": "Option A (Annual Prepay)",
                "list_price": 36000,
                "discount_pct": 10,
                "net_days": 0,
                "cost_of_capital_pct": 12,
                "custom_hours": 10,
                "hourly_cost": 150,
                "monthly_variable_cost": 250,
                "months": 12,
            }
        ]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "meso.json"
            p.write_text(json.dumps(packages), encoding="utf-8")
            res = run_calc(
                "meso",
                "--file", str(p),
                "--floor-npv", "24000",
                "--floor-margin-pct", "65",
                "--json",
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            out = json.loads(res.stdout)
            self.assertTrue(out["all_above_floor"])
            pkg = out["packages"][0]
            # 36000 * 0.9 = 32400 revenue; costs = 1500 + 3000 = 4500; net = 27900; margin = 86.11%
            self.assertAlmostEqual(pkg["net_npv"], 27900.0, places=1)
            self.assertGreater(pkg["gross_margin_pct"], 85.0)

    def test_meso_breaching_floor_exits_nonzero(self) -> None:
        # 40% off $36,000 = $21,600, Net 90 at 12% CoC, plus 40 custom hrs * $150 = $6,000, plus $3,000 var cost
        # Net NPV is way below $20,000 floor -> must exit 1
        packages = [
            {
                "name": "Trap Deal (40% off + Net90 + Custom)",
                "list_price": 36000,
                "discount_pct": 40,
                "net_days": 90,
                "cost_of_capital_pct": 12,
                "custom_hours": 40,
                "hourly_cost": 150,
                "monthly_variable_cost": 250,
                "months": 12,
            }
        ]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "meso.json"
            p.write_text(json.dumps(packages), encoding="utf-8")
            res = run_calc(
                "meso",
                "--file", str(p),
                "--floor-npv", "20000",
                "--floor-margin-pct", "60",
                "--json",
            )
            self.assertEqual(res.returncode, 1)
            out = json.loads(res.stdout)
            self.assertFalse(out["all_above_floor"])
            self.assertFalse(out["packages"][0]["passes_floor"])
            self.assertLess(out["packages"][0]["net_npv"], 13000.0)

    def test_ackerman_buyer_and_seller_ladders(self) -> None:
        res_buy = run_calc("ackerman", "--side", "buyer", "--target", "10000", "--json")
        self.assertEqual(res_buy.returncode, 0, res_buy.stderr)
        buy = json.loads(res_buy.stdout)
        self.assertEqual([s["pct"] for s in buy["steps"]], [65, 85, 95, 100])
        self.assertEqual(buy["steps"][0]["amount"], 6500.0)
        self.assertEqual(buy["steps"][1]["amount"], 8500.0)
        self.assertEqual(buy["steps"][2]["amount"], 9500.0)
        # Final step nudged to non-round precision near target or exact target + non-monetary cue
        self.assertTrue(buy["non_monetary_chip_required"])

        res_sell = run_calc("ackerman", "--side", "seller", "--target", "10000", "--json")
        self.assertEqual(res_sell.returncode, 0, res_sell.stderr)
        sell = json.loads(res_sell.stdout)
        self.assertEqual([s["pct"] for s in sell["steps"]], [135, 115, 105, 100])
        self.assertEqual(sell["steps"][0]["amount"], 13500.0)
        self.assertEqual(sell["steps"][2]["amount"], 10500.0)
        # Concessions must strictly shrink in magnitude: 20%, 10%, 5%
        deltas = [abs(sell["steps"][i]["amount"] - sell["steps"][i + 1]["amount"]) for i in range(3)]
        self.assertGreater(deltas[0], deltas[1])
        self.assertGreater(deltas[1], deltas[2])

    def test_check_ledger_valid_and_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            good = Path(td) / "acme.md"
            good.write_text(GOOD_LEDGER, encoding="utf-8")
            res_ok = run_calc("check-ledger", str(good), "--json")
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr + res_ok.stdout)
            self.assertEqual(json.loads(res_ok.stdout)["status"], "pass")

            bad = Path(td) / "bad.md"
            bad.write_text(BAD_LEDGER_NAKED_DISCOUNT, encoding="utf-8")
            res_bad = run_calc("check-ledger", str(bad), "--json")
            self.assertEqual(res_bad.returncode, 1)
            payload = json.loads(res_bad.stdout)
            self.assertEqual(payload["status"], "fail")
            joined = " ".join(payload["errors"])
            self.assertIn("Principal-Agent", joined)
            self.assertIn("Asymmetric Chips", joined)
            self.assertIn("naked", joined.lower())

    def test_check_ledger_rejects_placeholders_bad_floor_and_uses_headers(self) -> None:
        # Opus P1-7: em-dash/TBD/<placeholder> If cells and empty/✗ Floor OK MUST fail; reordered columns parsed by header
        bad_placeholders = GOOD_LEDGER.replace(
            "| 1 | Annual prepay + public logo | 10% off list ($32,400) | Yes |",
            "| 1 | — | 10% off list | ✗ |\n| 2 | TBD | Free onboarding |  |\n| 3 | <explicit reciprocal commitment> | Net-60 | Yes |",
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "ph.md"
            p.write_text(bad_placeholders, encoding="utf-8")
            res = run_calc("check-ledger", str(p), "--json")
            self.assertEqual(res.returncode, 1)
            errs = json.loads(res.stdout)["errors"]
            self.assertGreaterEqual(len(errs), 5, errs)

            # Reordered columns by header name must pass when values are valid
            reordered = GOOD_LEDGER.replace(
                "| Round | If (Their Give) | Then (Our Concession) | Net Floor OK |\n"
                "|---|---|---|---|\n"
                "| 1 | Annual prepay + public logo | 10% off list ($32,400) | Yes |",
                "| Net Floor OK | Then (Our Concession) | If (Their Give) | Round |\n"
                "|---|---|---|---|\n"
                "| ✓ | 10% off list ($32,400) | Annual prepay + public logo | 1 |",
            )
            p2 = Path(td) / "reord.md"
            p2.write_text(reordered, encoding="utf-8")
            res2 = run_calc("check-ledger", str(p2), "--json")
            self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)


if __name__ == "__main__":
    unittest.main()
