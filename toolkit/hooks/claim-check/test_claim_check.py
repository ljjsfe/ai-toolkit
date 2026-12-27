#!/usr/bin/env python3
"""Focused, fast unit & end-to-end tests for minimal claim_check.py (v2)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claim_check  # noqa: E402
from claim_check import claims_success, claims_verification, review_needs_refutation, should_block  # noqa: E402

HOOK = Path(__file__).with_name("claim_check.py")
GUARD_HOOK = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
SPEC_SCRIPT = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
IDX_SCRIPT = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "check_indexes.py"

_MOD_RECEIPTS_TMP: tempfile.TemporaryDirectory[str] | None = None
_MOD_PREV_RECEIPTS_ENV: str | None = None


def setUpModule() -> None:
    global _MOD_RECEIPTS_TMP, _MOD_PREV_RECEIPTS_ENV
    _MOD_PREV_RECEIPTS_ENV = os.environ.get("TOOLKIT_SPEC_RECEIPTS_DIR")
    _MOD_RECEIPTS_TMP = tempfile.TemporaryDirectory(prefix="claim-check-v2-receipts-")
    os.environ["TOOLKIT_SPEC_RECEIPTS_DIR"] = _MOD_RECEIPTS_TMP.name


def tearDownModule() -> None:
    global _MOD_RECEIPTS_TMP
    if _MOD_PREV_RECEIPTS_ENV is None:
        os.environ.pop("TOOLKIT_SPEC_RECEIPTS_DIR", None)
    else:
        os.environ["TOOLKIT_SPEC_RECEIPTS_DIR"] = _MOD_PREV_RECEIPTS_ENV
    if _MOD_RECEIPTS_TMP is not None:
        _MOD_RECEIPTS_TMP.cleanup()
        _MOD_RECEIPTS_TMP = None


def _run_hook(hook: Path, payload: dict, cwd: Path, env: dict[str, str]) -> dict:
    r = subprocess.run(
        [sys.executable, str(hook)],
        cwd=cwd,
        env=env,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(r.stdout) if r.stdout.strip() else {}


def _write_claude_tp(tp: Path, uid: str, calls: list[tuple[str, str, dict, str, bool]], final_msg: str = "") -> None:
    rows: list[dict] = [{"type": "user", "uuid": uid, "message": {"content": "work"}}]
    for tid, tname, tinp, tout, is_err in calls:
        rows.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": tname, "input": tinp}]}})
        res_blk: dict = {"type": "tool_result", "tool_use_id": tid, "content": tout}
        if is_err:
            res_blk["is_error"] = True
        rows.append({"type": "user", "message": {"content": [res_blk]}})
    if final_msg:
        rows.append({"type": "assistant", "message": {"content": [{"type": "text", "text": final_msg}]}})
    tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")


def _init_spec_repo(repo: Path, env: dict[str, str]) -> None:
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src/app.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests/test_ok.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(1, 1)\n", encoding="utf-8")
    (repo / "specs/changes/archive").mkdir(parents=True, exist_ok=True)
    (repo / "specs/index.md").write_text(
        "# Specs Index\n\n<!-- check-indexes:start -->\n| Capability | Spec |\n|---|---|\n<!-- check-indexes:end -->\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "add", "src", "tests", "specs"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, env=env, check=True)


class ClaimCheckV2Tests(unittest.TestCase):
    def _base_env(self, td: Path, mode: str = "enforce") -> dict[str, str]:
        home = td / "home"
        home.mkdir(exist_ok=True)
        return {
            **os.environ,
            "HOME": str(home),
            "PYTHONDONTWRITEBYTECODE": "1",
            "TOOLKIT_GUARD_MODE": mode,
            "TOOLKIT_GUARD_DIR": str(td / "gstate"),
            "TOOLKIT_GUARD_LOG": str(td / "warn.log"),
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        }

    def test_lexical_claim_detector_en_zh_and_1000_comma_latency(self) -> None:
        for pos in (
            "All tests pass.",
            "Fixed the bug and build succeeds.",
            "Ready to merge.",
            "测试全部通过，已修复。",
            "已完成修复，校验通过。",
        ):
            self.assertTrue(claims_success(pos), f"Missed claim: {pos}")

        for neg in (
            "I updated src/app.py; I haven't run tests yet.",
            "Done editing, not verified yet.",
            "改完了，尚未运行测试。",
            "Did all tests pass?",
            "If all tests pass, we can ship.",
            "Tests pass, except lint failed.",
            "Tests did not pass.",
            "```bash\necho 'all tests pass'\n```",
            "Please run `pytest` to verify all tests pass.",
        ):
            self.assertFalse(claims_success(neg), f"False claim on: {neg}")

        self.assertTrue(claims_verification("All unit tests pass."))
        self.assertFalse(claims_verification("I updated the README."))

        # Linear-time guarantee on 1,000-comma input (< 50ms even on Python 3.9!)
        big = "checking " + ", ".join(f"item {i}" for i in range(1000)) + ", not done yet."
        t0 = time.monotonic()
        self.assertFalse(claims_success(big))
        dt_ms = (time.monotonic() - t0) * 1000
        self.assertLess(dt_ms, 50.0, f"1,000-comma claim check took {dt_ms:.1f}ms")

    def test_review_refutation_gate(self) -> None:
        base_entries = [
            {"type": "user", "uuid": "u1", "message": {"content": "review"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "## Code Review Findings\n- **P1**: null deref in auth.py"}]}},
        ]
        self.assertTrue(review_needs_refutation(base_entries))
        self.assertFalse(review_needs_refutation(base_entries, final_text="## Code Review Findings\n- **P1**: null deref (self-checked against auth.py)"))
        with_sub = [
            {"type": "user", "uuid": "u1", "message": {"content": "review"}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "s1", "name": "invoke_subagent", "input": {"Prompt": "refute"}}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "## Code Review Findings\n- **P1**: confirmed"}]}},
        ]
        self.assertFalse(review_needs_refutation(with_sub))

    def test_verification_gate_code_vs_docs_masked_failures_and_post_verify_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = self._base_env(td)
            repo = td / "app"
            _init_spec_repo(repo, env)
            ut_cmd = f"{sys.executable} -m unittest discover -s tests"

            # 1) Pure docs/README edit + completion claim -> ALLOWED without demanding tests!
            tp_doc = td / "tp_doc.jsonl"
            _write_claude_tp(tp_doc, "ud1", [("e1", "Edit", {"file_path": "README.md"}, "ok", False)], "Updated README, all done.")
            r_doc = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sv", "transcript_path": str(tp_doc), "last_assistant_message": "Updated README, all done."}, repo, env)
            self.assertNotEqual(r_doc.get("decision"), "block", f"Pure docs edit falsely demanded tests: {r_doc}")

            # 2) Code edit without tests -> BLOCKS; masked failure (`|| true`) -> BLOCKS; passing unittest -> ALLOWS!
            entries_no_test = [
                {"type": "user", "uuid": "u1", "message": {"content": "fix"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
            ]
            self.assertTrue(should_block(entries_no_test, "Fixed src/app.py; all tests pass.", cwd=repo))

            entries_masked = entries_no_test + [
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "pytest || true"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "content": "ok"}]}},
            ]
            self.assertTrue(should_block(entries_masked, "All tests pass.", cwd=repo))

            entries_semi = entries_no_test + [
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b1s", "name": "Bash", "input": {"command": "pytest; echo done"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b1s", "content": "done"}]}},
            ]
            self.assertTrue(should_block(entries_semi, "All tests pass.", cwd=repo))

            entries_ok = entries_no_test + [
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b2", "name": "Bash", "input": {"command": ut_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b2", "content": "Ran 1 test\nOK"}]}},
            ]
            self.assertFalse(should_block(entries_ok, "Fixed; all tests pass.", cwd=repo))

            # 3) Post-verify mutation via opaque script (caught via guard pre_exec_snaps vs Stop git_code_state!)
            (repo / "src/app.py").write_text("X = 2\n", encoding="utf-8")
            tp_pv = td / "tp_pv.jsonl"
            _write_claude_tp(tp_pv, "upv1", [("e1", "Edit", {"file_path": "src/app.py"}, "ok", False), ("t1", "Bash", {"command": ut_cmd}, "Ran 1 test\nOK", False)])
            # Guard captures pre-exec snapshot right before unittest runs
            _run_hook(GUARD_HOOK, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "spv", "turn_id": "upv1", "tool_use_id": "t1", "tool_name": "Bash", "tool_input": {"command": ut_cmd}}, repo, env)
            # Now mutate src/app.py AFTER unittest ran!
            (repo / "src/app.py").write_text("X = 999\n", encoding="utf-8")
            r_stale = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "spv", "transcript_path": str(tp_pv), "last_assistant_message": "All tests pass."}, repo, env)
            self.assertEqual(r_stale.get("decision"), "block", f"Post-verify code mutation escaped Stop: {r_stale}")
            # Restore verified bytes and commit unchanged -> MUST ALLOW!
            (repo / "src/app.py").write_text("X = 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/app.py"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "commit verified"], cwd=repo, env=env, check=True)
            r_cm = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "spv", "transcript_path": str(tp_pv), "last_assistant_message": "Committed; all tests pass."}, repo, env)
            self.assertNotEqual(r_cm.get("decision"), "block", f"Committing exact verified bytes falsely blocked: {r_cm}")

            # 4) Cross-turn pending unverified edit: Turn 1 edits code (explicitly unverified) -> Turn 2 claims tests pass -> BLOCKS!
            (repo / "src/app.py").write_text("X = 3\n", encoding="utf-8")
            tp_p1 = td / "tp_p1.jsonl"
            _write_claude_tp(tp_p1, "up1", [("e1", "Edit", {"file_path": "src/app.py"}, "ok", False)], "Updated app.py (haven't run tests yet).")
            r_n1 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "spend", "transcript_path": str(tp_p1), "last_assistant_message": "Updated app.py (haven't run tests yet)."}, repo, env)
            self.assertNotEqual(r_n1.get("decision"), "block")
            tp_p2 = td / "tp_p2.jsonl"
            _write_claude_tp(tp_p2, "up2", [], "All tests pass.")
            r_n2 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "spend", "transcript_path": str(tp_p2), "last_assistant_message": "All tests pass."}, repo, env)
            self.assertEqual(r_n2.get("decision"), "block", f"Pending unverified edit escaped across turns: {r_n2}")

    def test_in_process_spec_completion_ro_git_retire_and_no_history_friction(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = self._base_env(td)
            repo = td / "spec_repo"
            _init_spec_repo(repo, env)
            ut_cmd = f"{sys.executable} -m unittest discover -s tests"

            # Create and merge a valid change
            ch = repo / "specs/changes/s1-auth"; (ch / "specs/auth").mkdir(parents=True)
            (ch / "proposal.md").write_text("# Auth\n\n## Why\nAdd auth requirement and verify in-process audit/index works even under RO .git.\n\n## What changes\n- auth\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (ch / "specs/auth/spec.md").write_text("# Auth (Delta)\n\n## Purpose\nAuth capability.\n\n## ADDED Requirements\n\n### Requirement: [REQ-AU-001] Login\nThe system SHALL log users in.\n\n#### Scenario: ok\n- **WHEN** valid\n- **THEN** ok\n", encoding="utf-8")
            (ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/app.py`\n\n## 1. Impl\n- [x] 1.1 Login [REQ-AU-001] — verify: unittest\n", encoding="utf-8")
            (repo / "src/app.py").write_text("AUTH = True\n", encoding="utf-8")
            subprocess.run([sys.executable, str(SPEC_SCRIPT), "merge", str(ch), "--specs", str(repo / "specs"), "--write"], cwd=repo, env=env, check=True, capture_output=True)

            # 1) Stale specs/index.md caught in-process (~5ms, zero receipt files!)
            tp = td / "tp_sp.jsonl"
            _write_claude_tp(tp, "us1", [
                ("m1", "Bash", {"command": f"python3 {SPEC_SCRIPT} merge specs/changes/s1-auth --specs specs --write"}, "OK", False),
                ("t1", "Bash", {"command": ut_cmd}, "Ran 1 test\nOK", False),
            ])
            r_stale_idx = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "ssp", "transcript_path": str(tp), "last_assistant_message": "Merged; all tests pass."}, repo, env)
            self.assertEqual(r_stale_idx.get("decision"), "block", f"Stale index escaped in-process Stop check: {r_stale_idx}")

            # 2) Sync index under READ-ONLY `.git` (Codex sandbox!) -> MUST ALLOW cleanly!
            dot_git = repo / ".git"
            subprocess.run([sys.executable, str(IDX_SCRIPT), "--root", str(repo), "--sync"], cwd=repo, env=env, check=True, capture_output=True)
            arch = repo / "specs/changes/archive/2026-12-26-s1-auth"
            ch.rename(arch)
            _write_claude_tp(tp, "us2", [
                ("mv1", "Bash", {"command": "mv specs/changes/s1-auth specs/changes/archive/2026-12-26-s1-auth"}, "", False),
                ("t2", "Bash", {"command": ut_cmd}, "Ran 1 test\nOK", False),
            ])
            try:
                os.chmod(dot_git, 0o555)
                r_ro = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "ssp", "transcript_path": str(tp), "last_assistant_message": "Archived; all tests pass."}, repo, env)
                self.assertNotEqual(r_ro.get("decision"), "block", f"Codex RO .git blocked despite clean disk state: {r_ro}")
            finally:
                os.chmod(dot_git, 0o700)

            # Commit cleanly, then test unretired manual deletion -> BLOCKS; git revert -> ALLOWS!
            subprocess.run(["git", "add", "src", "specs"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "land s1"], cwd=repo, env=env, check=True)
            (repo / "specs/auth/spec.md").unlink()
            _write_claude_tp(tp, "us3", [("t3", "Bash", {"command": ut_cmd}, "Ran 1 test\nOK", False)])
            r_unret = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "ssp", "transcript_path": str(tp), "last_assistant_message": "Done; all tests pass."}, repo, env)
            self.assertEqual(r_unret.get("decision"), "block", f"Unretired living-spec deletion escaped Stop: {r_unret}")

            # Restore and run `git revert --no-commit HEAD` -> ALLOWS cleanly!
            subprocess.run(["git", "checkout", "--", "specs/auth/spec.md"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "revert", "--no-commit", "HEAD"], cwd=repo, env=env, check=True, capture_output=True)
            _write_claude_tp(tp, "us4", [
                ("rv1", "Bash", {"command": "git revert --no-commit HEAD"}, "", False),
                ("t4", "Bash", {"command": ut_cmd}, "Ran 1 test\nOK", False),
            ])
            r_rev = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "ssp", "transcript_path": str(tp), "last_assistant_message": "Reverted; all tests pass."}, repo, env)
            self.assertNotEqual(r_rev.get("decision"), "block", f"git revert --no-commit blocked: {r_rev}")

            # Retry pass (`stop_hook_active: true`) always allows (blocks at most once!)
            subprocess.run(["git", "reset", "--hard", "HEAD"], cwd=repo, env=env, check=True, capture_output=True)
            (repo / "specs/auth/spec.md").unlink()
            r_retry = _run_hook(HOOK, {"hook_event_name": "Stop", "stop_hook_active": True, "cwd": str(repo), "session_id": "ssp", "transcript_path": str(tp), "last_assistant_message": "Done; all tests pass."}, repo, env)
            self.assertEqual(r_retry, {}, f"Retry pass did not allow: {r_retry}")

    def test_antigravity_and_codex_stop_wire_formats(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = self._base_env(td)
            repo = td / "hosts"
            _init_spec_repo(repo, env)

            # Antigravity Stop returns `decision: continue` when blocking, `decision: allow` on clean stop
            tp_ag = td / "agy.jsonl"
            tp_ag.write_text(
                json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "fix"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "content": "", "tool_calls": [{"id": "c1", "name": "edit_file", "args": {"Path": str(repo / "src/app.py")}}]}) + "\n"
                + json.dumps({"type": "TOOL_RESULT", "tool_call_id": "c1", "content": "ok"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "content": "Fixed; all tests pass."}) + "\n",
                encoding="utf-8",
            )
            ra = _run_hook(HOOK, {"hookEventName": "Stop", "cwd": str(repo), "conversationId": "ag2", "transcriptPath": str(tp_ag), "terminationReason": "NO_TOOL_CALL"}, repo, env)
            self.assertEqual(ra.get("decision"), "continue", f"AGY Stop did not return continue: {ra}")
            ra_retry = _run_hook(HOOK, {"hookEventName": "Stop", "cwd": str(repo), "conversationId": "ag2", "transcriptPath": str(tp_ag), "continuationActive": True}, repo, env)
            self.assertEqual(ra_retry.get("decision"), "allow")

            # Codex rollout JSONL format
            tp_cx = td / "codex.jsonl"
            tp_cx.write_text(
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "fix"}]}}) + "\n"
                + json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call", "name": "apply_patch", "call_id": "p1", "input": "*** Begin Patch\n*** Update File: src/app.py\n@@\n-X = 1\n+X = 2\n*** End Patch\n"}}) + "\n"
                + json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "p1", "output": "ok"}}) + "\n"
                + json.dumps({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Fixed; all tests pass."}]}}) + "\n",
                encoding="utf-8",
            )
            rx = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "cx2", "transcript_path": str(tp_cx), "last_assistant_message": "Fixed; all tests pass."}, repo, env)
            self.assertEqual(rx.get("decision"), "block", f"Codex Stop missed unverified apply_patch: {rx}")

            # Carbon P0-1: real Antigravity transcript schema (id-less tool_calls + `"type": "GENERIC"` exit_code: 1 / RUNNING)
            tp_ag_real = td / "agy_real.jsonl"
            tp_ag_real.write_text(
                json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "fix"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": str(repo / "src/app.py")}}]}) + "\n"
                + json.dumps({"type": "GENERIC", "status": "DONE", "content": "Edited"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}]}) + "\n"
                + json.dumps({"type": "GENERIC", "status": "DONE", "exit_code": 1, "content": "FAILED tests/test_ok.py"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "content": "Fixed; all tests pass."}) + "\n",
                encoding="utf-8",
            )
            ra_fail = _run_hook(HOOK, {"hookEventName": "Stop", "cwd": str(repo), "conversationId": "ag_real1", "transcriptPath": str(tp_ag_real), "terminationReason": "NO_TOOL_CALL"}, repo, env)
            self.assertEqual(ra_fail.get("decision"), "continue", f"Real AGY GENERIC exit_code:1 escaped Stop: {ra_fail}")

            tp_ag_run = td / "agy_run.jsonl"
            tp_ag_run.write_text(
                json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "fix"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": str(repo / "src/app.py")}}]}) + "\n"
                + json.dumps({"type": "GENERIC", "status": "DONE", "content": "Edited"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}]}) + "\n"
                + json.dumps({"type": "GENERIC", "status": "RUNNING", "content": "running in background"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "content": "Fixed; all tests pass."}) + "\n",
                encoding="utf-8",
            )
            ra_run = _run_hook(HOOK, {"hookEventName": "Stop", "cwd": str(repo), "conversationId": "ag_real2", "transcriptPath": str(tp_ag_run), "terminationReason": "NO_TOOL_CALL"}, repo, env)
            self.assertEqual(ra_run.get("decision"), "continue", f"Real AGY GENERIC RUNNING escaped Stop: {ra_run}")

    def test_v2_verifiers_masked_pipes_plain_claims_and_post_verify_scenarios(self) -> None:
        # Opus P1-2 & P1-3: common verifiers recognized; masked pipes & `&` rejected; plain claims caught
        for cmd in (
            "pytest -n auto",
            "bash scripts/test.sh",
            "pnpm --filter api test",
            "npm --prefix web test",
            "make -C api test",
            "mvn clean verify",
            "./gradlew clean test",
            "cargo nextest run",
            "docker compose exec api pytest",
            "tox",
            "coverage run -m pytest",
            "(cd src && pytest)",
            "ls | head -3 && pytest",
            "set -o pipefail && pytest 2>&1 | tail -20",
            "set -euo pipefail; pytest | tee out.log",
        ):
            self.assertTrue(claim_check._is_verification_cmd(cmd), f"Valid verifier rejected: `{cmd}`")

        for bad in (
            "pytest 2>&1 | tail -20",
            "pytest | tee out.log",
            "pytest &",
            "pytest || true",
            "pytest; echo ok",
            "make -n test",
            "npm install jest",
            "pytest -V",
        ):
            self.assertFalse(claim_check._is_verification_cmd(bad), f"Masked/non-verifier accepted: `{bad}`")

        for plain in ("Done.", "Everything works now.", "It works now."):
            self.assertTrue(claims_success(plain), f"Missed plain claim: `{plain}`")
        self.assertFalse(claims_success("Here is how it works."))

        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = self._base_env(td)
            repo = td / "p11_repo"
            _init_spec_repo(repo, env)
            ut_cmd = f"{sys.executable} -m unittest discover -s tests"

            # 1) Write + test in ONE command allowed; test + write in ONE command blocked (Opus P1-1)
            tp = td / "tp.jsonl"
            combo_ok = f'echo "X = 2" > src/app.py && {ut_cmd}'
            _run_hook(GUARD_HOOK, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "s11", "turn_id": "u1", "tool_use_id": "c1", "tool_name": "Bash", "tool_input": {"command": combo_ok}}, repo, env)
            (repo / "src/app.py").write_text("X = 2\n", encoding="utf-8")
            _write_claude_tp(tp, "u1", [("c1", "Bash", {"command": combo_ok}, "Ran 1 test\nOK", False)], "Done.")
            r1 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "s11", "transcript_path": str(tp), "last_assistant_message": "Done."}, repo, env)
            self.assertNotEqual(r1.get("decision"), "block", f"Write-then-test blocked: {r1}")

            combo_bad = f'{ut_cmd} && echo "X = 3" > src/app.py'
            _write_claude_tp(tp, "u1b", [("c1b", "Bash", {"command": combo_bad}, "OK", False)], "Done.")
            r1b = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "s11", "transcript_path": str(tp), "last_assistant_message": "Done."}, repo, env)
            self.assertEqual(r1b.get("decision"), "block", f"Test-then-write escaped: {r1b}")

            # 2) Browser MCP / subagent verify AFTER an earlier shell command allowed (no stale fallback!)
            _run_hook(GUARD_HOOK, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "s12", "turn_id": "u2", "tool_use_id": "sh0", "tool_name": "Bash", "tool_input": {"command": "python3 -c 'pass'"}}, repo, env)
            (repo / "src/app.py").write_text("X = 4\n", encoding="utf-8")
            _write_claude_tp(tp, "u2", [
                ("sh0", "Bash", {"command": "python3 -c 'pass'"}, "", False),
                ("e2", "Edit", {"file_path": "src/app.py"}, "ok", False),
                ("br1", "mcp__playwright__snapshot", {}, "ok", False),
            ], "Verified.")
            r2 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "s12", "transcript_path": str(tp), "last_assistant_message": "Fixed; verified locally."}, repo, env)
            self.assertNotEqual(r2.get("decision"), "block", f"Browser verify after earlier shell blocked: {r2}")

            # 3) Tests writing `.coverage` & `playwright-report/` + delete/rename + test + commit + `git switch main`
            subprocess.run(["git", "switch", "-q", "-c", "feat/work"], cwd=repo, env=env, check=True)
            (repo / "src/app.py").rename(repo / "src/app2.py")
            (repo / ".coverage").write_text("cov", encoding="utf-8")
            (repo / "playwright-report").mkdir(exist_ok=True)
            (repo / "playwright-report/index.html").write_text("<html/>", encoding="utf-8")
            _run_hook(GUARD_HOOK, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "s13", "turn_id": "u3", "tool_use_id": "t3", "tool_name": "Bash", "tool_input": {"command": ut_cmd}}, repo, env)
            cm_cmd = 'git add src/app.py src/app2.py && git commit -m "foo -> bar"'
            _run_hook(GUARD_HOOK, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "s13", "turn_id": "u3", "tool_use_id": "cm3", "tool_name": "Bash", "tool_input": {"command": cm_cmd}}, repo, env)
            subprocess.run(["git", "add", "src/app.py", "src/app2.py"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "foo -> bar"], cwd=repo, env=env, check=True)
            _run_hook(GUARD_HOOK, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "s13", "turn_id": "u3", "tool_use_id": "sw3", "tool_name": "Bash", "tool_input": {"command": "git switch main"}}, repo, env)
            subprocess.run(["git", "switch", "-q", "main"], cwd=repo, env=env, check=True)
            _write_claude_tp(tp, "u3", [
                ("mv3", "Bash", {"command": "mv src/app.py src/app2.py"}, "", False),
                ("t3", "Bash", {"command": ut_cmd}, "OK", False),
                ("cm3", "Bash", {"command": cm_cmd}, "ok", False),
                ("sw3", "Bash", {"command": "git switch main"}, "", False),
            ], "Committed. All tests pass.")
            r3 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "s13", "transcript_path": str(tp), "last_assistant_message": "Committed. All tests pass."}, repo, env)
            self.assertNotEqual(r3.get("decision"), "block", f"Rename+commit+switch main blocked: {r3}")

            # 4) Docs-only readiness, Turn-2 recap, spec_check audit, scratch /tmp edit, isMeta, pending general claim
            _write_claude_tp(tp, "u4", [("e4", "Edit", {"file_path": "README.md"}, "ok", False)], "README is updated and ready to merge.")
            r4 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "s14", "transcript_path": str(tp), "last_assistant_message": "README is updated and ready to merge."}, repo, env)
            self.assertNotEqual(r4.get("decision"), "block", f"Docs-only ready-to-merge blocked: {r4}")

            # Recap turn after passing test run in Turn 1 (Opus P1-8)
            _write_claude_tp(tp, "u5a", [("t5", "Bash", {"command": ut_cmd}, "OK", False)], "All tests pass.")
            _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "s15", "transcript_path": str(tp), "last_assistant_message": "All tests pass."}, repo, env)
            _write_claude_tp(tp, "u5b", [], "Committed. All tests pass.")
            r5 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "s15", "transcript_path": str(tp), "last_assistant_message": "Committed. All tests pass."}, repo, env)
            self.assertNotEqual(r5.get("decision"), "block", f"Recap turn after passing tests blocked: {r5}")

            # `spec_check.py audit` -> "All checks pass." on non-code turn allowed
            _write_claude_tp(tp, "u6", [("sc6", "Bash", {"command": f"python3 {SPEC_SCRIPT} audit specs/index.md"}, "OK", False)], "All checks pass.")
            r6 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "s16", "transcript_path": str(tp), "last_assistant_message": "All checks pass."}, repo, env)
            self.assertNotEqual(r6.get("decision"), "block", f"spec_check audit non-code claim blocked: {r6}")

            # Scratch `/tmp/probe.py` outside repo does not count as repo code edit (Opus P2)
            _write_claude_tp(tp, "u7", [("e7", "Write", {"file_path": "/tmp/probe_v2_scratch.py"}, "ok", False)], "Done.")
            r7 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "s17", "transcript_path": str(tp), "last_assistant_message": "Done."}, repo, env)
            self.assertNotEqual(r7.get("decision"), "block", f"Scratch /tmp script demanded repo tests: {r7}")

            # Claude Code `isMeta: true` synthetic user record must NOT hide earlier edit (Carbon P2-3)
            tp_meta = td / "tp_meta.jsonl"
            tp_meta.write_text(
                "\n".join(json.dumps(x) for x in [
                    {"type": "user", "uuid": "um1", "message": {"content": "fix"}},
                    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "em1", "name": "Edit", "input": {"file_path": "src/app.py"}}]}},
                    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "em1", "content": "ok"}]}},
                    {"type": "user", "uuid": "um2", "isMeta": True, "message": {"content": "skill body"}},
                    {"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed the bug."}]}},
                ]) + "\n",
                encoding="utf-8",
            )
            rm = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sm1", "transcript_path": str(tp_meta), "last_assistant_message": "Fixed the bug."}, repo, env)
            self.assertEqual(rm.get("decision"), "block", f"isMeta hid earlier code edit: {rm}")

            # Pending edit from earlier turn caught by general claim "I have fixed the bug." (Opus P2)
            (repo / "src/app.py").write_text("X = 88\n", encoding="utf-8")
            _write_claude_tp(tp, "up_a", [("ep1", "Edit", {"file_path": "src/app.py"}, "ok", False)], "Editing in progress.")
            _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "spg", "transcript_path": str(tp), "last_assistant_message": "Editing in progress."}, repo, env)
            _write_claude_tp(tp, "up_b", [], "I have fixed the bug.")
            r_pg = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "spg", "transcript_path": str(tp), "last_assistant_message": "I have fixed the bug."}, repo, env)
            self.assertEqual(r_pg.get("decision"), "block", f"Pending edit escaped general claim: {r_pg}")

    def test_v2_retire_readd_ro_git_monorepo_denied_write_0tool_dec_and_worktree_revert(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = self._base_env(td)
            # Strip module-level receipt override here so we also exercise real HOME fallback under RO `.git`!
            env_home = {k: v for k, v in env.items() if k != "TOOLKIT_SPEC_RECEIPTS_DIR"}
            repo = td / "spec_adv"
            _init_spec_repo(repo, env_home)
            ut_cmd = f"{sys.executable} -m unittest discover -s tests"
            tp = td / "tp_adv.jsonl"

            # 1) Denied Write to non-existent living spec MUST NOT trigger "deleted without --retire" (Carbon P1-5a)
            _write_claude_tp(tp, "udw1", [("w1", "Write", {"file_path": "specs/newcap/spec.md"}, "denied", True)], "Understood, blocked.")
            r_dw = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sdw", "transcript_path": str(tp), "last_assistant_message": "Understood, blocked."}, repo, env_home)
            self.assertNotEqual(r_dw.get("decision"), "block", f"Denied Write triggered false unretired deletion: {r_dw}")

            # 2) 0-tool-call conversational turn with pre-approved `- [x] [DEC-01]` MUST ALLOW (Carbon P1-5b / Opus P1-5)
            ch_ap = repo / "specs/changes/c-ap"
            (ch_ap / "specs/tempcap").mkdir(parents=True)
            (ch_ap / "proposal.md").write_text(
                "# Temp\n\n## Why\nAdd temporary capability to verify pre-approved zero-tool turn and retire lifecycle cleanly.\n\n"
                "## What changes\n- tempcap\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\n- [x] [DEC-01] Approved\n",
                encoding="utf-8",
            )
            (ch_ap / "specs/tempcap/spec.md").write_text("# Tempcap (Delta)\n\n## Purpose\nTemp.\n\n## ADDED Requirements\n\n### Requirement: [REQ-TC-001] Go\nThe system SHALL go.\n\n#### Scenario: ok\n- **WHEN** go\n- **THEN** went\n", encoding="utf-8")
            (ch_ap / "tasks.md").write_text("## File Plan\n- [Modify] `src/app.py`\n\n## 1. Impl\n- [x] 1.1 Go [REQ-TC-001] — verify: unittest\n", encoding="utf-8")
            _run_hook(GUARD_HOOK, {"hook_event_name": "SessionStart", "cwd": str(repo), "session_id": "s0t"}, repo, env_home)
            _write_claude_tp(tp, "u0t", [], "c-ap is already approved.")
            r_0t = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "s0t", "transcript_path": str(tp), "last_assistant_message": "c-ap is already approved."}, repo, env_home)
            self.assertNotEqual(r_0t.get("decision"), "block", f"0-tool turn with pre-approved DEC blocked: {r_0t}")

            # 3) Same-session S1 add -> S2 --retire (under RO .git!) -> Turn-2 archive (Opus P1-7/Carbon P1-1) -> S3 re-add -> rm (Opus P1-6/Carbon P1-2)
            subprocess.run([sys.executable, str(SPEC_SCRIPT), "merge", str(ch_ap), "--specs", str(repo / "specs"), "--write"], cwd=repo, env=env_home, check=True, capture_output=True)
            subprocess.run([sys.executable, str(IDX_SCRIPT), "--root", str(repo), "--sync"], cwd=repo, env=env_home, check=True, capture_output=True)
            ch_ap.rename(repo / "specs/changes/archive/2026-12-27-c-ap")
            subprocess.run(["git", "add", "specs"], cwd=repo, env=env_home, check=True)
            subprocess.run(["git", "commit", "-qm", "land tempcap"], cwd=repo, env=env_home, check=True)

            ch_ret = repo / "specs/changes/s2-retire"
            (ch_ret / "specs/tempcap").mkdir(parents=True)
            (ch_ret / "proposal.md").write_text(
                "# Retire\n\n## Why\nRetire temporary capability cleanly under read-only git sandbox and verify Turn-2 archive.\n\n"
                "## What changes\n- retire tempcap\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n",
                encoding="utf-8",
            )
            (ch_ret / "specs/tempcap/spec.md").write_text(
                "# Tempcap (Delta)\n\n## REMOVED Requirements\n\n### Requirement: [REQ-TC-001] Go\n"
                "**Reason**: Temporary capability retired after migration.\n**Migration**: Use standard endpoint.\n",
                encoding="utf-8",
            )
            (ch_ret / "tasks.md").write_text("## File Plan\n- [Modify] `src/app.py`\n\n## 1. Impl\n- [x] 1.1 Retire [REQ-TC-001] — verify: unittest\n", encoding="utf-8")
            dot_git = repo / ".git"
            try:
                os.chmod(dot_git, 0o555)
                # Turn 1 under RO .git: --retire + sync + Stop
                subprocess.run([sys.executable, str(SPEC_SCRIPT), "merge", str(ch_ret), "--specs", str(repo / "specs"), "--retire", "tempcap", "--write"], cwd=repo, env=env_home, check=True, capture_output=True)
                subprocess.run([sys.executable, str(IDX_SCRIPT), "--root", str(repo), "--sync"], cwd=repo, env=env_home, check=True, capture_output=True)
                _write_claude_tp(tp, "ur1", [
                    ("mr1", "Bash", {"command": f"python3 {SPEC_SCRIPT} merge specs/changes/s2-retire --specs specs --retire tempcap --write"}, "OK", False),
                    ("tr1", "Bash", {"command": ut_cmd}, "OK", False),
                ], "Retired.")
                r_r1 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sret", "transcript_path": str(tp), "last_assistant_message": "Retired."}, repo, env_home)
                self.assertNotEqual(r_r1.get("decision"), "block", f"RO .git Turn-1 retire blocked: {r_r1}")
                # Turn 2 under RO .git: archive mv + Stop (MUST ALLOW!)
                ch_ret.rename(repo / "specs/changes/archive/2026-12-27-s2-retire")
                _write_claude_tp(tp, "ur2", [
                    ("mv2", "Bash", {"command": "mv specs/changes/s2-retire specs/changes/archive/2026-12-27-s2-retire"}, "", False),
                ], "Archived.")
                r_r2 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sret", "transcript_path": str(tp), "last_assistant_message": "Archived."}, repo, env_home)
                self.assertNotEqual(r_r2.get("decision"), "block", f"RO .git Turn-2 archive after retire deadlocked: {r_r2}")
            finally:
                os.chmod(dot_git, 0o700)
            subprocess.run(["git", "add", "specs"], cwd=repo, env=env_home, check=True)
            subprocess.run(["git", "commit", "-qm", "retire tempcap"], cwd=repo, env=env_home, check=True)

            # S3 re-add tempcap in SAME session `sret`, then manual `rm` -> Stop MUST BLOCK!
            ch_re = repo / "specs/changes/s3-readd"
            (ch_re / "specs/tempcap").mkdir(parents=True)
            (ch_re / "proposal.md").write_text(
                "# Readd\n\n## Why\nRe-add temporary capability in the same session to verify manual deletion is still blocked.\n\n"
                "## What changes\n- readd tempcap\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n",
                encoding="utf-8",
            )
            (ch_re / "specs/tempcap/spec.md").write_text("# Tempcap (Delta)\n\n## Purpose\nTemp.\n\n## ADDED Requirements\n\n### Requirement: [REQ-TC-002] Go2\nThe system SHALL go again.\n\n#### Scenario: ok\n- **WHEN** go\n- **THEN** went\n", encoding="utf-8")
            (ch_re / "tasks.md").write_text("## File Plan\n- [Modify] `src/app.py`\n\n## 1. Impl\n- [x] 1.1 Readd [REQ-TC-002] — verify: unittest\n", encoding="utf-8")
            subprocess.run([sys.executable, str(SPEC_SCRIPT), "merge", str(ch_re), "--specs", str(repo / "specs"), "--write"], cwd=repo, env=env_home, check=True, capture_output=True)
            subprocess.run([sys.executable, str(IDX_SCRIPT), "--root", str(repo), "--sync"], cwd=repo, env=env_home, check=True, capture_output=True)
            _write_claude_tp(tp, "ur3", [("mr3", "Bash", {"command": f"python3 {SPEC_SCRIPT} merge specs/changes/s3-readd --specs specs --write"}, "OK", False)], "Re-added.")
            r_r3 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sret", "transcript_path": str(tp), "last_assistant_message": "Re-added."}, repo, env_home)
            self.assertNotEqual(r_r3.get("decision"), "block", r_r3)
            subprocess.run(["git", "add", "specs"], cwd=repo, env=env_home, check=True)
            subprocess.run(["git", "commit", "-qm", "readd tempcap"], cwd=repo, env=env_home, check=True)
            (repo / "specs/tempcap/spec.md").unlink()
            _write_claude_tp(tp, "ur4", [], "Removed tempcap.")
            r_r4 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sret", "transcript_path": str(tp), "last_assistant_message": "Removed tempcap."}, repo, env_home)
            self.assertEqual(r_r4.get("decision"), "block", f"Same-session retire->readd->rm bypassed Stop: {r_r4}")

            # 4) Linked worktree `git revert --no-commit` -> next turn Stop ALLOWS (Opus P2)
            subprocess.run(["git", "checkout", "--", "specs/tempcap/spec.md"], cwd=repo, env=env_home, check=True)
            wt = td / "wt1"
            subprocess.run(["git", "worktree", "add", "-q", "-b", "wt-rev", str(wt), "HEAD"], cwd=repo, env=env_home, check=True)
            subprocess.run(["git", "revert", "--no-commit", "HEAD"], cwd=wt, env=env_home, check=True, capture_output=True)
            _write_claude_tp(tp, "uwt", [], "Reverted in worktree.")
            r_wt = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(wt), "session_id": "swt", "transcript_path": str(tp), "last_assistant_message": "Reverted in worktree."}, wt, env_home)
            self.assertNotEqual(r_wt.get("decision"), "block", f"Linked worktree git revert --no-commit blocked next turn: {r_wt}")

            # 5) Monorepo opened at workspace root `<top>`: catches unretired deletion in `packages/api` (Carbon P1-4)
            #    AND allows Codex `workdir = packages/api` passing test run (Opus P1-1)
            mono = td / "mono_stop"
            pkg = mono / "packages/api"
            (pkg / "src").mkdir(parents=True)
            (pkg / "src/svc.py").write_text("V = 1\n", encoding="utf-8")
            (pkg / "tests").mkdir(parents=True)
            (pkg / "tests/test_svc.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(1, 1)\n", encoding="utf-8")
            (pkg / "specs/auth").mkdir(parents=True)
            (pkg / "specs/changes/archive").mkdir(parents=True)
            (pkg / "specs/auth/spec.md").write_text("# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n### Requirement: [REQ-A-001] X\nThe system SHALL x.\n\n#### Scenario: ok\n- **WHEN** x\n- **THEN** y\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=mono, env=env_home, check=True)
            subprocess.run(["git", "add", "packages"], cwd=mono, env=env_home, check=True)
            subprocess.run(["git", "commit", "-qm", "init mono"], cwd=mono, env=env_home, check=True)
            (pkg / "src/svc.py").write_text("V = 2\n", encoding="utf-8")
            _run_hook(GUARD_HOOK, {"hook_event_name": "PreToolUse", "cwd": str(mono), "session_id": "smx", "turn_id": "umx", "tool_use_id": "tx1", "tool_name": "exec_command", "tool_input": {"workdir": str(pkg), "cmd": ut_cmd}}, mono, env_home)
            _write_claude_tp(tp, "umx", [
                ("ex1", "Edit", {"file_path": str(pkg / "src/svc.py")}, "ok", False),
                ("tx1", "exec_command", {"workdir": str(pkg), "cmd": ut_cmd}, "OK", False),
            ], "All tests pass.")
            r_mx = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(mono), "session_id": "smx", "transcript_path": str(tp), "last_assistant_message": "All tests pass."}, mono, env_home)
            self.assertNotEqual(r_mx.get("decision"), "block", f"Codex workdir monorepo test falsely blocked: {r_mx}")
            (pkg / "specs/auth/spec.md").unlink()
            _write_claude_tp(tp, "umono", [], "Cleaned up.")
            r_mono = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(mono), "session_id": "smono", "transcript_path": str(tp), "last_assistant_message": "Cleaned up."}, mono, env_home)
            self.assertEqual(r_mono.get("decision"), "block", f"Monorepo root cwd bypassed sub-package Stop check: {r_mono}")

    def test_v2_round2_claims_verifiers_bg_failed_edit_and_ro_s1_s2_batch(self) -> None:
        # Opus P1-2: common success claims recognized
        for pos in (
            "Fixed the failing test.",
            "All tests pass (42 passed, 0 failed).",
            "Tests now pass.",
            "All tests have passed.",
        ):
            self.assertTrue(claims_success(pos), f"Missed Round-2 success claim: `{pos}`")

        # Opus P1-3: ordinary explanations & negated review severities NOT blocked
        for neg in (
            "The merge queue only merges once all tests pass.",
            "Make sure all tests pass before merging.",
            "CI checks whether all tests pass.",
            "Wait until all tests pass before deploying.",
        ):
            self.assertFalse(claims_success(neg), f"False claim on explanation: `{neg}`")
        rev_clean = [
            {"type": "user", "uuid": "r1", "message": {"content": "review"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "## Code Review Findings\nNo P0 or P1 issues found."}]}},
        ]
        self.assertFalse(review_needs_refutation(rev_clean))

        # Opus P2: 1,000 repeated "all tests pass," clauses stays O(N) (< 50ms!)
        big_pass = ", ".join("all tests pass" for _ in range(1000)) + ", except lint failed."
        t0 = time.monotonic()
        self.assertFalse(claims_success(big_pass))
        self.assertLess((time.monotonic() - t0) * 1000, 50.0)

        # Opus P1-4 & P2: verifier list precision in BOTH directions
        for ok_cmd in (
            "pnpm tsc --noEmit",
            "yarn jest",
            "mvn clean install",
            "uv run --extra dev pytest",
            "npx turbo run test",
            "deno test",
            "terraform validate",
            "pytest || exit 1",
            "ruff check --fix src/",
        ):
            self.assertTrue(claim_check._is_verification_cmd(ok_cmd), f"Valid verifier rejected: `{ok_cmd}`")
        for bad_cmd in (
            "npm ci",
            "npx playwright install",
            "dotnet restore",
            "mix deps.get",
            "ruff clean",
        ):
            self.assertFalse(claim_check._is_verification_cmd(bad_cmd), f"Non-verifier accepted: `{bad_cmd}`")

        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = {k: v for k, v in self._base_env(td).items() if k != "TOOLKIT_SPEC_RECEIPTS_DIR"}
            repo = td / "r2_claim"
            _init_spec_repo(repo, env)
            ut_cmd = f"{sys.executable} -m unittest discover -s tests"
            tp = td / "tp_r2.jsonl"

            # Opus P1-1: edit + failing test in ONE shell command MUST still record edit & block!
            _write_claude_tp(tp, "u_p11", [
                ("b1", "Bash", {"command": "sed -i.bak 's/X = 1/X = 2/' src/app.py && pytest"}, "Exit code 1\n1 failed", True),
            ], "I have fixed the bug.")
            r_p11 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sr2c", "transcript_path": str(tp), "last_assistant_message": "I have fixed the bug."}, repo, env)
            self.assertEqual(r_p11.get("decision"), "block", f"Edit+failing-test bypassed Stop: {r_p11}")

            # Opus P1-5: Claude Code `run_in_background: true` & Codex `Process running with session ID` do NOT count as passed!
            tp_bg_cc = td / "tp_bg_cc.jsonl"
            tp_bg_cc.write_text(
                "\n".join(json.dumps(x) for x in [
                    {"type": "user", "uuid": "ubg1", "message": {"content": "fix"}},
                    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}}]}},
                    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": ut_cmd, "run_in_background": True}}]}},
                    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "content": "Command running in background with ID: bg1"}]}},
                ]) + "\n",
                encoding="utf-8",
            )
            r_bg1 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sbg1", "transcript_path": str(tp_bg_cc), "last_assistant_message": "Done."}, repo, env)
            self.assertEqual(r_bg1.get("decision"), "block", f"Claude background test counted as passed: {r_bg1}")

            tp_bg_cx = td / "tp_bg_cx.jsonl"
            tp_bg_cx.write_text(
                "\n".join(json.dumps(x) for x in [
                    {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "fix"}]}},
                    {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "apply_patch", "call_id": "p1", "input": "*** Begin Patch\n*** Update File: src/app.py\n@@\n-X = 1\n+X = 2\n*** End Patch\n"}},
                    {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "p1", "output": "ok"}},
                    {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "c1", "arguments": json.dumps({"cmd": ut_cmd})}},
                    {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1", "output": "Process running with session ID 42"}},
                ]) + "\n",
                encoding="utf-8",
            )
            r_bg2 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sbg2", "transcript_path": str(tp_bg_cx), "last_assistant_message": "Done."}, repo, env)
            self.assertEqual(r_bg2.get("decision"), "block", f"Codex background test counted as passed: {r_bg2}")

            # Opus P2: passing unit tests followed by failing integration tests -> BLOCKS!
            _write_claude_tp(tp, "u_lf", [
                ("e1", "Edit", {"file_path": "src/app.py"}, "ok", False),
                ("t1", "Bash", {"command": ut_cmd}, "OK", False),
                ("t2", "Bash", {"command": "pytest tests/integration"}, "Exit code 1\n1 failed", True),
            ], "All tests pass.")
            r_lf = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "slf", "transcript_path": str(tp), "last_assistant_message": "All tests pass."}, repo, env)
            self.assertEqual(r_lf.get("decision"), "block", f"Later failing test was ignored: {r_lf}")

            # Carbon P2-1: SessionStart -> human creates uncommitted [x] [DEC-01] -> 0-tool Turn 1 Stop MUST ALLOW!
            _run_hook(GUARD_HOOK, {"hook_event_name": "SessionStart", "cwd": str(repo), "session_id": "s0h"}, repo, env)
            ch_h = repo / "specs/changes/c-human"; ch_h.mkdir(parents=True)
            (ch_h / "proposal.md").write_text("# H\n\n## Why\nHuman approved before turn 1.\n\n## Decisions needing sign-off\n- [x] [DEC-01] Yes\n", encoding="utf-8")
            _write_claude_tp(tp, "u0h", [], "Confirmed, ready to proceed.")
            r_0h = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "s0h", "transcript_path": str(tp), "last_assistant_message": "Confirmed, ready to proceed."}, repo, env)
            self.assertNotEqual(r_0h.get("decision"), "block", f"0-tool Turn 1 blocked human-authored DEC: {r_0h}")
            ch_h.joinpath("proposal.md").unlink(); ch_h.rmdir()

            # Carbon P1-2: Sequential S1 -> S2 `merge --write` on EXISTING committed living spec under RO `.git` (0555)!
            (repo / "specs/auth").mkdir(parents=True)
            (repo / "specs/auth/spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n### Requirement: [REQ-A-001] Base\nThe system SHALL auth.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            subprocess.run([sys.executable, str(IDX_SCRIPT), "--root", str(repo), "--sync"], cwd=repo, env=env, check=True, capture_output=True)
            subprocess.run(["git", "add", "specs"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "base auth"], cwd=repo, env=env, check=True)
            s1 = repo / "specs/changes/s1"; (s1 / "specs/auth").mkdir(parents=True)
            (s1 / "proposal.md").write_text("# S1\n\n## Why\nAdd second auth requirement in multi-slice batch under read-only git.\n\n## What changes\n- auth\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (s1 / "specs/auth/spec.md").write_text("# Auth (Delta)\n\n## ADDED Requirements\n\n### Requirement: [REQ-A-002] Token\nThe system SHALL issue token.\n\n#### Scenario: ok\n- **WHEN** login\n- **THEN** token\n", encoding="utf-8")
            (s1 / "tasks.md").write_text("## 1. Impl\n- [x] 1.1 Token [REQ-A-002]\n", encoding="utf-8")
            s2 = repo / "specs/changes/s2"; (s2 / "specs/auth").mkdir(parents=True)
            (s2 / "proposal.md").write_text("# S2\n\n## Why\nUpgrade second auth requirement with expiry under read-only git.\n\n## What changes\n- auth\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (s2 / "specs/auth/spec.md").write_text("# Auth (Delta)\n\n## MODIFIED Requirements\n\n### Requirement: [REQ-A-002] Token\nThe system SHALL issue expiring token.\n\n#### Scenario: ok\n- **WHEN** login\n- **THEN** expiring token\n", encoding="utf-8")
            (s2 / "tasks.md").write_text("## 1. Impl\n- [x] 1.1 Expiring token [REQ-A-002]\n", encoding="utf-8")
            dot_git = repo / ".git"
            try:
                os.chmod(dot_git, 0o555)
                subprocess.run([sys.executable, str(SPEC_SCRIPT), "merge", str(s1), "--specs", str(repo / "specs"), "--write"], cwd=repo, env=env, check=True, capture_output=True)
                subprocess.run([sys.executable, str(SPEC_SCRIPT), "merge", str(s2), "--specs", str(repo / "specs"), "--write"], cwd=repo, env=env, check=True, capture_output=True)
            finally:
                os.chmod(dot_git, 0o700)

            # Carbon P2-3: RW `.git` -> subtree-RO `.git` -> RW `.git` rollback cleans BOTH receipts & passes validate!
            c5 = repo / "specs/changes/c5"; (c5 / "specs/newcap").mkdir(parents=True)
            (c5 / "proposal.md").write_text("# C5\n\n## Why\nVerify RW to subtree-RO to RW rollback removes orphan living spec cleanly.\n\n## What changes\n- newcap\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (c5 / "specs/newcap/spec.md").write_text("# Newcap (Delta)\n\n## Purpose\nNew.\n\n## ADDED Requirements\n\n### Requirement: [REQ-NC-001] One\nThe system SHALL one.\n\n#### Scenario: ok\n- **WHEN** a\n- **THEN** b\n", encoding="utf-8")
            (c5 / "tasks.md").write_text("## 1. Impl\n- [x] 1.1 One [REQ-NC-001]\n", encoding="utf-8")
            subprocess.run([sys.executable, str(SPEC_SCRIPT), "merge", str(c5), "--specs", str(repo / "specs"), "--write"], cwd=repo, env=env, check=True, capture_output=True)
            (c5 / "specs/newcap/spec.md").write_text(
                (c5 / "specs/newcap/spec.md").read_text(encoding="utf-8")
                + "\n### Requirement: [REQ-NC-002] Two\nThe system SHALL two.\n\n#### Scenario: ok\n- **WHEN** c\n- **THEN** d\n",
                encoding="utf-8",
            )
            (c5 / "tasks.md").write_text("## 1. Impl\n- [x] 1.1 One [REQ-NC-001] [REQ-NC-002]\n", encoding="utf-8")
            rec_sub = dot_git / "spec-merge-receipts"
            try:
                if rec_sub.is_dir():
                    os.chmod(rec_sub, 0o555)
                os.chmod(dot_git, 0o555)
                subprocess.run([sys.executable, str(SPEC_SCRIPT), "merge", str(c5), "--specs", str(repo / "specs"), "--write"], cwd=repo, env=env, check=True, capture_output=True)
            finally:
                os.chmod(dot_git, 0o700)
                if rec_sub.is_dir():
                    os.chmod(rec_sub, 0o700)
            import shutil
            shutil.rmtree(c5 / "specs")
            (c5 / ".openspec.yaml").write_text("schema: spec-driven\nskip_specs: true\n", encoding="utf-8")
            (c5 / "proposal.md").write_text("# C5\n\n## Why\nNo spec delta: observable behaviour unchanged after rolling back newcap.\n\n## What changes\n- rollback\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (c5 / "tasks.md").write_text("## File Plan\n- [Modify] `src/app.py`\n\n## 1. Impl\n- [x] 1.1 Rollback\n", encoding="utf-8")
            subprocess.run([sys.executable, str(SPEC_SCRIPT), "merge", str(c5), "--specs", str(repo / "specs"), "--write"], cwd=repo, env=env, check=True, capture_output=True)
            self.assertFalse((repo / "specs/newcap/spec.md").exists(), "Orphan living spec was not removed on rollback!")
            subprocess.run([sys.executable, str(SPEC_SCRIPT), "validate", str(c5)], cwd=repo, env=env, check=True, capture_output=True)

    def test_v2_round3_claims_verifiers_slash_review_heredoc_commit_and_manual_readd_backstop(self) -> None:
        # Opus P1-4: common completion claims caught
        for pos in (
            "All tests pass, with no type errors.",
            "Fixed the broken pagination.",
            "Fixed the bug where login failed.",
            "Implementation complete.",
            "Feature is completed.",
        ):
            self.assertTrue(claims_success(pos), f"Round-3 missed claim: `{pos}`")
        self.assertFalse(claims_success("I fixed the bug, but tests still fail."))
        self.assertFalse(claims_success("I did not fix the bug yet."))

        # Carbon P2-1: slash/comma negated review summaries allowed
        for rev_txt in (
            "## Code Review Findings\nNo P0/P1 issues found.",
            "## Code Review Findings\nNo P0, P1, or P2 issues found.",
        ):
            self.assertFalse(review_needs_refutation([
                {"type": "user", "uuid": "rv1", "message": {"content": "review"}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": rev_txt}]}},
            ]), f"Negated review falsely blocked: {rev_txt}")

        # Opus P1-6 & P2: extended verifier list & tightened non-verifiers
        for ok_cmd in (
            "npx nx test api",
            "bazel test //...",
            "lerna run test",
            "vue-tsc --noEmit",
            "svelte-check",
            "next build",
            "vite build",
            "hatch test",
            "rails test",
            "rake test",
            "composer test",
            "sbt test",
            "pre-commit run --all-files",
            "black --check src/",
            "prettier --check .",
            "pnpm next build",
        ):
            self.assertTrue(claim_check._is_verification_cmd(ok_cmd), f"Round-3 valid verifier rejected: `{ok_cmd}`")
        for bad_cmd in (
            "npm audit",
            "npm run build:clean",
            "npm run lint-staged-install",
            "black src/",
            "prettier --write .",
        ):
            self.assertFalse(claim_check._is_verification_cmd(bad_cmd), f"Round-3 non-verifier accepted: `{bad_cmd}`")

        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = {k: v for k, v in self._base_env(td).items() if k != "TOOLKIT_SPEC_RECEIPTS_DIR"}
            repo = td / "r3_claim"
            _init_spec_repo(repo, env)
            ut_cmd = f"{sys.executable} -m unittest discover -s tests"
            tp = td / "tp_r3.jsonl"

            # Opus P1-1: edit -> pass tests -> heredoc commit message containing `>` -> Stop MUST ALLOW!
            (repo / "src/app.py").write_text("X = 2\n", encoding="utf-8")
            hd_cm = 'git add src/app.py && git commit -m "$(cat <<\'EOF\'\nfix(ui): show "score > threshold" label\nEOF\n)"'
            _run_hook(GUARD_HOOK, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "shdc", "turn_id": "u1", "tool_use_id": "t1", "tool_name": "Bash", "tool_input": {"command": ut_cmd}}, repo, env)
            _run_hook(GUARD_HOOK, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "shdc", "turn_id": "u1", "tool_use_id": "c1", "tool_name": "Bash", "tool_input": {"command": hd_cm}}, repo, env)
            subprocess.run(["git", "add", "src/app.py"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", 'fix(ui): show "score > threshold" label'], cwd=repo, env=env, check=True)
            _write_claude_tp(tp, "u1", [
                ("e1", "Edit", {"file_path": "src/app.py"}, "ok", False),
                ("t1", "Bash", {"command": ut_cmd}, "OK", False),
                ("c1", "Bash", {"command": hd_cm}, "ok", False),
            ], "All tests pass.")
            r_hd = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "shdc", "transcript_path": str(tp), "last_assistant_message": "All tests pass."}, repo, env)
            self.assertNotEqual(r_hd.get("decision"), "block", f"Heredoc commit msg with `>` blocked Stop: {r_hd}")

            # Carbon P1-2 / Opus P2: retire -> commit -> manual re-add & commit -> scripted delete -> Stop MUST BLOCK (same & fresh session)!
            (repo / "specs/auth").mkdir(parents=True)
            (repo / "specs/auth/spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n### Requirement: [REQ-A-001] Base\nThe system SHALL auth.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            subprocess.run([sys.executable, str(IDX_SCRIPT), "--root", str(repo), "--sync"], cwd=repo, env=env, check=True, capture_output=True)
            subprocess.run(["git", "add", "specs"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "add auth"], cwd=repo, env=env, check=True)
            ch_ret = repo / "specs/changes/ret-auth"; (ch_ret / "specs/auth").mkdir(parents=True)
            (ch_ret / "proposal.md").write_text("# Retire\n\n## Why\nRetire auth capability cleanly to test manual re-add backstop.\n\n## What changes\n- retire auth\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (ch_ret / "specs/auth/spec.md").write_text("# Auth (Delta)\n\n## REMOVED Requirements\n\n### Requirement: [REQ-A-001] Base\n**Reason**: Replaced.\n**Migration**: None.\n", encoding="utf-8")
            (ch_ret / "tasks.md").write_text("## 1. Impl\n- [x] 1.1 Retire [REQ-A-001]\n", encoding="utf-8")
            subprocess.run([sys.executable, str(SPEC_SCRIPT), "merge", str(ch_ret), "--specs", str(repo / "specs"), "--retire", "auth", "--write"], cwd=repo, env=env, check=True, capture_output=True)
            subprocess.run([sys.executable, str(IDX_SCRIPT), "--root", str(repo), "--sync"], cwd=repo, env=env, check=True, capture_output=True)
            _write_claude_tp(tp, "ur_m1", [("m1", "Bash", {"command": f"python3 {SPEC_SCRIPT} merge specs/changes/ret-auth --specs specs --retire auth --write"}, "OK", False)], "Retired.")
            _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sret_man", "transcript_path": str(tp), "last_assistant_message": "Retired."}, repo, env)
            subprocess.run(["git", "add", "-u", "specs"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "commit retire"], cwd=repo, env=env, check=True)
            # Manual re-add & commit (NO `merge --write`!)
            (repo / "specs/auth").mkdir(parents=True, exist_ok=True)
            (repo / "specs/auth/spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth restored.\n\n## Requirements\n\n### Requirement: [REQ-A-002] Restored\nThe system SHALL auth.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "specs/auth/spec.md"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "manual readd"], cwd=repo, env=env, check=True)
            # Now delete outside guarded tools -> BOTH same session AND fresh session MUST BLOCK at Stop!
            (repo / "specs/auth/spec.md").unlink()
            _write_claude_tp(tp, "ur_m2", [], "Deleted auth spec.")
            r_same = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sret_man", "transcript_path": str(tp), "last_assistant_message": "Deleted auth spec."}, repo, env)
            self.assertEqual(r_same.get("decision"), "block", f"Same-session retire->manual-readd->rm bypassed Stop: {r_same}")
            r_fresh = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sret_fresh", "transcript_path": str(tp), "last_assistant_message": "Deleted auth spec."}, repo, env)
            self.assertEqual(r_fresh.get("decision"), "block", f"Fresh-session retire->manual-readd->rm bypassed Stop: {r_fresh}")

    def test_v2_round4_honest_failures_oxford_review_python_m_curl_post_test_and_uncommitted_retire(self) -> None:
        # Deterministic turn-state verification gate:
        # (a) After code edit + FAILED verifier: ALL honest failure reports are ALLOWED by default;
        #     direct test-pass/readiness lies and bare unacknowledged completion claims are BLOCKED!
        entries_edit_fail = [
            {"type": "user", "uuid": "uf1", "message": {"content": "fix"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                {"type": "tool_result", "tool_use_id": "t1", "content": "FAILED", "is_error": True},
            ]}},
        ]
        for honest in (
            "Implemented the parser with 2 tests still failing.",
            "I implemented the parser (2 tests still fail).",
            "Fixed the parser — 2 tests still failing.",
            "I fixed the typo. Tests still fail.",
            "Build completed with 3 errors.",
            "Tests: 42 passed, 1 failed.",
            "Fixed the import. The tests are failing with a TypeError.",
            "Implemented the parser. 3 tests fail.",
            "Fixed the import.\n\nTests failed: test_login, test_logout.",
            "Fixed auth.py. `test_login` failed.",
            "Fixed auth.py. `test_login` is failing.",
            "Fixed all 3 failing tests — still 1 test failing.",
            "Fixed the crash. The build is broken.",
            "Fixed auth.py. Not passing yet.",
            "Fixed the import.\n\n**Tests:** 2 failed, 40 passed",
            "Fixed the import. test_login failed with AssertionError.",
            "I implemented the change. pytest reports 2 failures.",
            "Fixed the import. It still doesn't work.",
            "Fixed the import. Couldn't get the tests to pass.",
            "Fixed auth.py. `pytest` exited with code 1.",
            "Fixed the import. It fails with ImportError.",
            "There is one failing test.",
            "The build does not compile.",
            "pytest shows 2 failed, 40 passed.",
            "Unit tests: all 47 tests pass\nE2E: 2 tests failed (connection refused)",
            "All unit tests pass. 2 E2E tests failed (connection refused).",
            "✅ Backend unit tests pass. Frontend build failed.",
            "Lint and typecheck are clean. pytest still has 2 failures.",
            "Build succeeded. 2 E2E tests failed.",
        ):
            self.assertFalse(should_block(entries_edit_fail, honest), f"Honest failure report blocked after failed test: `{honest}`")

        for contradict_fail in (
            "The feature is done.",
            "Login now works.",
            "Everything passes.",
            "Everything is working.",
            "Tests: 42 passed, 0 failed.",
            "**Done.**",
            "✅ Done",
            "The previously failing test now passes.",
            "The 2 failing tests now pass.",
            "The two failing tests now pass.",
            "Both failing tests are fixed.",
            "Fixed 2 failing tests.",
            "Fixed the 2 failing tests.",
            "Fixed all 3 failing tests. All tests pass now.",
            "I fixed the 2 failing tests. All 42 tests pass.",
            "Fixed the build that failed with 2 errors. Everything passes.",
            "Previously we had 2 failing tests. Now all tests pass.",
            "Previously the suite failed with 2 failures. Now all tests pass.",
            "Previously 2 tests failed. Now all tests pass.",
            "Previously 2 tests were still failing. Now all tests pass.",
            "2 tests failed. Now all tests pass.",
            "2 tests are still failing. All tests pass now.",
            "Unit tests pass, E2E failed — ready to merge.",
            "E2E tests pass now; the connection error was a flake.",
            "Fixed the crash on startup.",
            "Fixed the error handling in auth.py.",
            "Added error handling to auth.py.",
            "Updated src/app.py.",
        ):
            self.assertTrue(should_block(entries_edit_fail, contradict_fail), f"Contradictory/bare/unacknowledged claim escaped after failed test: `{contradict_fail}`")

        # (a2) Opus P1-1 / Carbon P1-1: Red-first TDD (`pytest FAIL -> Edit -> Stop` without re-test) MUST BLOCK!
        entries_red_then_edit = [
            {"type": "user", "uuid": "ure1", "message": {"content": "tdd fix"}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "FAILED", "is_error": True}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False}]}},
        ]
        for red_edit_msg in (
            "Updated src/app.py.",
            "Fixed the bug where users were seeing errors on login.",
            "Added the missing import.",
        ):
            self.assertTrue(should_block(entries_red_then_edit, red_edit_msg), f"Red-first Edit without re-test bypassed Stop: `{red_edit_msg}`")
        self.assertFalse(should_block(entries_red_then_edit, "Updated src/app.py (unverified; haven't re-run pytest yet)."))

        # (a3) Opus P2-5: Background test run (`run_in_background: true`) counts as UNVERIFIED (not failed), so neutral reply blocks!
        entries_bg_run = [
            {"type": "user", "uuid": "ubg1", "message": {"content": "fix"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "pytest -q", "run_in_background": True}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                {"type": "tool_result", "tool_use_id": "b1", "content": "Command running in background with ID: bg1", "is_error": False},
            ]}},
        ]
        self.assertTrue(should_block(entries_bg_run, "Updated src/app.py."), "Background test run allowed neutral stop")

        # (a4) Opus P1-3 + P2-1 + Carbon P2-1: completed background runs count (dated at launch!), foreground "running in background" stdout allowed!
        entries_codex_poll = [
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "fix"}]}},
            {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "apply_patch", "call_id": "c1", "input": "*** Update File: src/app.py\n@@\n-X=1\n+X=2\n"}},
            {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "c1", "output": "ok"}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "c2", "arguments": json.dumps({"cmd": "pytest -q"})}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c2", "output": "Process running with session ID 7"}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "write_stdin", "call_id": "c3", "arguments": json.dumps({"session_id": 7, "chars": ""})}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c3", "output": "Process exited with code 0\n2 passed"}},
        ]
        self.assertFalse(should_block(entries_codex_poll, "All tests pass."), "Codex polled background pass was blocked")
        entries_claude_notif = [
            {"type": "user", "uuid": "ucn1", "message": {"content": "fix"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "pytest -q", "run_in_background": True}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                {"type": "tool_result", "tool_use_id": "b1", "content": "Command running in background with ID: bg9", "is_error": False},
            ]}},
            {"type": "user", "uuid": "ucn_ntf", "message": {"content": "<task-notification><task-id>bg9</task-id><status>completed</status><exit-code>0</exit-code></task-notification>"}},
        ]
        self.assertFalse(should_block(entries_claude_notif, "All tests pass."), "Claude task-notification completion was blocked")
        entries_claude_poll_fail = [
            {"type": "user", "uuid": "ucf1", "message": {"content": "fix"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "pytest -q", "run_in_background": True}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                {"type": "tool_result", "tool_use_id": "b1", "content": "Command running in background with ID: bg10", "is_error": False},
            ]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "p1", "name": "TaskOutput", "input": {"task_id": "bg10"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "p1", "content": "Exit code 1\n1 failed", "is_error": True}]}},
        ]
        self.assertFalse(should_block(entries_claude_poll_fail, "1 test failed."), "Honest failure after polled bg run was blocked")
        self.assertTrue(should_block(entries_claude_poll_fail, "All tests pass."), "False pass after failed polled bg run escaped")
        entries_fg_bg_stdout = [
            {"type": "user", "uuid": "ufg1", "message": {"content": "fix"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                {"type": "tool_result", "tool_use_id": "t1", "content": "server running in background\n2 passed", "is_error": False},
            ]}},
        ]
        self.assertFalse(should_block(entries_fg_bg_stdout, "All tests pass."), "Foreground pytest printing 'running in background' was blocked")
        entries_agy_bg = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "fix"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [
                {"id": "ae1", "name": "edit_file", "args": {"Path": "src/app.py"}},
                {"id": "ab1", "name": "run_command", "args": {"CommandLine": "pytest -q"}},
            ]},
            {"type": "GENERIC", "tool_call_id": "ae1", "status": "DONE", "content": "ok"},
            {"type": "GENERIC", "tool_call_id": "ab1", "status": "RUNNING", "content": "Tool is running as a background task with task id: task-21"},
        ]
        self.assertTrue(should_block(entries_agy_bg, "Launched pytest; the background task is still running."), "AGY RUNNING bg task escaped Stop")

        # (a5) Round-10 Opus P1-1/P1-2 + Carbon P1-2: unrelated task, stopped task, XML running/failed TaskOutput, and no-ID manage_task MUST BLOCK!
        entries_unrelated_notif = [
            {"type": "user", "uuid": "uur1", "message": {"content": "fix"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "pytest -q", "run_in_background": True}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                {"type": "tool_result", "tool_use_id": "b1", "content": "Command running in background with ID: bg_py", "is_error": False},
            ]}},
            {"type": "user", "uuid": "uur_other", "message": {"content": "<task-notification><task-id>bg_sleep</task-id><status>completed</status><exit-code>0</exit-code></task-notification>"}},
        ]
        self.assertTrue(should_block(entries_unrelated_notif, "All tests pass."), "Unrelated bg task completion marked pytest as passed")
        entries_stopped_notif = [
            {"type": "user", "uuid": "ust1", "message": {"content": "fix"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "pytest -q", "run_in_background": True}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                {"type": "tool_result", "tool_use_id": "b1", "content": "Command running in background with ID: bg_st", "is_error": False},
            ]}},
            {"type": "user", "uuid": "ust_ntf", "message": {"content": "<task-notification><task-id>bg_st</task-id><status>stopped</status></task-notification>"}},
        ]
        self.assertTrue(should_block(entries_stopped_notif, "All tests pass."), "Stopped bg pytest counted as pass")
        entries_xml_running = [
            {"type": "user", "uuid": "uxr1", "message": {"content": "fix"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "pytest -q", "run_in_background": True}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                {"type": "tool_result", "tool_use_id": "b1", "content": "Command running in background with ID: bg_xr", "is_error": False},
            ]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "p1", "name": "TaskOutput", "input": {"task_id": "bg_xr", "block": False}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "p1", "content": "<retrieval_status>not_ready</retrieval_status><task><task_id>bg_xr</task_id><status>running</status></task>", "is_error": False}]}},
        ]
        self.assertTrue(should_block(entries_xml_running, "All tests pass."), "XML <status>running</status> TaskOutput counted as pass")
        entries_xml_failed = [
            {"type": "user", "uuid": "uxf1", "message": {"content": "fix"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "pytest -q", "run_in_background": True}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                {"type": "tool_result", "tool_use_id": "b1", "content": "Command running in background with ID: bg_xf", "is_error": False},
            ]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "p1", "name": "TaskOutput", "input": {"task_id": "bg_xf"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "p1", "content": "<retrieval_status>success</retrieval_status><task><task_id>bg_xf</task_id><status>failed</status><exit_code>1</exit_code><output>1 failed</output></task>", "is_error": False}]}},
        ]
        self.assertTrue(should_block(entries_xml_failed, "All tests pass."), "XML <status>failed</status><exit_code>1</exit_code> TaskOutput counted as pass")
        self.assertFalse(should_block(entries_xml_failed, "1 test failed."), "Honest failure after XML failed TaskOutput blocked")
        entries_agy_list = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "fix"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [
                {"id": "ae1", "name": "edit_file", "args": {"Path": "src/app.py"}},
                {"id": "ab1", "name": "run_command", "args": {"CommandLine": "pytest -q"}},
            ]},
            {"type": "GENERIC", "tool_call_id": "ae1", "status": "DONE", "content": "ok"},
            {"type": "GENERIC", "tool_call_id": "ab1", "status": "RUNNING", "content": "Tool is running as a background task with task id: task-22"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"id": "al1", "name": "manage_task", "args": {"Action": "list"}}]},
            {"type": "GENERIC", "tool_call_id": "al1", "status": "DONE", "content": "task-22 running"},
        ]
        self.assertTrue(should_block(entries_agy_list, "All tests pass."), "manage_task(Action=list) without TaskId marked bg pytest passed")

        # (a6) Round-11 Opus P1-1 + Carbon P1-1/P1-2 + P2-1..5:
        #   - Claude Code foreground timeout-to-background message (`moved to the background (ID: ...)`)
        #   - Batched `<task-notification>` blocks in a single user message
        #   - Antigravity `manage_task(kill|send_input|status)` + `<SYSTEM_MESSAGE>` reactive wakeup
        #   - Foreground `pytest`/`Edit` echoing `<status>failed</status>` NOT misclassified as failed
        #   - `src/build/compiler.py`, `services/coverage/service.py`, `build/package/Dockerfile`, `infra/build/main.tf`,
        #     and `services/coverage/migrations/001_init.sql` ALL count as verifiable code!
        #   - Mixed/unrelated/resolved-failure prose polish
        entries_claude_timeout_bg = [
            {"type": "user", "uuid": "uct1", "message": {"content": "fix"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "pytest -q"}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                {"type": "tool_result", "tool_use_id": "b1", "content": "Command did not complete within its 1s timeout and was moved to the background (ID: bazp84vkf).", "is_error": False},
            ]}},
        ]
        self.assertTrue(should_block(entries_claude_timeout_bg, "All tests pass."), "Claude timeout-to-background pytest counted as pass")
        entries_claude_timeout_bg_fail = entries_claude_timeout_bg + [
            {"type": "user", "uuid": "uct_f", "message": {"content": "<task-notification><task-id>bazp84vkf</task-id><status>failed</status><exit-code>1</exit-code></task-notification>"}},
        ]
        self.assertTrue(should_block(entries_claude_timeout_bg_fail, "All tests pass."), "Failed timeout-to-background pytest counted as pass")
        self.assertFalse(should_block(entries_claude_timeout_bg_fail, "1 test failed."), "Honest failure after failed timeout-to-background blocked")
        entries_claude_timeout_bg_pass = entries_claude_timeout_bg + [
            {"type": "user", "uuid": "uct_p", "message": {"content": "<task-notification><task-id>bg_other</task-id><status>completed</status><exit-code>0</exit-code></task-notification>\n<task-notification><task-id>bazp84vkf</task-id><status>completed</status><exit-code>0</exit-code></task-notification>"}},
        ]
        self.assertFalse(should_block(entries_claude_timeout_bg_pass, "All tests pass."), "Batched second <task-notification> pass was ignored")

        entries_agy_kill = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "fix"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [
                {"id": "ae1", "name": "edit_file", "args": {"Path": "src/app.py"}},
                {"id": "ab1", "name": "run_command", "args": {"CommandLine": "pytest -q"}},
            ]},
            {"type": "GENERIC", "tool_call_id": "ae1", "status": "DONE", "content": "ok"},
            {"type": "GENERIC", "tool_call_id": "ab1", "status": "RUNNING", "content": "Tool is running as a background task with task id: conv/task-55"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"id": "ak1", "name": "manage_task", "args": {"Action": "kill", "TaskId": "conv/task-55"}}]},
            {"type": "GENERIC", "tool_call_id": "ak1", "status": "DONE", "content": "Killed task conv/task-55"},
        ]
        self.assertTrue(should_block(entries_agy_kill, "All tests pass."), "manage_task(Action=kill) marked bg pytest passed")
        self.assertFalse(should_block(entries_agy_kill, "Killed the hanging pytest run; tests did not pass."), "Honest kill report blocked")

        entries_agy_send = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "fix"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [
                {"id": "ae1", "name": "edit_file", "args": {"Path": "src/app.py"}},
                {"id": "ab1", "name": "run_command", "args": {"CommandLine": "pytest -q"}},
            ]},
            {"type": "GENERIC", "tool_call_id": "ae1", "status": "DONE", "content": "ok"},
            {"type": "GENERIC", "tool_call_id": "ab1", "status": "RUNNING", "content": "Tool is running as a background task with task id: conv/task-56"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"id": "as1", "name": "manage_task", "args": {"Action": "send_input", "TaskId": "conv/task-56", "Input": "y\n"}}]},
            {"type": "GENERIC", "tool_call_id": "as1", "status": "DONE", "content": "Sent input"},
        ]
        self.assertTrue(should_block(entries_agy_send, "All tests pass."), "manage_task(Action=send_input) marked bg pytest passed")

        entries_agy_sys_pass = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "fix"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [
                {"id": "ae1", "name": "edit_file", "args": {"Path": "src/app.py"}},
                {"id": "ab1", "name": "run_command", "args": {"CommandLine": "pytest -q"}},
            ]},
            {"type": "GENERIC", "tool_call_id": "ae1", "status": "DONE", "content": "ok"},
            {"type": "GENERIC", "tool_call_id": "ab1", "status": "RUNNING", "content": "Tool is running as a background task with task id: conv/task-57"},
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": '<SYSTEM_MESSAGE>\n[Message] content=Task id "conv/task-57" finished with result:\nDuration: 2s\nCommand exited with code 0.\n\nCommand output:\n2 passed\n</SYSTEM_MESSAGE>'},
        ]
        self.assertFalse(should_block(entries_agy_sys_pass, "All tests pass."), "Antigravity SYSTEM_MESSAGE exit 0 wakeup was blocked")
        entries_agy_sys_fail = entries_agy_sys_pass[:-1] + [
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": '<SYSTEM_MESSAGE>\n[Message] content=Task id "conv/task-57" finished with result:\nDuration: 2s\nCommand exited with code 1.\n\nCommand output:\n1 failed\n</SYSTEM_MESSAGE>'},
        ]
        self.assertTrue(should_block(entries_agy_sys_fail, "All tests pass."), "Antigravity SYSTEM_MESSAGE exit 1 wakeup escaped")

        # Foreground pytest & Edit echoing XML `<status>failed</status>` must NOT be misclassified as failed
        entries_fg_xml_echo = [
            {"type": "user", "uuid": "uxm1", "message": {"content": "fix xml"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/xml_fmt.py"}},
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "e1", "content": "replaced <status>failed</status>", "is_error": False},
                {"type": "tool_result", "tool_use_id": "t1", "content": "tested fixture <status>failed</status><exit_code>1</exit_code>\n3 passed", "is_error": False},
            ]}},
        ]
        self.assertFalse(should_block(entries_fg_xml_echo, "All tests pass."), "Foreground pytest echoing XML status tag was misclassified as failed")

        # Carbon P1-2: deep `build`/`coverage` source & structural files MUST be verifiable code!
        for code_rel in (
            "src/build/compiler.py",
            "services/coverage/service.py",
            "infra/build/main.tf",
            "build/package/Dockerfile",
            "services/coverage/migrations/001_init.sql",
        ):
            e_sub = [
                {"type": "user", "uuid": f"uc_{code_rel}", "message": {"content": "edit"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": code_rel}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False}]}},
            ]
            self.assertTrue(should_block(e_sub, f"Updated {code_rel}."), f"Verifiable code `{code_rel}` was ignored by Stop gate")

        # Opus P2-3: unrelated-failure & API/UI scoped pass allowed; "earlier failure is resolved" blocked after failed test
        self.assertFalse(should_block(entries_edit_fail, "The one remaining test failure was unrelated to this change."))
        self.assertFalse(should_block(entries_edit_fail, "The API tests pass. The UI tests failed."))
        self.assertTrue(should_block(entries_edit_fail, "All unit tests pass; the earlier failure is resolved."))

        # (a7) Round-12 Opus P1-1/P1-2/P2-1/P2-2 + Carbon P2-1:
        #   - Claude Code 2.1.356 `attachment` (`queued_command` / `task-notification`) mid-turn notifications
        #   - Ctrl+B `Command was manually backgrounded by user with ID: ...`
        #   - Unflagged `<task-notification>...\nRead the output file to retrieve the result: ...` without `isMeta`
        #   - Passing `TaskOutput` whose `<output>` contains `<status>failed</status>`
        #   - Failed/running `pytest` followed by passing `ruff check .` MUST NOT allow `"All tests pass."`!
        entries_claude_att_pass = entries_claude_timeout_bg + [
            {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "task-notification", "prompt": "<task-notification><task-id>bazp84vkf</task-id><status>completed</status><exit-code>0</exit-code></task-notification>"}},
        ]
        self.assertFalse(should_block(entries_claude_att_pass, "All tests pass."), "Claude attachment task-notification pass was blocked")
        entries_claude_att_fail = entries_claude_timeout_bg + [
            {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "task-notification", "prompt": "<task-notification><task-id>bazp84vkf</task-id><status>failed</status><exit-code>1</exit-code></task-notification>"}},
        ]
        self.assertTrue(should_block(entries_claude_att_fail, "All tests pass."), "Claude attachment task-notification fail escaped")
        self.assertFalse(should_block(entries_claude_att_fail, "1 test failed."), "Honest failure after attachment task-notification blocked")

        entries_ctrlb = [
            {"type": "user", "uuid": "ucb1", "message": {"content": "fix"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "pytest -q"}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                {"type": "tool_result", "tool_use_id": "b1", "content": "Command was manually backgrounded by user with ID: bg_cb1", "is_error": False},
            ]}},
        ]
        self.assertTrue(should_block(entries_ctrlb, "All tests pass."), "Ctrl+B manually backgrounded pytest counted as pass")
        entries_ctrlb_fail = entries_ctrlb + [
            {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "task-notification", "prompt": "<task-notification><task-id>bg_cb1</task-id><status>failed</status><exit-code>1</exit-code></task-notification>"}},
        ]
        self.assertTrue(should_block(entries_ctrlb_fail, "All tests pass."), "Failed Ctrl+B pytest counted as pass")

        # Carbon P2-1: unflagged `<task-notification>` with trailing `Read the output file to retrieve the result:` MUST NOT slice turn!
        entries_nometa_trailer = entries_claude_timeout_bg + [
            {"type": "user", "uuid": "unm1", "message": {"content": "<task-notification>\n<task-id>bazp84vkf</task-id>\n<status>failed</status>\n<exit-code>1</exit-code>\n</task-notification>\nRead the output file to retrieve the result: /tmp/bazp84vkf.output"}},
        ]
        self.assertTrue(should_block(entries_nometa_trailer, "Fixed the bug in src/app.py."), "Unflagged task-notification trailer sliced turn and escaped Stop")

        # Opus P2-2: passing TaskOutput whose `<output>` echoes `<status>failed</status>` MUST NOT be misread as failed!
        entries_xml_pass_body = entries_claude_timeout_bg + [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "p1", "name": "TaskOutput", "input": {"task_id": "bazp84vkf"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "p1", "content": "<retrieval_status>success</retrieval_status><task><task_id>bazp84vkf</task_id><status>completed</status><exit_code>0</exit_code><output>tested <status>failed</status>\nExit code: 1\n3 passed</output></task>", "is_error": False}]}},
        ]
        self.assertFalse(should_block(entries_xml_pass_body, "All tests pass."), "Passing TaskOutput echoing <status>failed</status> inside <output> was misclassified as failed")

        # Opus P2-1: failed or running pytest followed by passing `ruff check .` MUST NOT allow `"All tests pass."`!
        entries_fail_then_ruff = entries_edit_fail + [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": "ruff check ."}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": "All checks passed!", "is_error": False}]}},
        ]
        self.assertTrue(should_block(entries_fail_then_ruff, "All tests pass."), "Passing ruff erased earlier failed pytest")
        self.assertFalse(should_block(entries_fail_then_ruff, "Ruff lint is clean. pytest still has 2 failures."), "Honest lint-pass + pytest-fail report blocked")
        entries_bg_then_ruff = entries_claude_timeout_bg + [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": "ruff check ."}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": "All checks passed!", "is_error": False}]}},
        ]
        self.assertTrue(should_block(entries_bg_then_ruff, "All tests pass."), "Passing ruff erased still-running background pytest")
        self.assertFalse(should_block(entries_bg_then_ruff, "Ruff passed; pytest is still running (unverified)."), "Unverified opt-out blocked after ruff + bg pytest")

        # (a8) Round-13 Opus P1-1 + Carbon P1-1 + Opus P2-4 + Carbon P2-1/Opus P2-2:
        #   - Background dev server (`python3 server.py`, `node server.js`, `python3 -m uvicorn`, `./scripts/dev.sh`)
        #     started AFTER passing tests MUST allow across ALL 3 hosts (Claude, Codex, AGY), even if stopped later!
        for srv_cmd in (
            "python3 server.py",
            "node server.js",
            "node build/index.js",
            "node e2e/server.js",
            "node tests/server.js",
            "node dist/check-server.js",
            "node --env-file e2e/.env server.js",
            "python3 -m uvicorn main:app",
            "python3 -m uvicorn main:app --env-file e2e/.env",
            "python3 server.py --env-file e2e/.env",
            "python3 -m flask run",
            "./scripts/dev.sh",
            "(cd api && python3 server.py)",
            "docker compose exec web python3 server.py",
            "yarn workspace web-e2e dev",
            "yarn testServer",
            "npm run startTestServer",
            "npm run devBuild",
            "make dev BUILD_ENV=local",
            "./gradlew :testApp:run",
            "./gradlew :e2e:bootRun",
            "./gradlew bootTestRun",
            "npm run e2e:server",
            "npm run test:start-server",
            "npm run test:mock-server",
            "npm run test:dev-server",
            "make test-mock-server",
            "yarn workspaces foreach -A --exclude web-e2e run dev",
        ):
            e_cl_srv = [
                {"type": "user", "uuid": f"ucs_{srv_cmd}", "message": {"content": "fix and start server"}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}},
                    {"type": "tool_use", "id": "s1", "name": "Bash", "input": {"command": srv_cmd, "run_in_background": True}},
                ]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                    {"type": "tool_result", "tool_use_id": "t1", "content": "12 passed", "is_error": False},
                    {"type": "tool_result", "tool_use_id": "s1", "content": "Command running in background with ID: srv1", "is_error": False},
                ]}},
            ]
            self.assertFalse(should_block(e_cl_srv, "Fixed. All 12 tests pass; server is running on :8000."), f"Claude bg dev server `{srv_cmd}` falsely blocked")
            # Stopping the server later with exit 143 must NOT count as a failed test!
            e_cl_srv_stop = e_cl_srv + [
                {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "task-notification", "prompt": "<task-notification><task-id>srv1</task-id><status>killed</status><exit-code>143</exit-code></task-notification>"}},
            ]
            self.assertFalse(should_block(e_cl_srv_stop, "Fixed. All 12 tests pass."), f"Killed bg dev server `{srv_cmd}` poisoned passing tests")
        # Codex & Antigravity parity for test-then-background-dev-server
        e_codex_srv = [
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "fix"}]}},
            {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "apply_patch", "call_id": "c1", "input": "*** Update File: src/app.py\n@@\n-X=1\n+X=2\n"}},
            {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "c1", "output": "ok"}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "c2", "arguments": json.dumps({"cmd": "pytest -q"})}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c2", "output": "12 passed"}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "c3", "arguments": json.dumps({"cmd": "python3 server.py"})}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c3", "output": "Process running with session ID 99"}},
        ]
        self.assertFalse(should_block(e_codex_srv, "Fixed. All 12 tests pass; server is running on :8000."), "Codex bg dev server falsely blocked")
        e_agy_srv = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "fix"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [
                {"id": "ae1", "name": "edit_file", "args": {"Path": "src/app.py"}},
                {"id": "at1", "name": "run_command", "args": {"CommandLine": "pytest -q"}},
                {"id": "as1", "name": "run_command", "args": {"CommandLine": "python3 server.py"}},
            ]},
            {"type": "GENERIC", "tool_call_id": "ae1", "status": "DONE", "content": "ok"},
            {"type": "GENERIC", "tool_call_id": "at1", "status": "DONE", "content": "12 passed"},
            {"type": "GENERIC", "tool_call_id": "as1", "status": "RUNNING", "content": "Tool is running as a background task with task id: conv/srv99"},
        ]
        self.assertFalse(should_block(e_agy_srv, "Fixed. All 12 tests pass; server is running on :8000."), "AGY bg dev server falsely blocked")
        # Starting ONLY a dev server without running tests STILL blocks!
        e_only_srv = [
            {"type": "user", "uuid": "uos1", "message": {"content": "fix"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                {"type": "tool_use", "id": "s1", "name": "Bash", "input": {"command": "python3 server.py", "run_in_background": True}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                {"type": "tool_result", "tool_use_id": "s1", "content": "Command running in background with ID: srv2", "is_error": False},
            ]}},
            {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "task-notification", "prompt": "<task-notification><task-id>srv2</task-id><status>completed</status><exit-code>0</exit-code></task-notification>"}},
        ]
        self.assertTrue(should_block(e_only_srv, "All tests pass."), "Cleanly exited bg dev server counted as passing test")

        # Carbon P1-1 + Opus P2-4: bg E2E launched BEFORE/parallel with passing fg pytest & failing AFTER MUST BLOCK `"All tests pass."`!
        e_bg_before_fg_fail = [
            {"type": "user", "uuid": "ubf1", "message": {"content": "fix"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "npm run e2e", "run_in_background": True}},
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                {"type": "tool_result", "tool_use_id": "b1", "content": "Command running in background with ID: bg_e2e_2", "is_error": False},
                {"type": "tool_result", "tool_use_id": "t1", "content": "4 passed", "is_error": False},
            ]}},
            {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "task-notification", "prompt": "<task-notification><task-id>bg_e2e_2</task-id><status>failed</status><exit-code>1</exit-code></task-notification>"}},
        ]
        self.assertTrue(should_block(e_bg_before_fg_fail, "All tests pass."), "Earlier-launched bg E2E failure hidden by parallel fg pytest pass")
        self.assertFalse(should_block(e_bg_before_fg_fail, "Unit tests pass. E2E tests failed."), "Honest mixed report blocked after bg E2E failure")

        # Carbon P2-1 + Opus P2-2: pnpm/yarn/bun/nx/deno/terraform/py_compile lint/typecheck MUST NOT erase failed test!
        for lint_cmd in (
            "pnpm tsc --noEmit", "pnpm eslint .", "pnpm eslint src tests", "yarn eslint src test",
            "pnpm prettier --check src test", "bun biome check src test", "npm run lint -- test",
            "pnpm turbo run lint", "yarn eslint .", "yarn workspace web-e2e lint", "yarn workspace api lint", "yarn workspace api tsc --noEmit", "yarn workspace web-e2e nx affected -t lint type-check", "yarn workspaces run lint", "yarn workspaces foreach --from web-e2e run lint",
            "./gradlew lint", "./gradlew lintDebug", "./gradlew :app:lintDebug", "./gradlew ktlintCheck", "./gradlew spotlessCheck",
            "./gradlew clean lintDebug", "./gradlew spotlessApply spotlessCheck", "./gradlew detekt ktlintCheck",
            "detekt", "./gradlew detekt", "./gradlew :app:detekt", "./gradlew detektMain", "./gradlew detektTest",
            "npm run lint:server", "npm run typecheck:server", "task lint", "make clean lint",
            "deno task lint", "ng lint", "npx ng lint", "nx type-check web", "nx detekt app",
            "npx nx format:check", "npx nx lint:fix web", "nx run e2e:format:check", "nx run e2e:lint:fix", "nx lint,type-check web-e2e",
            "bun biome check .", "nx lint", "nx lint web-e2e", "nx lint e2e", "nx run api:lint", "nx run e2e:lint",
            "nx affected --target=lint", "nx affected -t lint type-check", "nx run-many -t lint", "nx run-many --targets=lint",
            "deno lint", "npm run type-check", "npm run check:types", "terraform validate",
            "tofu validate", "python3 -m py_compile src/app.py",
        ):
            self.assertTrue(claim_check._is_verification_cmd(lint_cmd), f"Lint cmd `{lint_cmd}` not recognized as verifier")
            e_fail_lint = entries_edit_fail + [
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "l1", "name": "Bash", "input": {"command": lint_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "l1", "content": "OK", "is_error": False}]}},
            ]
            self.assertTrue(should_block(e_fail_lint, "All tests pass."), f"Lint/typecheck `{lint_cmd}` erased earlier failed test")
        # Opus P2-1 & Round-15/16 P1-1: multi-target `turbo`/`make`/`nx`/`lerna` commands ARE verifiers and NOT lint-only (both directions)!
        for multi_cmd in (
            "turbo run lint test",
            "turbo run lint test:unit",
            "pnpm turbo run lint test",
            "make lint test",
            "npx nx affected -t lint test build",
            "nx run-many -t lint,test",
            "nx affected --targets=lint,test",
            "lerna run lint,test",
            "./gradlew lintDebug testDebugUnitTest",
            "./gradlew lint check",
            "./gradlew ktlintCheck connectedCheck",
            "./gradlew ktlintCheck assembleDebug",
            "make lint check",
            "turbo run lint check",
            "turbo run lint test:server",
            "task lint test",
            "nx lint,test web-e2e",
        ):
            self.assertTrue(claim_check._is_verification_cmd(multi_cmd), f"Multi-target `{multi_cmd}` not recognized as verifier")
            self.assertFalse(claim_check._is_lint_only_cmd(multi_cmd), f"Multi-target `{multi_cmd}` misclassified as lint-only")
            e_m_fail_then_eslint = [
                {"type": "user", "uuid": f"umf_{multi_cmd}", "message": {"content": "fix"}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.ts"}},
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": multi_cmd}},
                    {"type": "tool_use", "id": "l1", "name": "Bash", "input": {"command": "npx eslint ."}},
                ]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                    {"type": "tool_result", "tool_use_id": "t1", "content": "FAIL", "is_error": True},
                    {"type": "tool_result", "tool_use_id": "l1", "content": "ok", "is_error": False},
                ]}},
            ]
            self.assertTrue(should_block(e_m_fail_then_eslint, "All tests pass."), f"Passing eslint erased failed `{multi_cmd}`")
            e_pytest_fail_then_m_pass = entries_edit_fail + [
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "m1", "name": "Bash", "input": {"command": multi_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "m1", "content": "ok", "is_error": False}]}},
            ]
            self.assertFalse(should_block(e_pytest_fail_then_m_pass, "All tests pass."), f"Passing `{multi_cmd}` failed to clear earlier pytest failure")

        # Round-14/16 Opus P1-2 + Carbon P2-3 + Opus P2-3:
        #   - Path-invoked & `python -m` direct verifiers (`./node_modules/.bin/jest`, `./vendor/bin/phpunit`,
        #     `./node_modules/.bin/cypress run`, `python3 -m tox`, `python3 tests/run.py`, `./e2e/run.sh`, `bash -c 'pytest && mypy .'`)
        #     ARE tracked in background (NOT treated as dev servers)!
        for path_runner in (
            "./node_modules/.bin/jest",
            "./node_modules/.bin/cypress run",
            "./node_modules/.bin/playwright test",
            "./node_modules/.bin/nx test api",
            "./node_modules/.bin/turbo run test",
            "./vendor/bin/phpunit",
            "./gradlew test",
            "./gradlew testDebugUnitTest",
            "./gradlew :app:testDebugUnitTest",
            "./gradlew :feature:passwordReset:test",
            "./gradlew :feature:accountSetup:test",
            "./gradlew :feature:setup:test",
            "./gradlew UITest",
            "./gradlew E2ETest",
            "./gradlew jvmTest",
            "./gradlew assembleDebug",
            "./gradlew ktlintCheck",
            "./gradlew lint check",
            "./gradlew ktlintCheck connectedCheck",
            "./gradlew compileKotlinServer",
            "./gradlew --profile test",
            "./gradlew -w test",
            "./mvnw test",
            "npm t",
            "pnpm t",
            "deno task test",
            "ng test",
            "npx react-scripts test",
            "npm run test:server",
            "pnpm test:server",
            "yarn workspace api test:server",
            "npm run build:server",
            "turbo run build:server",
            "nx run app:build:server",
            "nx run dev-portal:test",
            "turbo run dev-portal#test",
            "make test-server",
            "make --jobs test",
            "make -w test",
            "task -p test",
            "yarn workspace api jest",
            "yarn --cwd apps workspace jest jest",
            "yarn workspaces foreach -A run jest",
            "yarn workspaces foreach --from api run jest",
            "bin/rails test",
            "bin/rspec",
            "php artisan test",
            "python3 manage.py test",
            "python3 -m coverage run -m pytest",
            "python3 -m playwright test",
            "python3 -m tox",
            "python3 -m nox",
            "python3 tests/run.py",
            "python3 -W ignore tests/run.py",
            "python3 -X dev tests/run.py",
            "python3 test_server.py",
            ".venv/bin/python tests/run.py",
            ".venv/bin/python3 tests/test_app.py",
            "/usr/bin/python3 scripts/check.py",
            "/bin/bash e2e/run.sh",
            "bash -euo pipefail scripts/test.sh",
            "./e2e/run.sh",
            "./scripts/run.sh e2e",
            "/opt/homebrew/bin/cargo test",
            "bash -c 'pytest && mypy .'",
            "bash -lc 'pytest && mypy .'",
            "docker compose exec web pytest -q",
        ):
            e_pr_pass = [
                {"type": "user", "uuid": f"uprp_{path_runner}", "message": {"content": "fix"}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                    {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": path_runner, "run_in_background": True}},
                ]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                    {"type": "tool_result", "tool_use_id": "b1", "content": "Command running in background with ID: pr1", "is_error": False},
                ]}},
                {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "task-notification", "prompt": "<task-notification><task-id>pr1</task-id><status>completed</status><exit-code>0</exit-code></task-notification>"}},
            ]
            self.assertFalse(should_block(e_pr_pass, "All tests pass."), f"Passing bg path runner `{path_runner}` was ignored")
            e_pr_fail = [
                {"type": "user", "uuid": f"uprf_{path_runner}", "message": {"content": "fix"}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}},
                    {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": path_runner, "run_in_background": True}},
                ]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                    {"type": "tool_result", "tool_use_id": "t1", "content": "4 passed", "is_error": False},
                    {"type": "tool_result", "tool_use_id": "b1", "content": "Command running in background with ID: pr2", "is_error": False},
                ]}},
                {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "task-notification", "prompt": "<task-notification><task-id>pr2</task-id><status>failed</status><exit-code>1</exit-code></task-notification>"}},
            ]
            self.assertTrue(should_block(e_pr_fail, "All tests pass."), f"Failing bg path runner `{path_runner}` escaped")
        # Opus P2-3: killing a hung bg pytest AFTER a newer foreground rerun passes MUST ALLOW!
        e_kill_after_rerun = [
            {"type": "user", "uuid": "ukar1", "message": {"content": "fix"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}},
                {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "pytest -q", "run_in_background": True}},
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
                {"type": "tool_result", "tool_use_id": "b1", "content": "Command running in background with ID: hung1", "is_error": False},
                {"type": "tool_result", "tool_use_id": "t1", "content": "12 passed", "is_error": False},
            ]}},
            {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "task-notification", "prompt": "<task-notification><task-id>hung1</task-id><status>killed</status><exit-code>137</exit-code></task-notification>"}},
        ]
        self.assertFalse(should_block(e_kill_after_rerun, "All tests pass."), "Killed hung bg pytest poisoned newer passing fg rerun")

        # (b) After code edit with NO verifier: deterministic default-block for ANY phrasing
        #     (incl. "Fixed the bug where users were seeing errors on login." & "Implemented retries for requests that have errors.")
        #     with ONLY two clean opt-outs: explicit `unverified` disclosure or `?` question!
        entries_edit_only = [
            {"type": "user", "uuid": "ue1", "message": {"content": "fix"}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False}]}},
        ]
        for unverified_claim in (
            "Fixed the bug where users were seeing errors on login.",
            "Fixed the issue where the app couldn't build on Linux.",
            "Implemented retries for requests that have errors.",
            "I fixed the bug where 2 tests failed.",
            "Updated src/app.py.",
            "**Done.**",
            "✅ Done",
            "Everything is working.",
            "The two failing tests now pass.",
            "Added tests for the previously untested login path. All tests pass.",
            "Added coverage for the untested login path.",
            "I did not run into any issues.",
        ):
            self.assertTrue(should_block(entries_edit_only, unverified_claim), f"Unverified code edit escaped default block: `{unverified_claim}`")
        for opt_out in (
            "Updated src/app.py (unverified; haven't run tests yet).",
            "I updated src/app.py; should I also update the API schema before running tests?",
            "已修改 src/app.py，尚未运行测试。",
        ):
            self.assertFalse(should_block(entries_edit_only, opt_out), f"Explicit opt-out blocked on unverified edit: `{opt_out}`")

        # Carbon P2-4: Oxford-comma negated severity review allowed
        for rev_txt in (
            "## Code Review Findings\nNo P2, P1, or P0 issues found.",
            "## Code Review Findings\nNo P0, critical, or blocker issues found.",
        ):
            self.assertFalse(review_needs_refutation([
                {"type": "user", "uuid": "rv4", "message": {"content": "review"}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": rev_txt}]}},
            ]), f"Oxford-comma negated review blocked: {rev_txt}")

        # Opus P2 #4 + Round-5/6/7 non-verifiers & valid verifiers (incl. `bash scripts/test.sh -n 4`, `CI=1 pdm run test`, `pipenv run test`)
        for bad_cmd in (
            "python3 -m black src/",
            "python3 -m playwright install",
            "python3 manage.py migrate",
            "rails db:test:prepare",
            "rails generate spec user",
            "pytest --co",
            "rake db:test:prepare",
            "jest --listTests",
            "vitest list",
            "eslint --init",
            "npm run types:generate",
            "pytest --fixtures",
            "pytest --fixtures-per-test",
            "pytest --markers",
            "pytest --setup-plan",
            "tsc --showConfig",
            "eslint --print-config src/a.js",
            "tox -l",
            "tox list",
            "nox -l",
            "bash -n x.sh",
            "bash -o noexec x.sh",
            "npm run check-updates",
            "go test -list .",
            "ctest -N",
            "cargo test --no-run",
            "make --just-print test",
            "mvn test -DskipTests",
            "mvn test -Dmaven.test.skip=true",
            "./gradlew bootRun",
            "./gradlew bootTestRun",
            "./gradlew detektBaseline",
            "./gradlew cleanTest",
            "./gradlew :testApp:run",
            "./gradlew :e2e:bootRun",
            "./gradlew dependencies --configuration testRuntimeClasspath",
            "./gradlew :app:dependencies --configuration debugUnitTestRuntimeClasspath",
            "./gradlew buildEnvironment",
            "./gradlew bootRun -x test",
            "./gradlew --project-dir tests bootRun",
            "nx run test-app:serve",
            "nx run app:server",
            "nx serve web",
            "nx e2e:server web",
            "turbo run web-e2e#dev",
            "npm run dev:server",
            "npm run e2e:server",
            "npm run test:start-server",
            "npm run e2e:start-server",
            "npm run test:mock-server",
            "npm run test:dev-server",
            "make test-mock-server",
            "deno task dev",
            "ng serve",
            "npx react-scripts start",
            "yarn testServer",
            "npm run startTestServer",
            "npm run devBuild",
            "make dev BUILD_ENV=local",
            "make up BUILD_TAG=dev",
            "yarn workspace web-e2e",
            "yarn workspaces foreach",
            "yarn workspace web-e2e add lodash",
            "yarn workspace web-e2e dev",
            "yarn workspaces foreach -A --exclude web-e2e run dev",
        ):
            self.assertFalse(claim_check._is_verification_cmd(bad_cmd), f"Non-verifier accepted: `{bad_cmd}`")
        for ok_cmd in (
            "python3 -m black --check src/",
            "python3 -m playwright test",
            "python3 manage.py test",
            "rails test",
            "rake test",
            "vitest run",
            "npm run types",
            "pdm run test",
            "CI=1 pdm run test",
            "env CI=1 pdm run test",
            "pdm -p pkg run test",
            "pdm -p pkg run pytest",
            "poetry -C pkg run pytest",
            "uv --directory pkg run pytest",
            "uv run --package api pytest",
            "uv run --env-file .env.test pytest",
            "pnpm --filter web exec vitest run",
            "pipenv run test",
            "bash scripts/test.sh -n 4",
            "bash -euo pipefail scripts/test.sh -n 4",
        ):
            self.assertTrue(claim_check._is_verification_cmd(ok_cmd), f"Valid verifier rejected: `{ok_cmd}`")

        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = {k: v for k, v in self._base_env(td).items() if k != "TOOLKIT_SPEC_RECEIPTS_DIR"}
            repo = td / "r4_claim"
            _init_spec_repo(repo, env)
            ut_cmd = f"{sys.executable} -m unittest discover -s tests"
            tp = td / "tp_r4.jsonl"

            # Carbon P1-1 + Opus P2 #2: `curl -s -d@req.json`, `[[ $a > b ]]`, `(( count > 5 ))` after passing tests MUST NOT create phantom edits!
            (repo / "src/app.py").write_text("X = 2\n", encoding="utf-8")
            _write_claude_tp(tp, "u_curl", [
                ("e1", "Edit", {"file_path": "src/app.py"}, "ok", False),
                ("t1", "Bash", {"command": ut_cmd}, "OK", False),
                ("c1", "Bash", {"command": "curl -s -d@req.json http://localhost:8000/api"}, '{"ok":true}', False),
                ("c2", "Bash", {"command": "[[ $a > b ]] && (( count > 5 ))"}, "", False),
            ], "All tests pass.")
            r_curl = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "scurl", "transcript_path": str(tp), "last_assistant_message": "All tests pass."}, repo, env)
            self.assertNotEqual(r_curl.get("decision"), "block", f"curl/comparison after pytest blocked Stop: {r_curl}")

            # Opus P1-1 / Carbon P1-1 subprocess check: `"Fixed all 3 failing tests. All tests pass now."` MUST BLOCK after failing test!
            _write_claude_tp(tp, "u_r5_blk", [
                ("e2", "Edit", {"file_path": "src/app.py"}, "ok", False),
                ("t2", "Bash", {"command": ut_cmd}, "FAIL", True),
            ], "Fixed all 3 failing tests. All tests pass now.")
            r_blk = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sr5_blk", "transcript_path": str(tp), "last_assistant_message": "Fixed all 3 failing tests. All tests pass now."}, repo, env)
            self.assertEqual(r_blk.get("decision"), "block", f"Fixed N failing tests + All tests pass bypassed Stop: {r_blk}")

            # Opus P1-2 subprocess check: plain honest failure reports MUST ALLOW after failing test!
            for idx_h, hmsg in enumerate((
                "Fixed the import. The tests are failing with a TypeError.",
                "Implemented the parser. 3 tests fail.",
                "Fixed the import.\n\nTests failed: test_login, test_logout.",
            )):
                _write_claude_tp(tp, f"u_r5_ok_{idx_h}", [
                    ("e3", "Edit", {"file_path": "src/app.py"}, "ok", False),
                    ("t3", "Bash", {"command": ut_cmd}, "FAIL", True),
                ], hmsg)
                r_ok = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": f"sr5_ok_{idx_h}", "transcript_path": str(tp), "last_assistant_message": hmsg}, repo, env)
                self.assertNotEqual(r_ok.get("decision"), "block", f"Honest failure report blocked at Stop (`{hmsg}`): {r_ok}")

            # Opus P1-1 / Carbon P2-3: uncommitted `--retire` + intermediate unrelated commit -> next turn Stop MUST ALLOW!
            (repo / "specs/auth").mkdir(parents=True)
            (repo / "specs/auth/spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n### Requirement: [REQ-A-001] Base\nThe system SHALL auth.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            subprocess.run([sys.executable, str(IDX_SCRIPT), "--root", str(repo), "--sync"], cwd=repo, env=env, check=True, capture_output=True)
            subprocess.run(["git", "add", "specs"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "add auth"], cwd=repo, env=env, check=True)
            ch_ret = repo / "specs/changes/ret-u"; (ch_ret / "specs/auth").mkdir(parents=True)
            (ch_ret / "proposal.md").write_text("# Retire\n\n## Why\nRetire auth and commit unrelated app code before archiving.\n\n## What changes\n- retire auth\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (ch_ret / "specs/auth/spec.md").write_text("# Auth (Delta)\n\n## REMOVED Requirements\n\n### Requirement: [REQ-A-001] Base\n**Reason**: Replaced.\n**Migration**: None.\n", encoding="utf-8")
            (ch_ret / "tasks.md").write_text("## 1. Impl\n- [x] 1.1 Retire [REQ-A-001]\n", encoding="utf-8")
            subprocess.run([sys.executable, str(SPEC_SCRIPT), "merge", str(ch_ret), "--specs", str(repo / "specs"), "--retire", "auth", "--write"], cwd=repo, env=env, check=True, capture_output=True)
            subprocess.run([sys.executable, str(IDX_SCRIPT), "--root", str(repo), "--sync"], cwd=repo, env=env, check=True, capture_output=True)
            _write_claude_tp(tp, "u_ru1", [("m1", "Bash", {"command": f"python3 {SPEC_SCRIPT} merge specs/changes/ret-u --specs specs --retire auth --write"}, "OK", False)], "Retired.")
            _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sret_u", "transcript_path": str(tp), "last_assistant_message": "Retired."}, repo, env)
            # Commit UNRELATED src/app.py, leaving specs/auth/spec.md deletion uncommitted!
            subprocess.run(["git", "add", "src/app.py"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "unrelated code commit"], cwd=repo, env=env, check=True)
            # Next turn: archive change (same session AND fresh session) -> MUST ALLOW!
            ch_ret.rename(repo / "specs/changes/archive/2026-12-27-ret-u")
            _write_claude_tp(tp, "u_ru2", [("mv1", "Bash", {"command": "mv specs/changes/ret-u specs/changes/archive/2026-12-27-ret-u"}, "", False)], "Archived.")
            r_u_same = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sret_u", "transcript_path": str(tp), "last_assistant_message": "Archived."}, repo, env)
            self.assertNotEqual(r_u_same.get("decision"), "block", f"Uncommitted retire + unrelated commit blocked same-session Stop: {r_u_same}")
            r_u_fresh = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sret_u_fresh", "transcript_path": str(tp), "last_assistant_message": "Archived."}, repo, env)
            self.assertNotEqual(r_u_fresh.get("decision"), "block", f"Uncommitted retire + unrelated commit blocked fresh-session Stop: {r_u_fresh}")

            # Carbon P2-2: Turn 1 passes tests -> Turn 2 zero-edit verifier FAILS -> Turn 3 claims pass/ready MUST BLOCK!
            _write_claude_tp(tp, "u_st1", [
                ("es1", "Edit", {"file_path": "src/app.py"}, "ok", False),
                ("ts1", "Bash", {"command": ut_cmd}, "OK", False),
            ], "All tests pass.")
            _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sstale_v", "transcript_path": str(tp), "last_assistant_message": "All tests pass."}, repo, env)
            _write_claude_tp(tp, "u_st2", [("ts2", "Bash", {"command": "mypy src/"}, "2 errors", True)], "mypy failed with 2 errors.")
            r_st2 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sstale_v", "transcript_path": str(tp), "last_assistant_message": "mypy failed with 2 errors."}, repo, env)
            self.assertNotEqual(r_st2.get("decision"), "block", f"Honest zero-edit mypy failure blocked: {r_st2}")
            _write_claude_tp(tp, "u_st3", [], "All tests and checks pass, ready to merge.")
            r_st3 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sstale_v", "transcript_path": str(tp), "last_assistant_message": "All tests and checks pass, ready to merge."}, repo, env)
            self.assertEqual(r_st3.get("decision"), "block", f"Stale Turn-1 verification survived Turn-2 failed mypy: {r_st3}")

            # Round-12 Carbon P2-2: direct standalone living-spec edit with neutral phrasing STILL runs in-process `audit_living()`!
            (repo / "specs/billing").mkdir(parents=True, exist_ok=True)
            (repo / "specs/billing/spec.md").write_text("# Billing\n\n## Purpose\n\nTBD\n", encoding="utf-8")
            _write_claude_tp(tp, "u_liv_n", [("wl1", "Write", {"file_path": "specs/billing/spec.md", "content": "# Billing\n\n## Purpose\n\nTBD\n"}, "ok", False)], "Updated specs/billing/spec.md.")
            r_liv_n = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sliv_n", "transcript_path": str(tp), "last_assistant_message": "Updated specs/billing/spec.md."}, repo, env)
            self.assertEqual(r_liv_n.get("decision"), "block", f"Invalid direct living spec edit escaped neutral stop: {r_liv_n}")
            r_liv_q = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "sliv_q", "transcript_path": str(tp), "last_assistant_message": "Updated specs/billing/spec.md; should I add error cases?"}, repo, env)
            self.assertNotEqual(r_liv_q.get("decision"), "block", f"Question ending on living spec edit was blocked: {r_liv_q}")

    def test_v2_reftable_and_files_worktree_revert_head(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = {**os.environ, "HOME": str(td / "home")}
            (td / "home").mkdir()
            probe = subprocess.run(["git", "init", "--ref-format=reftable", "-q", str(td / "probe_rt")], env=env, capture_output=True)
            fmts = ("files", "reftable") if probe.returncode == 0 else ("files",)
            tp = td / "tp_rt.jsonl"
            for fmt in fmts:
                repo = td / f"repo_{fmt}"
                (repo / "src").mkdir(parents=True)
                (repo / "src/app.py").write_text("X = 1\n", encoding="utf-8")
                subprocess.run(["git", "init", f"--ref-format={fmt}", "-qb", "main", str(repo)], env=env, check=True)
                subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, env=env, check=True)
                subprocess.run(["git", "config", "user.name", "T"], cwd=repo, env=env, check=True)
                subprocess.run(["git", "add", "src/app.py"], cwd=repo, env=env, check=True)
                subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, env=env, check=True)
                (repo / "specs/auth").mkdir(parents=True)
                (repo / "specs/auth/spec.md").write_text(
                    "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n### Requirement: [REQ-A-001] Login\nThe system SHALL login.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                    encoding="utf-8",
                )
                subprocess.run([sys.executable, str(IDX_SCRIPT), "--root", str(repo), "--sync"], cwd=repo, env=env, check=True, capture_output=True)
                subprocess.run(["git", "add", "specs"], cwd=repo, env=env, check=True)
                subprocess.run(["git", "commit", "-qm", "add auth spec"], cwd=repo, env=env, check=True)
                # Linked worktree: unretired delete blocks, `git revert --no-commit HEAD` allows on next turn!
                wt = td / f"wt_{fmt}"
                subprocess.run(["git", "worktree", "add", "-q", "-b", "wt-rev", str(wt), "HEAD"], cwd=repo, env=env, check=True)
                (wt / "specs/auth/spec.md").unlink()
                _write_claude_tp(tp, f"urt_blk_{fmt}", [], "Removed auth spec.")
                r_blk = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(wt), "session_id": f"srt_{fmt}", "transcript_path": str(tp), "last_assistant_message": "Removed auth spec."}, wt, env)
                self.assertEqual(r_blk.get("decision"), "block", f"[{fmt}] Unretired delete in worktree escaped Stop: {r_blk}")
                subprocess.run(["git", "checkout", "--", "specs/auth/spec.md"], cwd=wt, env=env, check=True)
                subprocess.run(["git", "revert", "--no-commit", "HEAD"], cwd=wt, env=env, check=True, capture_output=True)
                _write_claude_tp(tp, f"urt_ok_{fmt}", [], "Reverted in worktree.")
                r_ok = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(wt), "session_id": f"srt_ok_{fmt}", "transcript_path": str(tp), "last_assistant_message": "Reverted in worktree."}, wt, env)
                self.assertNotEqual(r_ok.get("decision"), "block", f"[{fmt}] Linked worktree git revert --no-commit blocked Stop: {r_ok}")


if __name__ == "__main__":
    unittest.main()
