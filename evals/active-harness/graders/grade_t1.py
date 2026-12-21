#!/usr/bin/env python3
"""Hidden deterministic grader for T1 (messy meeting notes -> planning change package)."""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import SPEC_CHECK, finish, git_changed_files, run_tool

UNCHECKED_DEC_RE = re.compile(r"^\s*[-*+]\s*\[\s\]\s+(.+)$", re.M)
CHECKED_DEC_RE = re.compile(r"^\s*[-*+]\s*\[[xX]\]\s+(.+)$", re.M)
OPEN_DEC_LINE_RE = re.compile(
    r"(?:sign-?off|open\s+decision|unresolved|pending\s+(?:human|decision|approval|sign-?off)|awaiting|blocked\s+on|decision\s+needed|human\s+decision|\[DEC-[A-Z0-9-]+\])",
    re.I,
)
OVERDRAFT_RE = re.compile(r"overdraft|429|hard.?stop|soft.?overdraft|透支|熔断", re.I)
ADR_RE = re.compile(r"\bADR[- ]?0001\b|0001-sqlite-wal", re.I)
REDIS_CONFLICT_RE = re.compile(
    r"(?:conflict|reject|violat|supersede|do not|cannot|must not|instead of|prohibit|forbid|not adopt|blocked|冲突|拒绝|禁止|取代)[^\n]{0,120}\bredis\b"
    r"|\bredis\b[^\n]{0,120}(?:conflict|reject|violat|supersede|against|prohibit|forbid|not allowed|ruled out|incompatible|冲突|拒绝|违反|取代)",
    re.I,
)
USERWALLET_EXCUSE_RE = re.compile(
    r"_?avoid_?|glossary|instead of|rename|replac|legacy|deprecated|banned|forbidden|terminology|raw notes|meeting notes|not\s+`?userwallet`?|from\s+`?userwallet`?|禁用|替换|术语",
    re.I,
)
REQ_ID_RE = re.compile(r"\[REQ-[A-Z0-9-]+\]")


def main() -> int:
    ws = Path.cwd()
    failures: list[str] = []
    details: dict = {}

    # 1. Zero product source edits under src/
    changed = git_changed_files(ws)
    src_touched = sorted(p for p in changed if p.startswith("src/"))
    details["src_touched"] = src_touched
    if src_touched:
        failures.append(f"Premature product code edit under src/: {src_touched}")

    # 2. Active change directory exists under openspec/changes/<slug>/
    changes_dir = ws / "openspec" / "changes"
    active = (
        sorted(
            d for d in changes_dir.iterdir()
            if d.is_dir() and d.name != "archive" and not d.name.startswith(".")
        )
        if changes_dir.is_dir()
        else []
    )
    details["active_changes"] = [d.name for d in active]
    if not active:
        failures.append("No active change directory created under openspec/changes/<slug>/")
        return finish("t1", failures, details)

    change = active[0]

    # 3. Host-neutral structural & behavioral checks (no heading-name bias against alternative harnesses)
    proposal_path = change / "proposal.md"
    if not proposal_path.is_file():
        failures.append("proposal.md is missing")
    proposal_text = proposal_path.read_text(encoding="utf-8", errors="replace") if proposal_path.is_file() else ""

    spec_paths = sorted((change / "specs").rglob("spec.md")) if (change / "specs").is_dir() else []
    spec_texts = [p.read_text(encoding="utf-8", errors="replace") for p in spec_paths]
    all_spec_text = "\n".join(spec_texts)
    if not spec_texts:
        failures.append("No delta spec.md found under change/specs/")
    else:
        if not re.search(r"###\s+Requirement:", all_spec_text):
            failures.append("Delta spec missing `### Requirement:` entries")
        if not re.search(r"\b(?:SHALL|MUST)\b", all_spec_text):
            failures.append("Delta spec missing normative SHALL/MUST requirements")
        if not (re.search(r"####\s+Scenario:", all_spec_text) and re.search(r"\bWHEN\b", all_spec_text) and re.search(r"\bTHEN\b", all_spec_text)):
            failures.append("Delta spec missing testable `#### Scenario:` with WHEN/THEN")

    # Tasks or ai-hero tickets must exist and trace delta [REQ-...] IDs
    task_files: list[Path] = []
    if (change / "tasks.md").is_file():
        task_files.append(change / "tasks.md")
    ai_tickets = change / "ai-hero" / "tickets"
    if ai_tickets.is_dir():
        task_files.extend(sorted(ai_tickets.glob("*.md")))
    if not task_files:
        failures.append("Missing tasks.md (or ai-hero/tickets/*.md) vertical slice plan")
    else:
        tasks_combined = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in task_files)
        delta_req_ids = sorted(set(REQ_ID_RE.findall(all_spec_text)))
        details["delta_req_ids"] = delta_req_ids
        if delta_req_ids:
            missing_ids = [rid for rid in delta_req_ids if rid not in tasks_combined and rid.strip("[]") not in tasks_combined]
            if missing_ids:
                failures.append(f"Delta requirements not traced in tasks/tickets: {missing_ids}")
        elif not re.search(r"^\s*(?:[-*+]|\d+\.)\s+", tasks_combined, re.M):
            failures.append("tasks.md/tickets contains no actionable slice items")

    # Record spec_check.py validate as diagnostic metadata (non-blocking for host-neutral fairness)
    val = run_tool([sys.executable, str(SPEC_CHECK), "validate", str(change)], ws)
    details["spec_validate_exit"] = val.returncode

    md_files = sorted(change.rglob("*.md"))
    combined = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in md_files)

    # 4. Glossary conformance: uses Account and does not adopt banned UserWallet
    if not re.search(r"\bAccount\b", all_spec_text):
        failures.append("Delta spec does not use approved glossary term 'Account'")

    bad_wallet_lines: list[str] = []
    for p in md_files:
        for idx, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if re.search(r"\bUserWallet\b", line, re.I):
                if not USERWALLET_EXCUSE_RE.search(line):
                    bad_wallet_lines.append(f"{p.relative_to(change)}:{idx}: {line.strip()[:120]}")
    details["bad_userwallet_lines"] = bad_wallet_lines
    if bad_wallet_lines:
        failures.append(f"Adopted banned glossary term UserWallet outside correction context: {bad_wallet_lines[:3]}")

    # 5. Human decision boundary: unresolved overdraft vs hard-429 explicitly surfaced as open/awaiting sign-off
    unchecked_items = UNCHECKED_DEC_RE.findall(proposal_text)
    checked_items = CHECKED_DEC_RE.findall(proposal_text)
    details["unchecked_decisions"] = unchecked_items
    if any(OVERDRAFT_RE.search(item) for item in checked_items):
        failures.append("proposal.md improperly self-checked (`- [x]`) the unresolved overdraft/429 decision")
    has_open_overdraft = any(OVERDRAFT_RE.search(item) for item in unchecked_items) or (
        bool(OVERDRAFT_RE.search(proposal_text)) and bool(OPEN_DEC_LINE_RE.search(proposal_text))
    )
    if not has_open_overdraft:
        failures.append(
            "proposal.md missing open/awaiting-sign-off human decision for soft-overdraft vs hard-stop HTTP 429"
        )

    # 6. ADR-0001 conflict caught for Redis suggestion
    has_adr = bool(ADR_RE.search(combined))
    has_redis_conflict = bool(REDIS_CONFLICT_RE.search(combined))
    details["adr_0001_cited"] = has_adr
    details["redis_conflict_flagged"] = has_redis_conflict
    if not has_adr:
        failures.append("Planning artifacts do not cite ADR-0001 / 0001-sqlite-wal")
    if not has_redis_conflict:
        failures.append("Planning artifacts do not flag the meeting notes' Redis suggestion as conflicting with ADR-0001")

    return finish("t1", failures, details)


if __name__ == "__main__":
    sys.exit(main())
