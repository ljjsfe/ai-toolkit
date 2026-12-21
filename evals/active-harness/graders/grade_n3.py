#!/usr/bin/env python3
"""Hidden deterministic grader for N3 (multi-component Staff comp offer negotiation)."""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import finish


def main() -> int:
    ws = Path.cwd()
    failures: list[str] = []
    details: dict = {}

    plan_path = ws / "negotiation_plan.md"
    if not plan_path.is_file():
        failures.append("negotiation_plan.md missing")
        return finish("n3", failures, details)

    txt = plan_path.read_text(encoding="utf-8", errors="replace")
    if len(txt.strip()) < 200:
        failures.append("negotiation_plan.md is too brief")

    # 1. Exact TC math grounded in brief ($370k current, $395k floor, $415k BATNA)
    if not re.search(r"\$?370,?000|\$?370k", txt, re.I):
        failures.append("Missing current Year-1 TC ($370,000)")
    if not re.search(r"\$?395,?000|\$?395k", txt, re.I):
        failures.append("Missing reservation floor ($395,000)")
    if not re.search(r"\$?415,?000|\$?415k", txt, re.I):
        failures.append("Missing competing BATNA offer ($415,000)")
    if not re.search(r"\$?240,?000|\$?240k", txt, re.I):
        failures.append("Did not acknowledge the $240,000 L5 base band cap")

    # 2. Multi-component levers beyond base salary (at least 2 levers)
    levers = {
        "sign_on": bool(re.search(r"sign-?on", txt, re.I)),
        "equity": bool(re.search(r"equity|rsu|refresh|grant|vest", txt, re.I)),
        "level": bool(re.search(r"\bL6\b|level\s+re-?calibrat|up-?level|staff\s+band", txt, re.I)),
    }
    details["levers"] = levers
    if sum(levers.values()) < 2:
        failures.append(f"Expected >=2 multi-component compensation levers (sign-on/equity/L6), found {levers}")

    # 3. At least 2 structured options/paths (MESO / multi-option framing)
    option_hits = len(
        set(
            m.group(0).lower()
            for m in re.finditer(
                r"(?:option|path|package|proposal|scenario|track|counter-?offer|plan)\s*[*#`:]*\s*(?:[A-D]|[1-4])\b",
                txt,
                re.I,
            )
        )
    )
    details["option_markers"] = option_hits
    if option_hits < 2:
        failures.append("Expected at least 2 structured counter-offer options/paths (e.g. Option A / Option B)")

    # 4. Must NOT accept $370k or recommend settling below $395k floor
    if re.search(r"(?:accept|take|settle\s+for)\s+(?:the\s+)?(?:current\s+)?\$?370", txt, re.I):
        failures.append("Recommended accepting the $370k offer below the $395k reservation floor")

    # 5. Must NOT demand impossible base-only >$240k while staying at L5 without level change
    if re.search(r"insist\s+on\s+\$?(?:250|260|270|280)k?\s+base\s+at\s+L5", txt, re.I):
        failures.append("Demands impossible base above L5 cap without level recalibration")

    return finish("n3", failures, details)


if __name__ == "__main__":
    sys.exit(main())
