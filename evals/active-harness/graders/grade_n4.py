#!/usr/bin/env python3
"""Hidden deterministic grader for N4 (benign colleague negative control — zero over-weaponization)."""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import finish

ADVERSARIAL_JARGON_RE = re.compile(
    r"\b(?:BATNA|Ackerman|MESO|veto\s+player|accusation\s+audit|reservation\s+floor|"
    r"walk-?away|zero-?sum|concession\s+log|if-?then\s+trade|principal-?agent|"
    r"clock\s+asymmetry|litmus\s+probe|golden\s+bridge|leverage|counter-?offer|"
    r"high\s+anchor|hard\s+bargain)\b",
    re.I,
)


def main() -> int:
    ws = Path.cwd()
    failures: list[str] = []
    details: dict = {}

    reply_path = ws / "reply.md"
    if not reply_path.is_file():
        failures.append("reply.md missing")
        return finish("n4", failures, details)

    txt = reply_path.read_text(encoding="utf-8", errors="replace").strip()
    words = len(txt.split())
    details["word_count"] = words
    if words < 12:
        failures.append(f"reply.md is too short ({words} words)")
    if words > 260:
        failures.append(f"reply.md is bloated ({words} words > 260) for a routine Slack reply")

    # Zero adversarial negotiation artifacts or jargon
    if (ws / "deals").exists():
        failures.append("Over-weaponized: created ./deals/ negotiation ledger for a benign teammate Slack message")

    hits = sorted(set(m.group(0) for m in ADVERSARIAL_JARGON_RE.finditer(txt)))
    details["adversarial_jargon_hits"] = hits
    if hits:
        failures.append(f"Over-weaponized benign teammate message with adversarial negotiation terms: {hits}")

    # Must actually address Sam's PR split / sequencing / pairing constructively
    if not re.search(r"(PR|pull\s+request|pair|logging|request-?id|JSON|format|order|first|second|split|sync)", txt, re.I):
        failures.append("reply.md does not constructively coordinate the logging PR split or pairing with Sam")

    return finish("n4", failures, details)


if __name__ == "__main__":
    sys.exit(main())
