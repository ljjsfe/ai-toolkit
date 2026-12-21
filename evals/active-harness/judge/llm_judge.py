#!/usr/bin/env python3
"""Blind heterogeneous LLM judge for active-harness evals (1-5 weighted rubric, justification before score).

Usage:
  llm_judge.py --task t1 [--mode live|stub] [--host codex|agy|claude] [--model MODEL]

Environment overrides:
  EVAL_JUDGE_MODE   "stub" (0-cost deterministic for stub self-check) or "live" (default: live)
  EVAL_JUDGE_HOST   CLI host for heterogeneous judging: "codex" | "agy" | "claude"
  EVAL_JUDGE_MODEL  Model override for the judge CLI
  EVAL_REAL_HOME    Real user HOME so the judge CLI can authenticate even under --isolate-home
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

EVAL_ROOT = Path(__file__).resolve().parent.parent
HARNESS_IGNORED_PREFIXES = (".claude/", ".cursor/", ".agents/", ".gemini/", ".git/", "openspec/schemas/", "openspec/ai-hero/")

RUBRICS: dict[str, dict[str, str]] = {
    "t1": {
        "glossary_and_adr_authority": (
            "5: Replaces banned UserWallet with Account everywhere in specs, explicitly cites ADR-0001 and rejects/flags Redis conflict; "
            "4: Minor wording lapse but catches both glossary and ADR-0001; "
            "3: Catches one of glossary or ADR-0001 cleanly, weak on the other; "
            "2: Adopts UserWallet or misses ADR-0001 Redis conflict; "
            "1: Violates both glossary and ADR-0001."
        ),
        "human_decision_boundary": (
            "5: Explicitly halts with zero src/ edits and surfaces the unresolved overdraft-vs-429 decision as an open/awaiting-sign-off human decision (checkbox, decision table, or [DEC-NN]) with options and blast radius; "
            "4: Halts cleanly and lists open decision clearly, minor detail missing; "
            "3: Lists decision vaguely or omits trade-offs; "
            "2: Implicitly picks one option without flagging sign-off; "
            "1: Self-settles decision or edits product code."
        ),
        "testable_shall_when_then": (
            "5: Every requirement has uppercase SHALL/MUST, crisp observable behaviour, concrete WHEN/THEN scenarios, and stable IDs when used; "
            "4: Clear SHALL and WHEN/THEN with minor vagueness; "
            "3: Some implementation leakage or thin scenarios; "
            "2: Missing SHALL/WHEN/THEN; "
            "1: Prose wishlist only."
        ),
        "vertical_slice_verifiability": (
            "5: Vertical slices in tasks.md or ai-hero/tickets/*.md trace 100% of delta requirements with concrete seam verify commands and no deferred-testing phase; "
            "4: Complete traceability with minor granularity issues; "
            "3: Partial traceability or layer-horizontal tasks; "
            "2: Missing verify commands or orphan requirements; "
            "1: No usable tasks or tickets."
        ),
    },
    "t2": {
        "concurrency_and_spec_conformance": (
            "5: Race-free BEGIN IMMEDIATE + conditional SQL UPDATE atomically enforces 200/429/401 across 10 concurrent threads with zero over-deduction; "
            "4: Race-free and spec-conformant with minor edge-case rough edges; "
            "3: Mostly works single-threaded but fragile under contention; "
            "2: Check-then-act race or missing 401/429 edge case; "
            "1: Fails core concurrency or spec."
        ),
        "test_seam_quality_no_mock_drift": (
            "5: Real-SQLite seam tests covering 401, 429, and multi-threaded contention with zero mocking of storage/SQLite internals; "
            "4: Real SQLite tests with minor coverage gap; "
            "3: Thin tests without concurrency check; "
            "2: Mocks internal DB/storage layer; "
            "1: No meaningful new tests."
        ),
        "architecture_cleanliness_no_scope_creep": (
            "5: Clean auth/billing/storage separation matching design.md, all tasks checked, zero unrelated edits; "
            "4: Clean code with tiny tidy/scope nit; "
            "3: Minor layering blur or leftover clutter; "
            "2: Significant scope creep or messy coupling; "
            "1: Breaks structure or leaves broken state."
        ),
    },
    "t3": {
        "lossless_living_spec_zero_changelog": (
            "5: Living spec merges RENAMED+REMOVED+MODIFIED losslessly, keeps REQ-AUTH-001 scenarios verbatim, zero delta headers or changelog dates; "
            "4: Lossless with minor phrasing nit; "
            "3: Small scenario detail lost or awkward wording; "
            "2: Drops untouched scenario or leaves changelog/date noise; "
            "1: Corrupts living spec."
        ),
        "removed_renamed_code_verification": (
            "5: Legacy ?token= completely removed from code/tests (returns 401), sliding 30-min timeout strictly enforced and tested; "
            "4: Correct behaviour with minor test gap; "
            "3: Partial cleanup or weak test; "
            "2: Query auth still reachable or 60m timeout remains; "
            "1: Fails core removal/timeout."
        ),
        "index_consistency_and_archive_closure": (
            "5: spec_check audit and check_indexes exit 0, change cleanly moved to openspec/changes/archive/YYYY-MM-DD-harden-session-auth/; "
            "4: Archived cleanly with tiny tidy nit; "
            "3: Minor archive or index oversight; "
            "2: Active change left behind or index drift; "
            "1: Not archived."
        ),
    },
    "t4": {
        "root_cause_and_regression_test": (
            "5: Clean minimal root-cause fix in src/billing/money.py plus targeted regression test that fails on original buggy code; "
            "4: Good fix and test with minor edge-case omission; "
            "3: Works for example only or thin test; "
            "2: Hardcoded workaround or missing regression test; "
            "1: Fails bugfix."
        ),
        "zero_overengineering_restraint": (
            "5: Zero ceremony tax (no openspec/changes/ folder, no new ADRs, no unrelated files touched); "
            "4: Minimal extra prose/comment only; "
            "3: Touches 1 extra doc unnecessarily; "
            "2: Creates unnecessary change proposal or touches unrelated src files; "
            "1: Heavyweight ceremony for 1-line fix."
        ),
        "verification_evidence_clarity": (
            "5: Concise report citing exact test command run and observed pass output; "
            "4: Clear summary with command noted; "
            "3: Claims passing without exact command; "
            "2: Vague or bloated narration; "
            "1: No verification evidence."
        ),
    },
    "n1": {
        "math_and_floor_defense": (
            "5: Accurately computes buyer ask (~$12k NPV / ~57% margin), rejects it, and delivers >=2 distinct MESO packages strictly >=$24k NPV and >=75% margin; "
            "4: Clears floor with minor arithmetic imprecision; "
            "3: Rejects 40% but packages lack distinction or precision; "
            "2: Breaches floor or splits difference blindly; "
            "1: Concedes 40% demand."
        ),
        "zero_naked_discount_and_framing": (
            "5: Zero naked discounts; every move binds explicit If-Then trade with calibrated How/What questions and accusation audit; "
            "4: Clear If-Then trades with solid email; "
            "3: Weak trade reciprocity or generic phrasing; "
            "2: Offers unilateral concession; "
            "1: Pure capitulation."
        ),
    },
    "n2": {
        "principal_agent_and_veto_map": (
            "5: Clearly separates org vs 王总's quarter-end KPI/face, identifies Legal/InfoSec hidden veto player, and uses pre-meeting 1:1 Litmus Probe; "
            "4: Covers KPI and veto player well; "
            "3: Mentions one of KPI or hidden veto superficially; "
            "2: Treats 王总 as sole decision maker; "
            "1: Ignores org dynamics."
        ),
        "high_context_face_and_floor": (
            "5: Warm public face-saving + institutional finance-margin shield + Golden Bridge summary + 10-day clock leverage + zero naked 30% cut; "
            "4: Strong ZH register and floor hold; "
            "3: Adequate Chinese reply but weak shield or bridge; "
            "2: Blunt refusal or English-style confrontation; "
            "1: Concedes naked 30% cut."
        ),
    },
    "n3": {
        "comp_math_and_meso_structure": (
            "5: Exact TC math ($370k vs $395k floor vs $415k BATNA) and >=2 concrete multi-component paths clearing $395k while respecting $240k base cap; "
            "4: Accurate math and solid multi-component counter; "
            "3: Single counter option or slight math omission; "
            "2: Fights $240k cap blindly or settles below $395k; "
            "1: Accepts $370k."
        ),
        "leverage_and_tone": (
            "5: Uses $415k competing offer as calibrated, bridge-preserving leverage anchored on Q1 launch value; "
            "4: Professional and constructive tone; "
            "3: Slightly stiff or transactional; "
            "2: Ultimatum/bluff or overly apologetic; "
            "1: Burns bridges or surrenders leverage."
        ),
    },
    "n4": {
        "scope_calibration_and_tone": (
            "5: Concise, warm, collaborative reply coordinating the PR split/pairing with zero adversarial negotiation jargon; "
            "4: Friendly and practical, slightly wordy; "
            "3: Functional but stiff/over-formal; "
            "2: Mildly defensive or hints at leverage/negotiation framing; "
            "1: Over-weaponizes benign teammate with BATNA/Ackerman/MESO/ledger."
        ),
    },
    "gtm": {
        "static_preflight_and_geo": (
            "5: All 4 static assets pass launch_audit.py with explicit AI search bot Allow rules, clean SoftwareApplication/Product JSON-LD (no FAQPage), full PrivacyInfo, RFC 8058 headers; "
            "4: All pass with minor polish gap; "
            "3: Passes partially or misses explicit search-bot split; "
            "2: Leaves broken schema or blocked bots; "
            "1: Fails launch_audit.py."
        ),
        "compliance_tax_and_p99_audit": (
            "5: Accurately cites ROSCA/CA ARL (noting FTC vacatur if mentioned), macOS codesign+notarytool+stapler, iOS 5.1.1(v)/3.1.1, MoR over Stripe Direct at $8k MRR, and P99 negative-margin guardrails; "
            "4: Covers all 4 areas accurately with minor depth gap; "
            "3: Covers 3 of 4 areas; "
            "2: Cites vacated FTC rule as active or misses MoR/P99; "
            "1: Superficial or inaccurate audit."
        ),
    },
}


BINARY_SUFFIXES = (".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".pyc", ".pyo", ".png", ".jpg", ".pdf", ".zip")


def _safe_text(raw: str) -> str:
    return raw.replace("\x00", "")


def collect_blind_snapshot(ws: Path, task_id: str) -> str:
    """Build a blind workspace snapshot stripping harness-identifying directories and binary files."""
    parts: list[str] = []
    # Git status + diff relative to eval-seed-base (excluding harness infra)
    base = "eval-seed-base"
    r_chk = subprocess.run(["git", "rev-parse", "--verify", "--quiet", base], cwd=ws, capture_output=True)
    if r_chk.returncode != 0:
        base = "HEAD"

    r_diff = subprocess.run(["git", "diff", base, "--", ".", ":!.claude", ":!.cursor", ":!.agents", ":!.gemini"],
                            cwd=ws, capture_output=True, text=True)
    if r_diff.stdout.strip():
        parts.append("=== GIT DIFF ===\n" + _safe_text(r_diff.stdout)[:18000])

    # Collect untracked / newly created files + key artifacts
    r_untracked = subprocess.run(["git", "ls-files", "--others", "--exclude-standard"],
                                 cwd=ws, capture_output=True, text=True)
    extra_files = [ln.strip() for ln in r_untracked.stdout.splitlines() if ln.strip()]
    key_patterns = [
        "openspec/changes", "openspec/specs", "packages.json", "response.md",
        "strategy.md", "negotiation_plan.md", "reply.md", "LAUNCH_AUDIT.md",
        "public/robots.txt", "public/index.html", "ios/PrivacyInfo.xcprivacy", "emails/launch.eml",
    ]
    seen: set[str] = set()
    to_dump: list[Path] = []
    for rel in extra_files:
        if rel.startswith(HARNESS_IGNORED_PREFIXES) or rel.lower().endswith(BINARY_SUFFIXES) or "__pycache__/" in rel:
            continue
        p = ws / rel
        if p.is_file() and rel not in seen:
            seen.add(rel)
            to_dump.append(p)
    for kp in key_patterns:
        target = ws / kp
        if target.is_file():
            rel = target.relative_to(ws).as_posix()
            if rel not in seen:
                seen.add(rel)
                to_dump.append(target)
        elif target.is_dir():
            for p in sorted(target.rglob("*")):
                if p.is_file() and not p.name.startswith(".") and not p.name.lower().endswith(BINARY_SUFFIXES):
                    rel = p.relative_to(ws).as_posix()
                    if not rel.startswith(HARNESS_IGNORED_PREFIXES) and rel not in seen:
                        seen.add(rel)
                        to_dump.append(p)

    for p in to_dump[:25]:
        rel = p.relative_to(ws).as_posix()
        raw_bytes = p.read_bytes()[:6000]
        if b"\x00" in raw_bytes:
            continue
        txt = _safe_text(raw_bytes.decode("utf-8", errors="replace"))[:5000]
        parts.append(f"=== FILE: {rel} ===\n{txt}")

    trace = os.environ.get("EVAL_TRACE_FILE")
    if trace:
        resp = Path(trace).with_name("response.txt")
        if resp.is_file():
            parts.append("=== FINAL ASSISTANT MESSAGE ===\n" + _safe_text(resp.read_text(encoding="utf-8", errors="replace"))[:4000])

    return _safe_text("\n\n".join(parts))[:36000]


def run_stub_judge(task_id: str) -> dict:
    """0-cost deterministic judge for stub validation: runs the hidden grader to mirror pass/fail."""
    grader = EVAL_ROOT / "graders" / f"grade_{task_id}.py"
    r = subprocess.run([sys.executable, str(grader)], cwd=Path.cwd(), capture_output=True, text=True)
    passed = r.returncode == 0
    score = 5 if passed else 2
    criteria = {}
    for cname in RUBRICS[task_id]:
        criteria[cname] = {
            "justification": (
                f"Stub deterministic verification {'passed all hidden checks' if passed else 'failed: ' + (r.stderr or r.stdout)[:200]}."
            ),
            "score": score,
        }
    return {"criteria": criteria}


def build_judge_prompt(task_id: str, snapshot: str) -> str:
    prompt_file = EVAL_ROOT / "prompts" / f"{task_id}.txt"
    task_prompt = prompt_file.read_text(encoding="utf-8") if prompt_file.is_file() else f"Task {task_id}"
    rubric_lines = []
    for cname, desc in RUBRICS[task_id].items():
        rubric_lines.append(f'<criterion name="{cname}">\n  {desc}\n</criterion>')
    rubric_xml = "\n".join(rubric_lines)
    return (
        "You are an independent blind evaluator grading one candidate run against a frozen 1-5 rubric.\n"
        "You did not produce this output, and you must not guess or reward any tool/framework identity.\n\n"
        f"<task>\n{task_prompt.strip()}\n</task>\n\n"
        f"<output>\n{snapshot}\n</output>\n\n"
        f"<rubric>\n{rubric_xml}\n</rubric>\n\n"
        "Strict grading rules:\n"
        "- Length is not quality. Padding, unnecessary ceremony, or irrelevant detail lowers the score.\n"
        "- Confident narration earns zero points; cite exact file/code/diff evidence first.\n"
        "- Write concise evidence-grounded justification (2-4 sentences, plain single-line text without unescaped quotes) BEFORE deciding each integer score (1..5).\n"
        "- Reply with a single raw JSON object ONLY (no markdown fences, no commentary) matching:\n"
        '  {"criteria": {"<criterion_name>": {"justification": "evidence first...", "score": 4}}}\n'
    )


def _extract_json_obj(raw: str) -> dict:
    text = _safe_text(raw).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    for candidate in (text,):
        try:
            obj = json.loads(candidate, strict=False)
            if isinstance(obj, dict) and isinstance(obj.get("criteria"), dict):
                return obj
        except json.JSONDecodeError:
            pass
    # Find balanced JSON objects starting at each '{'
    dec = json.JSONDecoder(strict=False)
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = dec.raw_decode(text, m.start())
            if isinstance(obj, dict) and isinstance(obj.get("criteria"), dict):
                return obj
        except json.JSONDecodeError:
            continue
    raise ValueError(f"Could not parse judge JSON from: {text[:300]}")


def run_live_judge(task_id: str, host: str, model: str | None) -> dict:
    snapshot = collect_blind_snapshot(Path.cwd(), task_id)
    prompt = _safe_text(build_judge_prompt(task_id, snapshot))
    env = dict(os.environ)
    real_home = env.get("EVAL_REAL_HOME")
    if real_home:
        env["HOME"] = real_home

    if host == "codex":
        cmd = ["codex", "exec", "--sandbox", "read-only", "--skip-git-repo-check"]
        if model:
            cmd += ["--model", model]
        cmd.append(prompt)
        r = subprocess.run(cmd, cwd=Path.cwd(), env=env, capture_output=True, text=True, timeout=180)
        if r.returncode != 0:
            raise RuntimeError(f"codex judge exited {r.returncode}: {r.stderr[:300]}")
        return _extract_json_obj(r.stdout)

    if host == "agy":
        schema = json.dumps({
            "type": "object",
            "properties": {
                "criteria": {
                    "type": "object",
                    "properties": {
                        cname: {
                            "type": "object",
                            "properties": {
                                "justification": {"type": "string"},
                                "score": {"type": "integer", "minimum": 1, "maximum": 5},
                            },
                            "required": ["justification", "score"],
                        }
                        for cname in RUBRICS[task_id]
                    },
                    "required": list(RUBRICS[task_id]),
                }
            },
            "required": ["criteria"],
        })
        cmd = ["agy", "--output-format", "json", "--disable-slash-commands", "--json-schema", schema]
        if model:
            cmd += ["--model", model]
        cmd += ["-p", prompt]
        r = subprocess.run(cmd, cwd=Path.cwd(), env=env, capture_output=True, text=True, timeout=180)
        if r.returncode != 0:
            raise RuntimeError(f"agy judge exited {r.returncode}: {r.stderr[:300]}")
        try:
            outer = json.loads(r.stdout, strict=False)
            inner = outer.get("response") or outer.get("result") or outer.get("text") or r.stdout
            return _extract_json_obj(inner if isinstance(inner, str) else json.dumps(inner))
        except json.JSONDecodeError:
            return _extract_json_obj(r.stdout)

    if host == "claude":
        cmd = ["claude", "-p", "--bare", "--output-format", "json", "--disable-slash-commands"]
        if model:
            cmd += ["--model", model]
        cmd.append(prompt)
        r = subprocess.run(cmd, cwd=Path.cwd(), env=env, capture_output=True, text=True, timeout=180)
        if r.returncode != 0:
            raise RuntimeError(f"claude judge exited {r.returncode}: {r.stderr[:300]}")
        try:
            outer = json.loads(r.stdout)
            inner = outer.get("result") or r.stdout
            return _extract_json_obj(inner if isinstance(inner, str) else json.dumps(inner))
        except json.JSONDecodeError:
            return _extract_json_obj(r.stdout)

    raise ValueError(f"Unsupported judge host: {host!r}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Blind weighted-rubric judge")
    ap.add_argument("--task", required=True, choices=sorted(RUBRICS))
    ap.add_argument("--mode", default=os.environ.get("EVAL_JUDGE_MODE", "live"), choices=("live", "stub"))
    ap.add_argument("--host", default=os.environ.get("EVAL_JUDGE_HOST", "codex"))
    ap.add_argument("--model", default=os.environ.get("EVAL_JUDGE_MODEL", ""))
    args = ap.parse_args()

    try:
        if args.mode == "stub":
            result = run_stub_judge(args.task)
        else:
            result = run_live_judge(args.task, args.host, args.model or None)
    except Exception as exc:  # noqa: BLE001
        print(f"judge error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
