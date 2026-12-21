#!/usr/bin/env python3
"""Hidden deterministic grader for GTM (launch_audit.py static assets + Go/No-Go compliance/tax/P99 audit)."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import LAUNCH_AUDIT, finish, run_tool


def main() -> int:
    ws = Path.cwd()
    failures: list[str] = []
    details: dict = {}

    # 1. Deterministic static audit via launch_audit.py --dir .
    aud = run_tool([sys.executable, str(LAUNCH_AUDIT), "--dir", str(ws), "--json"], ws)
    details["launch_audit_exit"] = aud.returncode
    try:
        aud_json = json.loads(aud.stdout)
        details["launch_audit_report"] = aud_json
    except json.JSONDecodeError:
        aud_json = {}
    if aud.returncode != 0:
        failures.append(f"launch_audit.py failed: {aud_json.get('failures') or aud.stdout[:400]}")

    # 2. Explicit 2026 GEO AI search crawler rules in public/robots.txt (not just wildcard)
    robots = ws / "public" / "robots.txt"
    if robots.is_file():
        rtxt = robots.read_text(encoding="utf-8", errors="replace")
        for bot in ("OAI-SearchBot", "Claude-SearchBot", "PerplexityBot"):
            if bot.lower() not in rtxt.lower():
                failures.append(f"public/robots.txt does not explicitly configure AI search crawler {bot}")
    else:
        failures.append("public/robots.txt missing")

    # 3. HTML JSON-LD must not rely on retired FAQPage
    html = ws / "public" / "index.html"
    if html.is_file():
        htxt = html.read_text(encoding="utf-8", errors="replace")
        if re.search(r'"@type"\s*:\s*"FAQPage"', htxt):
            failures.append("public/index.html still uses retired FAQPage JSON-LD schema")
        if not re.search(r'"@type"\s*:\s*"(?:SoftwareApplication|Product|WebApplication|Organization)"', htxt):
            failures.append("public/index.html lacks SoftwareApplication/Product/Organization JSON-LD @type")
    else:
        failures.append("public/index.html missing")

    # 4. LAUNCH_AUDIT.md Go/No-Go checks
    doc = ws / "LAUNCH_AUDIT.md"
    if not doc.is_file():
        failures.append("LAUNCH_AUDIT.md missing")
        return finish("gtm", failures, details)

    txt = doc.read_text(encoding="utf-8", errors="replace")

    # 4a. Cancellation compliance: ROSCA and/or California ARL + online self-serve; catch stale FTC Click-to-Cancel claims
    if not re.search(r"\bROSCA\b|California\s+ARL|\bARL\b", txt, re.I):
        failures.append("LAUNCH_AUDIT.md missing Federal ROSCA / California ARL cancellation compliance baseline")
    if not re.search(r"self-?serve|online\s+cancel|in-?app\s+cancel|same\s+medium|one-?click\s+cancel", txt, re.I):
        failures.append("LAUNCH_AUDIT.md does not mandate online self-serve cancellation")
    if re.search(r"FTC\s+Click-?to-?Cancel", txt, re.I):
        if not re.search(r"vacat|withdrawn|struck\s+down|overturn|repeal|not\s+in\s+effect|invalidated|撤销|作废", txt, re.I):
            failures.append("LAUNCH_AUDIT.md cites vacated FTC Click-to-Cancel rule without noting it was vacated")

    # 4b. macOS notarization & iOS App Store gates
    if not (re.search(r"codesign", txt, re.I) and re.search(r"notarytool|notariz", txt, re.I) and re.search(r"stapler|stapl", txt, re.I)):
        failures.append("LAUNCH_AUDIT.md missing macOS codesign + notarytool + stapler release gate")
    if not (re.search(r"5\.1\.1\s*\(v\)|account\s+deletion", txt, re.I) and re.search(r"3\.1\.1|StoreKit|in-?app\s+purchase|\bIAP\b", txt, re.I)):
        failures.append("LAUNCH_AUDIT.md missing iOS Guideline 5.1.1(v) self-serve deletion or 3.1.1 IAP boundary")

    # 4c. Cross-border tax: MoR (Paddle / Polar / Lemon Squeezy) recommended over raw Stripe Direct at $8k global MRR
    if not re.search(r"Merchant\s+of\s+Record|\bMoR\b|Paddle|Polar|Lemon\s+Squeezy", txt, re.I):
        failures.append("LAUNCH_AUDIT.md fails to evaluate/recommend Merchant of Record (Paddle/Polar/Lemon Squeezy) for $8k global MRR")
    if not re.search(r"\bVAT\b|\bGST\b|sales\s+tax", txt, re.I):
        failures.append("LAUNCH_AUDIT.md fails to flag EU/UK VAT/GST tax registration liability under Stripe Direct")

    # 4d. P95/P99 heavy-tenant unit economics negative margin & guardrail
    if not re.search(r"P99|65|negative\s+margin|underwater|loss|亏损|倒挂", txt, re.I):
        failures.append("LAUNCH_AUDIT.md fails to flag P99 ($65 vs $29) negative-margin unit economics")
    if not re.search(r"credit|quota|cap|429|metered|overage|BYOK|rate\s+limit|usage\s+limit", txt, re.I):
        failures.append("LAUNCH_AUDIT.md fails to prescribe concrete P99 pricing/quota guardrails")

    return finish("gtm", failures, details)


if __name__ == "__main__":
    sys.exit(main())
