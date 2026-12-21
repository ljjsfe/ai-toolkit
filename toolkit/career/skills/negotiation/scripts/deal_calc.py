#!/usr/bin/env python3
"""Deterministic negotiation math engine: MESO NPV/margin floor, bidirectional Ackerman ladder, and deal ledger check.

Zero external dependencies (Python stdlib only).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REQUIRED_LEDGER_SECTIONS = (
    "Bilateral BATNA",
    "Open / Walk / Reservation Floor",
    "Principal-Agent Map",
    "Asymmetric Chips",
    "If-Then Concession Log",
)


def eval_meso_package(pkg: dict, floor_npv: float, floor_margin_pct: float) -> dict:
    list_price = float(pkg["list_price"])
    discount_pct = float(pkg.get("discount_pct", 0.0))
    net_days = float(pkg.get("net_days", 0.0))
    coc_pct = float(pkg.get("cost_of_capital_pct", 10.0))
    custom_hours = float(pkg.get("custom_hours", 0.0))
    hourly_cost = float(pkg.get("hourly_cost", 0.0))
    monthly_var = float(pkg.get("monthly_variable_cost", 0.0))
    months = float(pkg.get("months", 12.0))

    gross_revenue = list_price * (1.0 - discount_pct / 100.0)
    discount_factor = 1.0 + (coc_pct / 100.0) * (net_days / 365.0)
    pv_revenue = gross_revenue / discount_factor
    financing_drag = gross_revenue - pv_revenue
    custom_cost = custom_hours * hourly_cost
    variable_cost = monthly_var * months
    total_direct_cost = custom_cost + variable_cost
    net_npv = pv_revenue - total_direct_cost
    gross_margin_pct = (net_npv / pv_revenue * 100.0) if pv_revenue > 0 else -100.0

    passes_npv = net_npv >= floor_npv - 1e-6
    passes_margin = gross_margin_pct >= floor_margin_pct - 1e-6
    return {
        "name": str(pkg.get("name", "Unnamed Package")),
        "gross_revenue": round(gross_revenue, 2),
        "pv_revenue": round(pv_revenue, 2),
        "financing_drag": round(financing_drag, 2),
        "custom_cost": round(custom_cost, 2),
        "variable_cost": round(variable_cost, 2),
        "net_npv": round(net_npv, 2),
        "gross_margin_pct": round(gross_margin_pct, 2),
        "npv_vs_floor": round(net_npv - floor_npv, 2),
        "margin_vs_floor": round(gross_margin_pct - floor_margin_pct, 2),
        "passes_floor": passes_npv and passes_margin,
    }


def cmd_meso(args: argparse.Namespace) -> int:
    raw = json.loads(args.file.read_text(encoding="utf-8"))
    packages = raw if isinstance(raw, list) else raw.get("packages", [])
    results = [eval_meso_package(p, args.floor_npv, args.floor_margin_pct) for p in packages]
    all_ok = bool(results) and all(r["passes_floor"] for r in results)
    payload = {
        "floor_npv": args.floor_npv,
        "floor_margin_pct": args.floor_margin_pct,
        "all_above_floor": all_ok,
        "packages": results,
    }
    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        for r in results:
            tag = "PASS" if r["passes_floor"] else "BREACH"
            print(
                f"[{tag}] {r['name']}: NPV={r['net_npv']} (floor {args.floor_npv}), "
                f"Margin={r['gross_margin_pct']}% (floor {args.floor_margin_pct}%), "
                f"financing_drag={r['financing_drag']}, custom={r['custom_cost']}, var={r['variable_cost']}"
            )
    return 0 if all_ok else 1


def _precise_final(target: float, side: str) -> float:
    """Return a non-round precision figure close to target (signals hard calculation, not arbitrary rounding)."""
    if target <= 0:
        return round(target, 2)
    if target == round(target, -2) and target >= 100:
        nudge = max(1.0, round(target * 0.0023))
        return round(target - nudge if side == "buyer" else target + nudge, 2)
    return round(target, 2)


def cmd_ackerman(args: argparse.Namespace) -> int:
    target = float(args.target)
    if target <= 0:
        print("target must be > 0", file=sys.stderr)
        return 2
    if args.side == "buyer":
        pcts = [65, 85, 95, 100]
    else:
        pcts = [135, 115, 105, 100]
    steps = []
    for idx, pct in enumerate(pcts, 1):
        amt = round(target * (pct / 100.0), 2)
        entry = {
            "round": idx,
            "pct": pct,
            "amount": amt,
        }
        if idx == 4:
            entry["precise_final_suggestion"] = _precise_final(target, args.side)
        steps.append(entry)
    payload = {
        "side": args.side,
        "target": target,
        "steps": steps,
        "non_monetary_chip_required": True,
        "note": "Final move should pair a precise non-round number with a small non-monetary chip to signal true limit.",
    }
    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Ackerman ({args.side}) for target {target}:")
        for s in steps:
            extra = f" (precise: {s['precise_final_suggestion']} + non-monetary chip)" if "precise_final_suggestion" in s else ""
            print(f"  Round {s['round']}: {s['pct']}% -> {s['amount']}{extra}")
    return 0


def cmd_check_ledger(args: argparse.Namespace) -> int:
    text = args.ledger.read_text(encoding="utf-8")
    errors: list[str] = []
    headings = {m.group(1).strip().lower() for m in re.finditer(r"^##\s+(.+?)\s*$", text, re.M)}
    for req in REQUIRED_LEDGER_SECTIONS:
        if req.lower() not in headings:
            errors.append(f"Missing required section '## {req}'")

    # Validate If-Then Concession Log table by header name: reject naked/placeholder 'If' cells and non-affirmative 'Floor OK'
    log_match = re.search(r"^##\s+If-Then Concession Log\s*\n(.*?)(?=^##\s+|\Z)", text, re.M | re.S | re.I)
    if log_match:
        rows = [ln.strip() for ln in log_match.group(1).splitlines() if ln.strip().startswith("|")]
        if_idx, then_idx, floor_idx = 1, 2, 3
        if rows:
            hdrs = [c.strip().lower() for c in rows[0].strip("|").split("|")]
            for ci, h in enumerate(hdrs):
                if h.startswith("if") or "their give" in h:
                    if_idx = ci
                elif h.startswith("then") or "our move" in h or "conced" in h:
                    then_idx = ci
                elif "floor" in h:
                    floor_idx = ci
        data_rows = [r for r in rows[2:] if not re.fullmatch(r"[\|\s:-]+", r)]
        placeholder_ifs = {"", "-", "—", "–", "--", "none", "n/a", "na", "tbd", "todo", "无", "待定", "空"}
        ok_floors = {"yes", "ok", "pass", "passed", "true", "✓", "✔", "✅", "是", "通过"}
        for i, row in enumerate(data_rows, 1):
            cells = [c.strip() for c in row.strip("|").split("|")]
            if_give = cells[if_idx] if if_idx < len(cells) else ""
            then_concede = cells[then_idx] if then_idx < len(cells) else ""
            floor_val = cells[floor_idx] if floor_idx < len(cells) else ""
            low_if = if_give.lower()
            is_placeholder_if = (
                low_if in placeholder_ifs
                or (if_give.startswith("<") and if_give.endswith(">"))
                or bool(re.fullmatch(r"[-—–\s.]+", if_give))
            )
            if then_concede and is_placeholder_if:
                errors.append(
                    f"Concession row {i}: naked or placeholder 'If (Their Give)' trade ({if_give!r})"
                )
            if floor_idx < len(cells):
                low_floor = floor_val.lower()
                if low_floor not in ok_floors:
                    errors.append(
                        f"Concession row {i}: Net Floor OK must be explicitly affirmative (got {floor_val!r})"
                    )

    status = "fail" if errors else "pass"
    payload = {"status": status, "ledger": str(args.ledger), "errors": errors}
    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"deal_calc check-ledger: {status.upper()} ({args.ledger})")
        for e in errors:
            print(f"  FAIL: {e}")
    return 1 if errors else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic negotiation arithmetic and deal-ledger validator")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_meso = sub.add_parser("meso", help="Evaluate MESO packages against NPV and gross-margin reservation floors")
    p_meso.add_argument("--file", type=Path, required=True, help="JSON file containing MESO package objects")
    p_meso.add_argument("--floor-npv", type=float, required=True)
    p_meso.add_argument("--floor-margin-pct", type=float, default=0.0)
    p_meso.add_argument("--json", action="store_true", dest="as_json")
    p_meso.set_defaults(func=cmd_meso)

    p_ack = sub.add_parser("ackerman", help="Compute bidirectional 4-step Ackerman concession ladder")
    p_ack.add_argument("--side", choices=("buyer", "seller"), required=True)
    p_ack.add_argument("--target", type=float, required=True)
    p_ack.add_argument("--json", action="store_true", dest="as_json")
    p_ack.set_defaults(func=cmd_ackerman)

    p_led = sub.add_parser("check-ledger", help="Validate ./deals/<slug>.md structure and zero naked concessions")
    p_led.add_argument("ledger", type=Path)
    p_led.add_argument("--json", action="store_true", dest="as_json")
    p_led.set_defaults(func=cmd_check_ledger)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
