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

            # 4) Cross-turn pending unverified edit: Turn 1 edits code (neutral) -> Turn 2 claims tests pass -> BLOCKS!
            (repo / "src/app.py").write_text("X = 3\n", encoding="utf-8")
            tp_p1 = td / "tp_p1.jsonl"
            _write_claude_tp(tp_p1, "up1", [("e1", "Edit", {"file_path": "src/app.py"}, "ok", False)], "Updated app.py; waiting to run tests.")
            r_n1 = _run_hook(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": "spend", "transcript_path": str(tp_p1), "last_assistant_message": "Updated app.py; waiting to run tests."}, repo, env)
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


if __name__ == "__main__":
    unittest.main()
