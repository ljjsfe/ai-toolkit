#!/usr/bin/env python3
"""Tests for claim_check.py (runnable with stdlib unittest or pytest)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from claim_check import claims_success, claims_verification, review_needs_refutation, should_block  # noqa: E402

HOOK = Path(__file__).with_name("claim_check.py")


# ---- Claude Code helpers ----------------------------------------------------------------
def user(text: str) -> dict:
    return {"type": "user", "message": {"content": text}}


def tool_result() -> dict:
    return {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}


def asst(*parts: dict) -> dict:
    return {"type": "assistant", "message": {"content": list(parts)}}


def tool(name: str, inp: dict | None = None) -> dict:
    return {"type": "tool_use", "name": name, "input": inp or {}}


def text(t: str) -> dict:
    return {"type": "text", "text": t}


# ---- Antigravity helpers ----------------------------------------------------------------
def agy_user(content: str, source: str = "USER_EXPLICIT") -> dict:
    return {"type": "USER_INPUT", "source": source, "content": content}


def agy_model(content: str = "", tool_calls: list[dict] | None = None) -> dict:
    return {
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "content": content,
        "tool_calls": tool_calls or [],
    }


def agy_tc(name: str, args: dict | None = None) -> dict:
    return {"name": name, "args": args or {}}


# ---- Codex rollout helpers --------------------------------------------------------------
def codex_user(msg: str) -> dict:
    return {"type": "event_msg", "payload": {"type": "user_message", "message": msg}}


def codex_call(name: str, call_type: str = "function_call") -> dict:
    return {"type": "response_item", "payload": {"type": call_type, "name": name}}


def codex_asst(msg: str) -> dict:
    return {
        "type": "response_item",
        "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": msg}]},
    }


class ClaimCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._iso_tmp = tempfile.TemporaryDirectory()
        cls._saved_env = {k: os.environ.get(k) for k in ("HOME", "TOOLKIT_GUARD_LOG")}
        os.environ["HOME"] = cls._iso_tmp.name
        os.environ["TOOLKIT_GUARD_LOG"] = str(Path(cls._iso_tmp.name) / "guard-warn.log")

    @classmethod
    def tearDownClass(cls) -> None:
        for k, v in cls._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cls._iso_tmp.cleanup()

    def test_blocks_claim_after_edit_without_run(self):
        t = [user("fix it"), asst(tool("Edit")), tool_result(), asst(text("Fixed, all tests pass."))]
        self.assertTrue(should_block(t))

    def test_allows_claim_when_command_ran_after_edit(self):
        t = [
            user("fix it"), asst(tool("Edit")), tool_result(),
            asst(tool("Bash")), tool_result(),
            asst(text("Fixed: pytest shows 12 passed.")),
        ]
        self.assertFalse(should_block(t))

    def test_allows_claim_when_playwright_or_browser_ran_after_edit(self):
        t = [
            user("fix UI"), asst(tool("Edit")), tool_result(),
            asst(tool("mcp__playwright__browser_snapshot")), tool_result(),
            asst(text("Fixed and verified in browser.")),
        ]
        self.assertFalse(should_block(t))

    def test_blocks_when_command_ran_only_before_edit(self):
        t = [
            user("fix it"), asst(tool("Bash")), tool_result(),
            asst(tool("Edit")), tool_result(),
            asst(text("Done.")),
        ]
        self.assertTrue(should_block(t))

    def test_allows_when_no_edit_this_turn(self):
        t = [user("status?"), asst(text("Done reading; here is the summary."))]
        self.assertFalse(should_block(t))

    def test_allows_unverified_wording_without_claim(self):
        t = [
            user("fix it"), asst(tool("Edit")), tool_result(),
            asst(text("I changed the handler; I have not run the tests yet.")),
        ]
        self.assertFalse(should_block(t))

    def test_chinese_claim_is_detected(self):
        for claim in ("已修复，测试通过。", "改好了。", "代码写好了，全部完成。"):
            with self.subTest(claim=claim):
                t = [user("修一下"), asst(tool("Write")), tool_result(), asst(text(claim))]
                self.assertTrue(should_block(t))

    def test_previous_turn_edits_do_not_count(self):
        t = [
            user("a"), asst(tool("Edit")), tool_result(), asst(text("ok")),
            user("b"), asst(text("Done, see above.")),
        ]
        self.assertFalse(should_block(t))

    def test_injected_messages_do_not_reset_the_turn_but_ide_user_prompts_do(self):
        t_injected = [
            user("fix it"), asst(tool("Edit")), tool_result(),
            user("<task-notification>agent finished</task-notification>"),
            {"type": "user", "isMeta": True, "message": {"content": "skill body"}},
            asst(text("Fixed.")),
        ]
        self.assertTrue(should_block(t_injected))

        t_ide_prompt = [
            user("fix it"), asst(tool("Edit")), tool_result(), asst(text("edited")),
            user("<ide_opened_file>foo.ts</ide_opened_file>\nIs this done?"),
            asst(text("Done.")),
        ]
        self.assertFalse(should_block(t_ide_prompt))

    def test_last_assistant_message_overrides_transcript_text(self):
        t = [user("fix it"), asst(tool("Edit")), tool_result(), asst(text("Editing more files now"))]
        self.assertTrue(should_block(t, final_text="All done."))
        self.assertFalse(should_block(t, final_text="I have not run anything yet."))

    def test_done_inside_a_sentence_is_not_a_claim(self):
        t = [
            user("fix it"), asst(tool("Edit")), tool_result(),
            asst(text("Here is what I've done so far; tests not run.")),
        ]
        self.assertFalse(should_block(t))

    def test_adjectival_fixed_is_not_a_claim(self):
        for msg in (
            "I updated the fixed header and fixed-width sidebar; tests not run.",
            "Adjusted the fixed position offset in CSS; please run the app.",
        ):
            with self.subTest(msg=msg):
                self.assertFalse(claims_success(msg))

    def test_edit_and_run_in_same_message_are_ordered(self):
        t = [user("fix it"), asst(tool("Bash"), tool("Edit")), tool_result(), asst(text("Fixed."))]
        self.assertTrue(should_block(t))

    def test_negated_or_conditional_claims_are_not_claims(self):
        for msg in (
            "I have not verified this yet.",
            "Not fixed — the test still fails.",
            "I haven't fixed the flaky test.",
            "The migration is not done.",
            "Let me know if tests pass on your machine.",
            "Once fixed, re-run the suite.",
            "还没完成了一半。",
            "这个 bug 还未修复，测试没有都通过。",
        ):
            with self.subTest(msg=msg):
                self.assertFalse(claims_success(msg))

    def test_unnegated_claims_still_count(self):
        for msg in (
            "The refactor is done.",
            "Done",
            "Deployed.",
            "All tests passed.",
            "Tests now passed.",
            "No regressions, tests pass.",
            "Not the prettiest code, but it's fixed.",
            "I couldn't reproduce it at first; it's fixed now.",
            "问题不大，已修复。",
            "已修复，测试通过。",
        ):
            with self.subTest(msg=msg):
                self.assertTrue(claims_success(msg))

    # ---- Antigravity transcript & CLI tests ---------------------------------------------
    def test_wider_claim_wording(self):
        for claim in ("Done — the fix is in.", "Done, pushed the change.", "The bug is resolved.",
                      "Changes complete.", "Everything works.", "已经修改完毕", "问题已解决"):
            self.assertTrue(claims_success(claim), claim)
        for not_claim in ("This is not resolved yet.", "Once everything works we can ship.",
                          "完成之前还需要跑测试", "It isn't complete."):
            self.assertFalse(claims_success(not_claim), not_claim)

    def test_read_only_command_does_not_count_as_verification(self):
        for cmd in ("ls -la src", "git status && git diff", "cat app.py | grep foo", "sed -n 1,20p x.py"):
            t = [user("fix it"), asst(tool("Edit")), tool_result(),
                 asst(tool("Bash", {"command": cmd})), tool_result(), asst(text("Fixed."))]
            self.assertTrue(should_block(t), cmd)
        t = [user("fix it"), asst(tool("Edit")), tool_result(),
             asst(tool("Bash", {"command": "python -m pytest -q 2>&1 | tail -5"})), tool_result(), asst(text("Fixed."))]
        self.assertFalse(should_block(t))

    def test_shell_edit_counts_as_edit(self):
        for cmd in ("sed -i '' 's/a/b/' app.py", "echo 'x = 1' >> config.py", "printf hi | tee out.txt",
                    "curl -o app.py https://example.com/a", "wget -O app.py https://example.com/a", "git apply fix.patch"):
            t = [user("fix it"), asst(tool("Bash", {"command": cmd})), tool_result(), asst(text("Fixed."))]
            self.assertTrue(should_block(t), cmd)

    def test_shell_edit_followed_by_a_real_run_in_the_same_command(self):
        t = [user("fix it"), asst(tool("Bash", {"command": "sed -i 's/a/b/' app.py && pytest -q"})),
             tool_result(), asst(text("Fixed."))]
        self.assertFalse(should_block(t))
        t = [user("fix it"), asst(tool("Bash", {"command": "pytest -q && sed -i 's/a/b/' app.py"})),
             tool_result(), asst(text("Fixed."))]
        self.assertTrue(should_block(t))

    def test_non_writing_shell_is_not_an_edit(self):
        for cmd in ("python3 - <<'EOF'\nif a > b:\n    print(a)\nEOF", "make test > /dev/null 2>&1",
                    "npm test 2>&1 | tail -3"):
            t = [user("check"), asst(tool("Edit")), tool_result(),
                 asst(tool("Bash", {"command": cmd})), tool_result(), asst(text("Fixed."))]
            self.assertFalse(should_block(t), cmd)

    def test_codex_and_agy_command_arguments_are_read(self):
        codex_ls = {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command",
                                                          "arguments": json.dumps({"cmd": ["bash", "-lc", "ls"]})}}
        self.assertTrue(should_block([codex_user("patch"), codex_call("apply_patch", "custom_tool_call"),
                                      codex_ls, codex_asst("Fixed.")]))
        agy = [agy_user("fix"), agy_model("edit", [agy_tc("edit_file")]),
               agy_model("check", [agy_tc("run_command", {"CommandLine": "git diff"})]), agy_model("Done.")]
        self.assertTrue(should_block(agy))

    def test_review_with_p0_needs_a_subagent_refutation(self):
        report = "Spec conformance: met\nFindings (standards): P1 api.py:40 · token not checked · fix"
        self.assertTrue(review_needs_refutation([user("review this PR"), asst(text(report))]))
        dispatched = [user("review this PR"), asst(tool("Agent", {"prompt": "disprove"})), tool_result(), asst(text(report))]
        self.assertFalse(review_needs_refutation(dispatched))
        self.assertFalse(review_needs_refutation([user("review"), asst(text(report + " (self-checked)"))]))
        low = "Spec conformance: met\nFindings (standards): P2 util.py:3 · naming"
        self.assertFalse(review_needs_refutation([user("review"), asst(text(low))]))
        self.assertFalse(review_needs_refutation([user("explain P0 vs P1"), asst(text("P0 means outage; P1 means bug."))]))
        # Codex and Antigravity transcripts are also gated for P0/P1 refutation
        self.assertTrue(review_needs_refutation([codex_user("review"), codex_asst(report)]))
        self.assertFalse(review_needs_refutation([codex_user("review"), codex_call("spawn_agent"), codex_asst(report)]))
        self.assertTrue(review_needs_refutation([agy_user("review"), agy_model(report)]))
        self.assertFalse(review_needs_refutation([agy_user("review"), agy_model("check", [agy_tc("invoke_subagent")]), agy_model(report)]))
        self.assertFalse(review_needs_refutation([agy_user("review"), agy_model("check", [agy_tc("send_message")]), agy_model(report)]))

    def test_saving_test_output_is_a_run_not_an_edit(self):
        t = [user("fix"), asst(tool("Edit", {"file_path": "app.py"})), tool_result(),
             asst(tool("Bash", {"command": "pytest -q > /tmp/tests.log 2>&1; tail -5 /tmp/tests.log"})),
             tool_result(), asst(text("Fixed; tests passed."))]
        self.assertFalse(should_block(t))
        t2 = [user("fix"), asst(tool("Edit", {"file_path": "app.py"})), tool_result(),
              asst(tool("Bash", {"command": "pytest -q > test-output.log 2>&1"})), tool_result(), asst(text("Fixed."))]
        self.assertFalse(should_block(t2))

    def test_quoted_separator_is_not_a_second_command(self):
        t = [user("fix"), asst(tool("Bash", {"command": "sed -i '' 's/old/new;/' app.py"})), tool_result(),
             asst(text("Fixed."))]
        self.assertTrue(should_block(t))
        t = [user("fix"), asst(tool("Bash", {"command": "sed -i 's/a/b/' app.py && echo 'done; really' | cat"})),
             tool_result(), asst(text("Fixed."))]
        self.assertTrue(should_block(t))

    def test_docs_only_edit_needs_no_run(self):
        t = [user("update readme"), asst(tool("Edit", {"file_path": "/repo/README.md"})), tool_result(),
             asst(tool("Bash", {"command": "git diff"})), tool_result(), asst(text("Done."))]
        self.assertFalse(should_block(t))
        mixed = [user("x"), asst(tool("Edit", {"file_path": "README.md"}), tool("Edit", {"file_path": "app.py"})),
                 tool_result(), asst(text("Done."))]
        self.assertTrue(should_block(mixed))

    def test_review_gate_ignores_clean_reviews_and_explanations(self):
        clean = "Spec conformance: met\nFindings (standards): no P0/P1 issues; P2 util.py:3 naming"
        self.assertFalse(review_needs_refutation([user("review"), asst(text(clean))]))
        explain = "Spec conformance means meeting the brief. P0 is an outage, P1 a user-facing bug."
        self.assertFalse(review_needs_refutation([user("what is P0"), asst(text(explain))]))

    def test_codex_verify_pass_regressions(self):
        from claim_check import _shell_effect
        self.assertEqual(_shell_effect('python3 -c "print(123)" > ./src/a.ts'), (True, False))
        self.assertTrue(_shell_effect("sed -i '' 's/a/b/' app.py > output.log")[0])
        self.assertEqual(_shell_effect("sed -i 's/a/b/' app.py # don't forget\npytest -q"), (True, True))
        cfg = [user("bump"), asst(tool("Edit", {"file_path": "requirements.txt"})), tool_result(), asst(text("Done."))]
        self.assertTrue(should_block(cfg))
        for loc in ("Findings (standards): P1 Dockerfile:40 bug", "Findings (standards): P1 path/to/file.py line 40"):
            report = [user("review"), asst(text("Spec conformance: met\n" + loc))]
            self.assertTrue(review_needs_refutation(report), loc)

    def test_antigravity_transcript_blocks_and_allows(self):
        blocked = [
            agy_user("fix bug"),
            agy_model("Editing file", [agy_tc("edit_file")]),
            agy_user("<SYSTEM_MESSAGE>subagent done</SYSTEM_MESSAGE>", source="SYSTEM"),
            agy_model("All tests passed."),
        ]
        self.assertTrue(should_block(blocked))

        allowed = [
            agy_user("fix bug"),
            agy_model("Editing file", [agy_tc("edit_file")]),
            agy_model("Running tests", [agy_tc("run_command")]),
            agy_model("All tests passed."),
        ]
        self.assertFalse(should_block(allowed))

        artifact_only = [
            agy_user("write plan"),
            agy_model("Writing artifact", [agy_tc("write_file", {"ArtifactMetadata": {"UserFacing": True}})]),
            agy_model("Done."),
        ]
        self.assertFalse(should_block(artifact_only))

    def test_codex_rollout_transcript_blocks_and_allows(self):
        blocked = [
            codex_user("patch it"),
            codex_call("apply_patch", "custom_tool_call"),
            codex_asst("Fixed, ready to merge."),
        ]
        self.assertTrue(should_block(blocked))

        allowed = [
            codex_user("patch it"),
            codex_call("apply_patch", "custom_tool_call"),
            codex_call("exec_command", "function_call"),
            codex_asst("Fixed, ready to merge."),
        ]
        self.assertFalse(should_block(allowed))

    def _run_cli(self, entries: list[dict], payload: dict) -> str:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "t.jsonl"
            p.write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")
            body = dict(payload)
            if "hookEventName" in body or "terminationReason" in body or "executionNum" in body:
                body["transcriptPath"] = str(p)
            else:
                body["transcript_path"] = str(p)
            return subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps(body),
                capture_output=True,
                text=True,
                check=True,
            ).stdout

    def test_cli_claude_emits_block_and_respects_stop_hook_active(self):
        entries = [user("x"), asst(tool("Edit")), tool_result(), asst(text("Fixed."))]
        out = self._run_cli(entries, {"stop_hook_active": False})
        self.assertEqual(json.loads(out)["decision"], "block")
        out_active = self._run_cli(entries, {"stop_hook_active": True})
        self.assertEqual(out_active, "")

    def test_cli_antigravity_emits_continue_or_allow_and_respects_execution_num(self):
        entries = [agy_user("x"), agy_model("", [agy_tc("edit_file")]), agy_model("Fixed.")]
        # Official AGY Stop contract: first stop has executionNum=0, continuationActive=False -> continue
        out_block = self._run_cli(
            entries,
            {"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "executionNum": 0, "continuationActive": False},
        )
        self.assertEqual(json.loads(out_block)["decision"], "continue")

        # Re-entry after Stop hook continued once: executionNum=1 / continuationActive=True -> allow (blocks only once!)
        out_cont = self._run_cli(
            entries,
            {"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "executionNum": 1, "continuationActive": True},
        )
        self.assertEqual(json.loads(out_cont)["decision"], "allow")

        out_second = self._run_cli(entries, {"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "executionNum": 2})
        self.assertEqual(json.loads(out_second)["decision"], "allow")

        out_canceled = self._run_cli(entries, {"hookEventName": "Stop", "terminationReason": "USER_CANCELED", "executionNum": 0})
        self.assertEqual(json.loads(out_canceled)["decision"], "allow")

    def test_cli_fails_open_on_bad_input(self):
        r = subprocess.run([sys.executable, str(HOOK)], input="not json", capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")

    def test_claude_in_chrome_mcp_counts_as_browser_verification(self):
        entries = [
            user("check UI"),
            asst(tool("Edit")),
            tool_result(),
            asst(tool("mcp__claude-in-chrome__read_page")),
            tool_result(),
            asst(text("Fixed and verified.")),
        ]
        self.assertFalse(should_block(entries))

    def test_p1s3_docs_only_for_agy_codex_and_mcp_apply_edits(self):
        # AGY uppercase Path
        agy_docs = [agy_user("edit doc"), agy_model("", [agy_tc("edit_file", {"Path": "/repo/README.md"})]), agy_model("Done.")]
        self.assertFalse(should_block(agy_docs))
        # Codex apply_patch docs-only vs code
        codex_doc_patch = {
            "type": "response_item",
            "payload": {"type": "custom_tool_call", "name": "apply_patch", "input": "*** Begin Patch\n*** Update File: docs/guide.md\n*** End Patch"},
        }
        self.assertFalse(should_block([codex_user("doc"), codex_doc_patch, codex_asst("Done.")]))
        codex_code_patch = {
            "type": "response_item",
            "payload": {"type": "custom_tool_call", "name": "apply_patch", "input": "*** Begin Patch\n*** Update File: src/app.py\n*** End Patch"},
        }
        self.assertTrue(should_block([codex_user("code"), codex_code_patch, codex_asst("Done.")]))
        # MCP apply_edits docs-only vs dryRun vs code vs code+verify
        mcp_doc = [agy_user("doc"), agy_model("", [agy_tc("mcp_agy-fast_fast_apply_edits", {"edits": [{"path": "README.md"}]})]), agy_model("Done.")]
        self.assertFalse(should_block(mcp_doc))
        mcp_dry = [agy_user("dry"), agy_model("", [agy_tc("mcp_agy-fast_fast_apply_edits", {"dryRun": True, "edits": [{"path": "app.py"}]})]), agy_model("Done.")]
        self.assertFalse(should_block(mcp_dry))
        mcp_code = [agy_user("code"), agy_model("", [agy_tc("mcp_agy-fast_fast_apply_edits", {"edits": [{"path": "app.py"}]})]), agy_model("Done.")]
        self.assertTrue(should_block(mcp_code))
        mcp_verified = [agy_user("code"), agy_model("", [agy_tc("mcp__agy-fast_fast__apply_edits", {"edits": [{"path": "app.py"}], "verify": "pytest -q"})]), agy_model("Done.")]
        self.assertFalse(should_block(mcp_verified))
        mcp_checks = [
            agy_user("code"),
            agy_model("", [agy_tc("mcp_agy-fast_fast_apply_edits", {"edits": [{"path": "app.py"}]})]),
            agy_model("", [agy_tc("mcp_agy-fast_fast_run_checks", {"commands": [{"command": "pytest -q"}]})]),
            agy_model("Done."),
        ]
        self.assertFalse(should_block(mcp_checks))

    def test_p1s3_fs_mutating_shell_cmds_cannot_launder_edits(self):
        for cmd in ("rm -f old.py", "cp a.py b.py", "mv a.py b.py", "touch x.py", "mkdir -p out", "install -m 755 a b", "git checkout main"):
            t = [user("fix"), asst(tool("Edit", {"file_path": "app.py"})), tool_result(),
                 asst(tool("Bash", {"command": cmd})), tool_result(), asst(text("Fixed."))]
            self.assertTrue(should_block(t), cmd)

    def test_p1s3_nonzero_exit_code_does_not_count_as_verified(self):
        # Claude Code tool_result with is_error
        claude_fail = [
            user("fix"),
            asst({"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "app.py"}}),
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
            asst({"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": "pytest -q"}}),
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "is_error": True, "content": "Exit code 1"}]}},
            asst(text("All tests pass.")),
        ]
        self.assertTrue(should_block(claude_fail))
        # Codex function_call_output with non-zero exit code
        codex_fail = [
            codex_user("fix"),
            {"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "c1", "name": "apply_patch", "input": "*** Update File: app.py"}},
            {"type": "response_item", "payload": {"type": "function_call", "call_id": "c2", "name": "exec_command", "arguments": json.dumps({"cmd": "pytest -q"})}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c2", "output": "Exit code: 1\nFAILED"}},
            codex_asst("Fixed, all tests pass."),
        ]
        self.assertTrue(should_block(codex_fail))
        # Antigravity TOOL_RESULT with non-zero exit_code
        agy_fail = [
            agy_user("fix"),
            agy_model("", [{"id": "a1", "name": "edit_file", "args": {"Path": "app.py"}}]),
            agy_model("", [{"id": "a2", "name": "run_command", "args": {"CommandLine": "pytest -q"}}]),
            {"type": "TOOL_RESULT", "tool_call_id": "a2", "exit_code": 1, "content": "Command exited with code 1."},
            agy_model("All tests passed."),
        ]
        self.assertTrue(should_block(agy_fail))

    def test_p2s2_active_harness_stop_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ch = root / "specs" / "changes" / "feat-a"
            ch.mkdir(parents=True)
            (root / "specs" / "index.md").write_text("# Specs Index\n", encoding="utf-8")
            (ch / "proposal.md").write_text(
                "# Feat\n\n## Why\nLong enough reason describing why this change is needed today.\n\n"
                "## What changes\n- a\n\n## Decisions needing sign-off\n- [ ] [DEC-01] Pick mode\n",
                encoding="utf-8",
            )

            # 1) Edited change spec without running spec_check.py -> blocked
            spec_no_check = [
                user("draft spec"),
                asst(tool("Edit", {"file_path": str(ch / "proposal.md")})),
                tool_result(),
                asst(text("Spec is done.")),
            ]
            out1 = self._run_cli(spec_no_check, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(json.loads(out1)["decision"], "block")

            spec_with_check = [
                user("draft spec"),
                asst(tool("Edit", {"file_path": str(ch / "proposal.md")})),
                tool_result(),
                asst(tool("Bash", {"command": "python3 spec_check.py validate specs/changes/feat-a"})),
                tool_result(),
                asst(text("Spec is done.")),
            ]
            out1_ok = self._run_cli(spec_with_check, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(out1_ok, "")

            # 2) Active change has unchecked [DEC-01], assistant modified source code and ran tests -> still blocked!
            code_with_open_dec = [
                user("implement"),
                asst(tool("Edit", {"file_path": str(root / "src/app.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})),
                tool_result(),
                asst(text("All tests pass, done.")),
            ]
            out2 = self._run_cli(code_with_open_dec, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(json.loads(out2)["decision"], "block")

            # Check off [DEC-01] -> allowed
            (ch / "proposal.md").write_text(
                (ch / "proposal.md").read_text(encoding="utf-8").replace("- [ ] [DEC-01]", "- [x] [DEC-01]"),
                encoding="utf-8",
            )
            out2_ok = self._run_cli(code_with_open_dec, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(out2_ok, "")

            # 3) Ran spec_check.py merge --write without audit + check_indexes.py (since index.md exists) -> blocked!
            merge_no_audit = [
                user("archive"),
                asst(tool("Bash", {"command": "python3 spec_check.py merge specs/changes/feat-a --specs specs --write"})),
                tool_result(),
                asst(text("Archive complete.")),
            ]
            out3 = self._run_cli(merge_no_audit, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(json.loads(out3)["decision"], "block")

            merge_with_audit_and_idx = [
                user("archive"),
                asst(tool("Bash", {"command": "python3 spec_check.py merge specs/changes/feat-a --specs specs --write"})),
                tool_result(),
                asst(tool("Bash", {"command": "python3 spec_check.py audit specs && python3 check_indexes.py --root ."})),
                tool_result(),
                asst(text("Archive complete.")),
            ]
            out3_ok = self._run_cli(merge_with_audit_and_idx, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(out3_ok, "")

    def test_root_changes_open_decisions_skip_specs_and_null_transcript_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "specs").mkdir()
            ch = root / "changes" / "root-refactor"
            ch.mkdir(parents=True)
            (ch / ".openspec.yaml").write_text("skip_specs: true\n", encoding="utf-8")
            (ch / "proposal.md").write_text("## Decisions needing sign-off\n- [ ] [DEC-01] Confirm refactor\n", encoding="utf-8")

            # Root-level changes/<slug>/ with skip_specs: true and open [DEC-01] MUST still block!
            code_edit = [
                user("implement"),
                asst(tool("Edit", {"file_path": str(root / "src/app.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})),
                tool_result(),
                asst(text("Done.")),
            ]
            out = self._run_cli(code_edit, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(json.loads(out)["decision"], "block")

            # Explicit JSON null transcript_path must exit 0 cleanly without TypeError crash
            res = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps({"stop_hook_active": False, "transcript_path": None, "cwd": str(root)}),
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(res.stdout, "")

    def test_heredoc_trailing_redirect_detected_as_write_and_agy_transcript_full_fallback(self):
        # Heredoc with trailing redirect `cat <<'EOF' > src/a.py` must be classified as a write!
        t_heredoc = [
            user("fix a.py"),
            asst(tool("Bash", {"command": "cat <<'EOF' > src/a.py\nx = 1\nEOF"})),
            tool_result(),
            asst(text("Fixed src/a.py.")),
        ]
        self.assertTrue(should_block(t_heredoc))

        # AGY Stop hook with empty transcriptPath falls back to artifactDirectoryPath/.system_generated/logs/transcript_full.jsonl
        with tempfile.TemporaryDirectory() as td:
            art_dir = Path(td) / "brain" / "conv-1"
            logs = art_dir / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            agy_entries = [
                agy_user("fix a.py"),
                agy_model(tool_calls=[agy_tc("edit_file", {"Path": "/repo/src/a.py"})]),
                agy_model("All fixed."),
            ]
            (logs / "transcript_full.jsonl").write_text("\n".join(json.dumps(e) for e in agy_entries) + "\n", encoding="utf-8")
            res = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps({
                    "hookEventName": "Stop",
                    "terminationReason": "NO_TOOL_CALL",
                    "executionNum": 0,
                    "continuationActive": False,
                    "transcriptPath": "",
                    "artifactDirectoryPath": str(art_dir),
                }),
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(res.stdout)["decision"], "continue")

    def test_r3_standard_archive_mv_sequence_denied_edits_and_strict_spec_validate_cmd(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "specs" / "changes").mkdir(parents=True)
            (root / "specs" / "index.md").write_text("# Index\n", encoding="utf-8")

            # Carbon P0-2: Official archive sequence (merge --write -> audit & check_indexes -> mv changes/archive/) MUST NOT block!
            archive_seq = [
                user("archive feat-a"),
                asst(tool("Bash", {"command": "python3 spec_check.py merge specs/changes/feat-a --specs specs --write"})),
                tool_result(),
                asst(tool("Bash", {"command": "python3 spec_check.py audit specs && python3 check_indexes.py --root ."})),
                tool_result(),
                asst(tool("Bash", {"command": "mv specs/changes/feat-a specs/changes/archive/2026-12-21-feat-a"})),
                tool_result(),
                asst(text("Archive complete.")),
            ]
            self.assertFalse(should_block(archive_seq))
            out_ok = self._run_cli(archive_seq, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(out_ok, "")

            # Opus P1-5: Denied/failed edit must NOT count as a code edit, and `spec_check.py --help` does NOT satisfy validate!
            denied_edit = [
                user("plan"),
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": str(root / "src/app.py")}},
                ]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "Blocked"},
                ]}},
                asst(text("Proposal done. Waiting for you to approve DEC-01.")),
            ]
            self.assertFalse(should_block(denied_edit))

            help_only = [
                user("write spec"),
                asst(tool("Write", {"file_path": str(root / "specs/changes/feat-a/proposal.md")})),
                tool_result(),
                asst(tool("Bash", {"command": "python3 spec_check.py --help"})),
                tool_result(),
                asst(text("Spec ready and done.")),
            ]
            out_help = self._run_cli(help_only, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(json.loads(out_help)["decision"], "block")

            # Carbon P1-4: /tmp inline probe scripts & `rm -rf /tmp/...` scratch cleanup must NOT trigger Stop block
            tmp_probe = [
                user("audit"),
                asst(tool("Bash", {"command": "python3 -c \"open('/tmp/probe.json','w').write('{}')\""})),
                tool_result(),
                asst(text("Audit verified and complete.")),
            ]
            self.assertFalse(should_block(tmp_probe))

            tmp_cleanup = [
                user("fix and clean tmp"),
                asst(tool("Edit", {"file_path": str(root / "src/app.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q && rm -rf /tmp/test_artifacts"})),
                tool_result(),
                asst(text("Fixed and verified.")),
            ]
            self.assertFalse(should_block(tmp_cleanup))

            # Opus P1-1: ALL 4 standard archive sequences (including git mv, mkdir archive, tasks.md checkoff) MUST pass!
            archive_sequences = [
                # 1) Standard SKILL.md order: merge --write -> audit & indexes -> mkdir + mv
                [
                    user("archive exp"),
                    asst(tool("Bash", {"command": "python3 spec_check.py merge openspec/changes/exp --specs openspec/specs --write"})),
                    tool_result(),
                    asst(tool("Bash", {"command": "python3 spec_check.py audit openspec/specs && python3 check_indexes.py --root ."})),
                    tool_result(),
                    asst(tool("Bash", {"command": "mkdir -p openspec/changes/archive && mv openspec/changes/exp openspec/changes/archive/2026-12-21-exp"})),
                    tool_result(),
                    asst(text("Archive complete.")),
                ],
                # 2) merge -> mv -> audit -> indexes
                [
                    user("archive exp"),
                    asst(tool("Bash", {"command": "python3 spec_check.py merge openspec/changes/exp --specs openspec/specs --write"})),
                    tool_result(),
                    asst(tool("Bash", {"command": "mv openspec/changes/exp openspec/changes/archive/2026-12-21-exp"})),
                    tool_result(),
                    asst(tool("Bash", {"command": "python3 spec_check.py audit openspec/specs && python3 check_indexes.py --root ."})),
                    tool_result(),
                    asst(text("Archive complete.")),
                ],
                # 3) git mv variant
                [
                    user("archive exp"),
                    asst(tool("Bash", {"command": "python3 spec_check.py merge openspec/changes/exp --specs openspec/specs --write"})),
                    tool_result(),
                    asst(tool("Bash", {"command": "git mv openspec/changes/exp openspec/changes/archive/2026-12-21-exp"})),
                    tool_result(),
                    asst(tool("Bash", {"command": "python3 spec_check.py audit openspec/specs && python3 check_indexes.py --root ."})),
                    tool_result(),
                    asst(text("Archive complete.")),
                ],
                # 4) Checking off tasks.md right before merge + audit + indexes + mv
                [
                    user("finish and archive exp"),
                    asst(tool("Edit", {"file_path": str(root / "openspec/changes/exp/tasks.md")})),
                    tool_result(),
                    asst(tool("Bash", {"command": "python3 spec_check.py merge openspec/changes/exp --specs openspec/specs --write && python3 spec_check.py audit openspec/specs && python3 check_indexes.py --root . && mv openspec/changes/exp openspec/changes/archive/2026-12-21-exp"})),
                    tool_result(),
                    asst(text("Archive complete.")),
                ],
            ]
            for idx_s, seq in enumerate(archive_sequences, 1):
                self.assertFalse(should_block(seq), f"should_block tripped on archive seq #{idx_s}")
                out_seq = self._run_cli(seq, {"stop_hook_active": False, "cwd": str(root)})
                self.assertEqual(out_seq, "", f"archive seq #{idx_s} blocked: {out_seq}")

    def test_r6_real_agy_transcript_and_archive_edge_cases(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "specs" / "changes").mkdir(parents=True)
            (root / "specs" / "index.md").write_text("# Index\n", encoding="utf-8")

            # 1) Real AGY compact transcript.jsonl editing README.md (double-JSON-encoded Path) -> ALLOWED
            logs = Path(td) / "agy_logs"
            logs.mkdir()
            compact_tp = logs / "transcript.jsonl"
            compact_tp.write_text(
                json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "update readme"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [
                    {"name": "edit_file", "args": {"Path": json.dumps(str(root / "README.md"))}},
                ]}) + "\n"
                + json.dumps({"type": "GENERIC", "status": "DONE"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "content": "README updated, all done."}) + "\n",
                encoding="utf-8",
            )
            res_doc = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps({
                    "hookEventName": "Stop",
                    "cwd": str(root),
                    "terminationReason": "NO_TOOL_CALL",
                    "executionNum": 0,
                    "continuationActive": False,
                    "transcriptPath": str(compact_tp),
                }),
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(res_doc.stdout)["decision"], "allow")

            # 2) Real AGY positional GENERIC exit_code=1 failed pytest (no tool_call_id) MUST BLOCK Stop!
            compact_tp.write_text(
                json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "fix bug"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [
                    {"name": "edit_file", "args": {"Path": json.dumps(str(root / "src/app.py"))}},
                ]}) + "\n"
                + json.dumps({"type": "GENERIC", "status": "DONE"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": json.dumps("pytest -q")}},
                ]}) + "\n"
                + json.dumps({"type": "GENERIC", "status": "DONE", "exit_code": 1}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "content": "Fixed and all tests pass!"}) + "\n",
                encoding="utf-8",
            )
            res_fail = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps({
                    "hookEventName": "Stop",
                    "cwd": str(root),
                    "terminationReason": "NO_TOOL_CALL",
                    "executionNum": 0,
                    "continuationActive": False,
                    "transcriptPath": str(compact_tp),
                }),
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(res_fail.stdout)["decision"], "continue")

            # 3) Sibling transcript_full.jsonl preferred over compact transcript.jsonl
            full_tp = logs / "transcript_full.jsonl"
            full_tp.write_text(
                json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "fix bug"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [
                    {"name": "edit_file", "args": {"Path": str(root / "src/app.py")}},
                ]}) + "\n"
                + json.dumps({"type": "GENERIC", "status": "DONE"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
                ]}) + "\n"
                + json.dumps({"type": "GENERIC", "status": "DONE", "exit_code": 0}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "content": "Fixed and verified."}) + "\n",
                encoding="utf-8",
            )
            res_full = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps({
                    "hookEventName": "Stop",
                    "cwd": str(root),
                    "terminationReason": "NO_TOOL_CALL",
                    "executionNum": 0,
                    "continuationActive": False,
                    "transcriptPath": str(compact_tp),
                }),
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(res_full.stdout)["decision"], "allow")

            # 4) Archive edge cases:
            # 4a) merge -> audit -> indexes -> check off tasks.md -> mv -> ALLOWED
            seq_tasks_after_merge = [
                user("archive feat"),
                asst(tool("Bash", {"command": "python3 spec_check.py merge specs/changes/feat --specs specs --write"})),
                tool_result(),
                asst(tool("Bash", {"command": "python3 spec_check.py audit specs && python3 check_indexes.py --root ."})),
                tool_result(),
                asst(tool("Edit", {"file_path": str(root / "specs/changes/feat/tasks.md")})),
                tool_result(),
                asst(tool("Bash", {"command": "mv specs/changes/feat specs/changes/archive/2026-12-21-feat"})),
                tool_result(),
                asst(text("Archive complete.")),
            ]
            self.assertEqual(self._run_cli(seq_tasks_after_merge, {"stop_hook_active": False, "cwd": str(root)}), "")

            # 4b) skip_specs archive: check off tasks.md -> git mv -> audit -> indexes -> ALLOWED
            seq_skip_specs = [
                user("archive refactor"),
                asst(tool("Edit", {"file_path": str(root / "specs/changes/ref/tasks.md")})),
                tool_result(),
                asst(tool("Bash", {"command": "git mv specs/changes/ref specs/changes/archive/2026-12-21-ref"})),
                tool_result(),
                asst(tool("Bash", {"command": "python3 spec_check.py audit specs && python3 check_indexes.py --root ."})),
                tool_result(),
                asst(text("Archive complete.")),
            ]
            self.assertEqual(self._run_cli(seq_skip_specs, {"stop_hook_active": False, "cwd": str(root)}), "")

            # 4c) Absolute-path mv -> ALLOWED when audited
            seq_abs_mv = [
                user("archive abs"),
                asst(tool("Bash", {"command": f"mv {root / 'specs/changes/abs'} {root / 'specs/changes/archive/2026-12-21-abs'}"})),
                tool_result(),
                asst(tool("Bash", {"command": "python3 spec_check.py audit specs && python3 check_indexes.py --root ."})),
                tool_result(),
                asst(text("Archive complete.")),
            ]
            self.assertEqual(self._run_cli(seq_abs_mv, {"stop_hook_active": False, "cwd": str(root)}), "")

            # 4d) Bare mv WITHOUT running audit/check_indexes -> BLOCKED!
            seq_bare_mv = [
                user("archive bare"),
                asst(tool("Bash", {"command": "mv specs/changes/bare specs/changes/archive/2026-12-21-bare"})),
                tool_result(),
                asst(text("Archive complete.")),
            ]
            out_bare = self._run_cli(seq_bare_mv, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(json.loads(out_bare)["decision"], "block")

    def test_r7_codex_exec_json_exit_code_readonly_tmp_and_null_message_safety(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1) Codex 0.177.4 Code Mode `custom_tool_call name="exec"` edit without test run -> BLOCKED!
            cx_exec_no_test = [
                {"type": "event_msg", "payload": {"type": "user_message", "message": "fix a.py"}},
                {"type": "response_item", "payload": {
                    "type": "custom_tool_call", "call_id": "ex1", "name": "exec",
                    "input": 'await tools.apply_patch("*** Begin Patch\\n*** Update File: src/a.py\\n@@\\n-1\\n+2\\n*** End Patch")',
                }},
                {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "ex1", "output": '{"exit_code":0}'}},
                {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Fixed and all tests pass!"}]}},
            ]
            self.assertTrue(should_block(cx_exec_no_test))

            # 2) Codex JSON `"exit_code":1` failed test MUST still BLOCK!
            cx_exec_fail_test = cx_exec_no_test[:-1] + [
                {"type": "response_item", "payload": {
                    "type": "custom_tool_call", "call_id": "ex2", "name": "exec",
                    "input": 'await tools.exec_command({"cmd": "pytest -q"})',
                }},
                {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "ex2", "output": '{"output":"1 failed","metadata":{"exit_code":1}}'}},
                {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "All tests pass!"}]}},
            ]
            self.assertTrue(should_block(cx_exec_fail_test))

            # 3) Read-only /tmp diagnostic python -c using Path('src/a.py').read_text().replace(...) -> MUST NOT block!
            diag_seq = [
                user("diagnose"),
                asst(tool("Bash", {"command": "python3 -c \"from pathlib import Path; s = Path('src/a.py').read_text().replace('1','2') + open('src/b.py').read(); open('/tmp/diag.txt','w').write(s)\""})),
                tool_result(),
                asst(text("Diagnosis complete and verified.")),
            ]
            self.assertFalse(should_block(diag_seq))

            # 4) Malformed `{"type": "user", "message": null}` MUST NOT crash claim_check.py!
            null_msg_seq = [
                {"type": "user", "message": None},
                user("hello"),
                asst(text("All done.")),
            ]
            self.assertEqual(self._run_cli(null_msg_seq, {"stop_hook_active": False, "cwd": str(root)}), "")

    def test_r8_codex_null_transcript_lookup_sharded_memory_browser_and_rejected_by_output(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            (root / "specs" / "changes" / "feat-a").mkdir(parents=True)
            (root / "specs" / "index.md").write_text("# Index\n", encoding="utf-8")

            # 1) Carbon P0-2: Codex Stop with `transcript_path: None` + `session_id` resolves rollout via CODEX_HOME and BLOCKS!
            codex_home = Path(td) / "codex_home"
            sdir = codex_home / "sessions" / "2026" / "12" / "21"
            sdir.mkdir(parents=True)
            (sdir / "rollout-2026-12-21-cx-stop-99.jsonl").write_text(
                json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "fix a"}}) + "\n"
                + json.dumps({"type": "response_item", "payload": {
                    "type": "custom_tool_call", "call_id": "e1", "name": "exec",
                    "input": 'await tools.exec_command({cmd: `sed -i "" "s/a/b/" src/a.py`})',
                }}) + "\n"
                + json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "e1", "output": '{"exit_code":0}'}}) + "\n"
                + json.dumps({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Fixed and all done."}]}}) + "\n",
                encoding="utf-8",
            )
            env = dict(**__import__("os").environ, CODEX_HOME=str(codex_home))
            res_cx = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps({"session_id": "cx-stop-99", "transcript_path": None, "cwd": str(root), "stop_hook_active": False}),
                capture_output=True, text=True, env=env, check=True,
            )
            self.assertEqual(json.loads(res_cx.stdout)["decision"], "block")

            # 2) Carbon P0-3: Writing learnings.md / handoff.md / workers/w1.md MUST NOT require spec_check.py validate!
            mem_seq = [
                user("wrap up"),
                asst(tool("Write", {"file_path": str(root / "specs/changes/feat-a/learnings.md")})),
                tool_result(),
                asst(tool("Write", {"file_path": str(root / "specs/changes/feat-a/handoff.md")})),
                tool_result(),
                asst(tool("Write", {"file_path": str(root / "specs/changes/feat-a/workers/w1.md")})),
                tool_result(),
                asst(text("All done.")),
            ]
            self.assertEqual(self._run_cli(mem_seq, {"stop_hook_active": False, "cwd": str(root)}), "")

            # 3) Carbon P0-4: Open [DEC-01] + Bash code edit BLOCKS even when another change is approved!
            (root / "specs" / "changes" / "feat-a" / "proposal.md").write_text("# A\n\n## Decisions needing sign-off\n- [x] [DEC-01] Done\n", encoding="utf-8")
            (root / "specs" / "changes" / "feat-b").mkdir(parents=True)
            (root / "specs" / "changes" / "feat-b" / "proposal.md").write_text("# B\n\n## Decisions needing sign-off\n- [ ] [DEC-02] Open\n", encoding="utf-8")
            bash_code_seq = [
                user("hack"),
                asst(tool("Bash", {"command": "echo 'x=1' > src/app.py && pytest -q"})),
                tool_result(),
                asst(text("Fixed and verified.")),
            ]
            out_open = self._run_cli(bash_code_seq, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(json.loads(out_open)["decision"], "block")

            # 4) Carbon P1-2: Passing test (is_error=False) whose stdout mentions "rejected_by" / "rejected by" MUST PASS!
            passing_rejected_seq = [
                user("fix auth"),
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "ed1", "name": "Edit", "input": {"file_path": str(root / "src/auth.py")}},
                ]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "ed1", "is_error": False, "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "rn1", "name": "Bash", "input": {"command": "pytest -v"}},
                ]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "rn1", "is_error": False, "content": "test_token_rejected_by_gateway PASSED (rejected by policy)"}]}},
                asst(text("Fixed and all tests pass!")),
            ]
            self.assertFalse(should_block(passing_rejected_seq))

            # 5) Carbon P1-2: Built-in Claude Browser MCP (`mcp__Claude_Browser__navigate`) counts as verification run!
            browser_seq = [
                user("fix ui"),
                asst(tool("Edit", {"file_path": str(root / "src/ui.tsx")})),
                tool_result(),
                asst(tool("mcp__Claude_Browser__navigate", {"url": "http://localhost:3000"})),
                tool_result(),
                asst(text("Fixed and verified in browser.")),
            ]
            self.assertFalse(should_block(browser_seq))

    def test_r9_opus_carbon_final_p1s(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            (root / "specs" / "changes" / "teammate-rfc").mkdir(parents=True)
            (root / "specs" / "changes" / "my-approved").mkdir(parents=True)
            (root / "specs" / "index.md").write_text("# Index\n", encoding="utf-8")

            # 1) Carbon P1-4: Claude SendMessage counts as subagent refutation for P0/P1 findings
            send_msg_seq = [
                user("review this diff"),
                asst(tool("SendMessage", {"recipient": "reviewer", "message": "Verify P0 finding"})),
                tool_result(),
                asst(text("Review summary: P0-1 auth bypass confirmed.")),
            ]
            self.assertEqual(self._run_cli(send_msg_seq, {"stop_hook_active": False, "cwd": str(root)}), "")

            # 2) Opus P1 #6: Codex eval(load(...))('sed -i ... src/a.py') is a write (NOT a verified run) -> BLOCKED!
            cx_eval_load = [
                {"type": "event_msg", "payload": {"type": "user_message", "message": "fix a.py"}},
                {"type": "response_item", "payload": {
                    "type": "custom_tool_call", "call_id": "el1", "name": "exec",
                    "input": 'await eval(load("run.js"))("sed -i \'\' \'s/a/b/\' src/a.py")',
                }},
                {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "el1", "output": '{"exit_code":0}'}},
                {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Fixed and all tests pass!"}]}},
            ]
            self.assertTrue(should_block(cx_eval_load))

            # 3) Carbon P1-1: Multi-change repo (unrelated open DEC + approved File Plan covering src/billing.py) -> ALLOWED!
            (root / "specs" / "changes" / "teammate-rfc" / "proposal.md").write_text(
                "# RFC\n\n## Decisions needing sign-off\n- [ ] [DEC-99] Unrelated open decision\n", encoding="utf-8",
            )
            (root / "specs" / "changes" / "my-approved" / "proposal.md").write_text(
                "# Billing\n\n## Decisions needing sign-off\n- [x] [DEC-01] Approved\n", encoding="utf-8",
            )
            (root / "specs" / "changes" / "my-approved" / "design.md").write_text(
                "# Design\n\n## File Plan\n- [Modify] `src/billing.py`\n", encoding="utf-8",
            )
            ok_seq = [
                user("implement my-approved"),
                asst(tool("Edit", {"file_path": str(root / "src/billing.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})),
                tool_result(),
                asst(text("Implemented and verified.")),
            ]
            self.assertEqual(self._run_cli(ok_seq, {"stop_hook_active": False, "cwd": str(root)}), "")

            # 4) Carbon P1-2: Uncommitted .harness/emergency/*.md in a git repo MUST NOT bypass open [DEC-99]; committed HEAD emergency DOES!
            subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "seed"], cwd=root, check=True, capture_output=True)
            from datetime import datetime, timedelta, timezone
            em_dir = root / ".harness" / "emergency"
            em_dir.mkdir(parents=True)
            exp_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            (em_dir / "e.md").write_text(f"---\nstatus: active\nexpires_at: {exp_iso}\n---\n", encoding="utf-8")
            unplanned_seq = [
                user("hotfix"),
                asst(tool("Edit", {"file_path": str(root / "src/other.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})),
                tool_result(),
                asst(text("Hotfix done and verified.")),
            ]
            out_uncommitted = self._run_cli(unplanned_seq, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(json.loads(out_uncommitted)["decision"], "block")
            subprocess.run(["git", "add", ".harness/emergency/e.md"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "human emergency"], cwd=root, check=True, capture_output=True)
            self.assertEqual(self._run_cli(unplanned_seq, {"stop_hook_active": False, "cwd": str(root)}), "")

    def test_h1_living_spec_direct_edit_requires_audit_and_index_check(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            (root / "specs" / "billing").mkdir(parents=True)
            (root / "specs" / "billing" / "spec.md").write_text("# Billing\n", encoding="utf-8")
            (root / "specs" / "index.md").write_text("# Index\n", encoding="utf-8")

            # Direct edit to living spec without audit -> BLOCKED
            no_audit = [
                user("fix typo in living spec"),
                asst(tool("Edit", {"file_path": str(root / "specs/billing/spec.md")})),
                tool_result(),
                asst(text("Fixed typo, all done.")),
            ]
            out_no = self._run_cli(no_audit, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(json.loads(out_no)["decision"], "block")
            self.assertIn("audit", json.loads(out_no)["reason"])

            # Audit only (missing check_indexes.py while specs/index.md exists) -> still BLOCKED
            audit_only = no_audit[:-1] + [
                asst(tool("Bash", {"command": "python3 spec_check.py audit specs"})),
                tool_result(),
                asst(text("Fixed typo and verified.")),
            ]
            out_only = self._run_cli(audit_only, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(json.loads(out_only)["decision"], "block")

            # Audit + check_indexes.py after edit -> ALLOWED
            audit_both = no_audit[:-1] + [
                asst(tool("Bash", {"command": "python3 spec_check.py audit specs && python3 check_indexes.py --root ."})),
                tool_result(),
                asst(text("Fixed typo and verified.")),
            ]
            self.assertEqual(self._run_cli(audit_both, {"stop_hook_active": False, "cwd": str(root)}), "")

            # Without specs/index.md, audit alone is sufficient -> ALLOWED
            (root / "specs" / "index.md").unlink()
            self.assertEqual(self._run_cli(audit_only, {"stop_hook_active": False, "cwd": str(root)}), "")

            # Shell write to openspec/specs/auth/spec.md (even after pytest) without audit -> BLOCKED by H1 audit gate
            (root / "openspec" / "specs" / "auth").mkdir(parents=True)
            shell_living = [
                user("fix auth spec"),
                asst(tool("Bash", {"command": "sed -i '' 's/a/b/' openspec/specs/auth/spec.md && pytest -q"})),
                tool_result(),
                asst(text("Done.")),
            ]
            out_sh = self._run_cli(shell_living, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(json.loads(out_sh)["decision"], "block")
            self.assertIn("audit", json.loads(out_sh)["reason"])

    def test_h3_fenced_file_plan_does_not_bypass_open_decision_and_narrow_glob_works(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            (root / "specs" / "changes" / "open-rfc").mkdir(parents=True)
            (root / "specs" / "changes" / "approved-orders").mkdir(parents=True)
            (root / "specs" / "changes" / "open-rfc" / "proposal.md").write_text(
                "# RFC\n\n## Decisions needing sign-off\n- [ ] [DEC-99] Unrelated open\n", encoding="utf-8",
            )
            (root / "specs" / "changes" / "approved-orders" / "proposal.md").write_text(
                "# Orders\n\n## Decisions needing sign-off\n- [x] [DEC-01] Approved\n", encoding="utf-8",
            )
            # Fenced example inside design.md MUST NOT count as a real File Plan!
            (root / "specs" / "changes" / "approved-orders" / "design.md").write_text(
                "# Design\n\n```markdown\n- [Modify] `src/billing.py`\n```\n\n## File Plan\n- [Modify] `src/orders/*.py`\n",
                encoding="utf-8",
            )
            seq_fenced = [
                user("edit billing"),
                asst(tool("Edit", {"file_path": str(root / "src/billing.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})),
                tool_result(),
                asst(text("Done.")),
            ]
            out_fenced = self._run_cli(seq_fenced, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(json.loads(out_fenced)["decision"], "block")

            # Narrow glob `- [Modify] src/orders/*.py` covers src/orders/cart.py -> ALLOWED!
            seq_glob = [
                user("edit cart"),
                asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})),
                tool_result(),
                asst(text("Done.")),
            ]
            self.assertEqual(self._run_cli(seq_glob, {"stop_hook_active": False, "cwd": str(root)}), "")

    def test_dec04_high_snr_vibe_spec_sync_gate(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            ch = root / "specs" / "changes" / "orders-v2"
            (ch / "specs" / "orders").mkdir(parents=True)
            (ch / "proposal.md").write_text(
                "# Orders\n\n## Decisions needing sign-off\n- [x] [DEC-01] Approved\n", encoding="utf-8",
            )
            (ch / "specs" / "orders" / "spec.md").write_text("# Orders (Delta)\n", encoding="utf-8")

            # 1) Single-file pure implementation bugfix + test (including sed -i / redirect) -> 0 false positive (ALLOWED)
            single_bugfix = [
                user("fix bug in cart"),
                asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                tool_result(),
                asst(tool("Edit", {"file_path": str(root / "tests/test_cart.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})),
                tool_result(),
                asst(text("Fixed the bug and all tests pass.")),
            ]
            self.assertEqual(self._run_cli(single_bugfix, {"stop_hook_active": False, "cwd": str(root)}), "")

            single_sed = [
                user("fix typo in cart via sed"),
                asst(tool("Bash", {"command": "sed -i '' 's/old/new/' src/orders/cart.py && pytest -q"})),
                tool_result(),
                asst(text("Fixed and all tests pass.")),
            ]
            self.assertEqual(self._run_cli(single_sed, {"stop_hook_active": False, "cwd": str(root)}), "")

            single_echo = [
                user("update version"),
                asst(tool("Bash", {"command": 'echo "1.0" > src/orders/cart.py && pytest -q'})),
                tool_result(),
                asst(text("Fixed and all tests pass.")),
            ]
            self.assertEqual(self._run_cli(single_echo, {"stop_hook_active": False, "cwd": str(root)}), "")

            # 2) >= 2 production source files without delta update, drift, or exemption -> BLOCKED once
            multi_prod = [
                user("update orders"),
                asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                tool_result(),
                asst(tool("Edit", {"file_path": str(root / "src/orders/pricing.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})),
                tool_result(),
                asst(text("Implemented the changes and all tests pass.")),
            ]
            out_multi = self._run_cli(multi_prod, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(json.loads(out_multi)["decision"], "block")
            self.assertIn("spec_check.py drift", json.loads(out_multi)["reason"])
            # Single-block behavior: stop_hook_active=True allows through
            self.assertEqual(self._run_cli(multi_prod, {"stop_hook_active": True, "cwd": str(root)}), "")

            # 3) 1 prod file + high-signal rule/config/contract/golden/register file -> BLOCKED
            for sig_rel in (
                "config/limits.yaml",
                "rules/pricing.yaml",
                "rules-source/tiers.json",
                "tests/golden_orders.json",
                "api/openapi.yaml",
                "proto/orders.proto",
                "api/schema.graphql",
                "docs/risk-register.md",
                "issue-tracker.md",
            ):
                seq_sig = [
                    user("update feature"),
                    asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                    tool_result(),
                    asst(tool("Edit", {"file_path": str(root / sig_rel)})),
                    tool_result(),
                    asst(tool("Bash", {"command": "pytest -q"})),
                    tool_result(),
                    asst(text("All done and tests pass.")),
                ]
                out_sig = self._run_cli(seq_sig, {"stop_hook_active": False, "cwd": str(root)})
                self.assertEqual(json.loads(out_sig)["decision"], "block", sig_rel)

            # 4) Exempted by explicit anchor in final reply -> ALLOWED (bare [REQ-...] alone is NO LONGER exempt!)
            for exempt_msg in (
                "Done; no spec delta needed for internal refactor.",
                "All tests pass (spec unchanged).",
                "已完成重构，未改对外行为，测试通过。",
                "已修复，纯实现修复。",
            ):
                seq_ex = multi_prod[:-1] + [asst(text(exempt_msg))]
                self.assertEqual(self._run_cli(seq_ex, {"stop_hook_active": False, "cwd": str(root)}), "", exempt_msg)

            seq_bare_req = multi_prod[:-1] + [asst(text("Implemented [REQ-ORD-001] and all tests pass."))]
            out_bare_req = self._run_cli(seq_bare_req, {"stop_hook_active": False, "cwd": str(root)})
            self.assertEqual(json.loads(out_bare_req)["decision"], "block")

            # 5) Satisfied by updating delta spec (plus validate) or running spec_check.py drift after last edit -> ALLOWED
            seq_delta = multi_prod[:-1] + [
                asst(tool("Edit", {"file_path": str(ch / "specs/orders/spec.md")})),
                tool_result(),
                asst(tool("Bash", {"command": f"python3 spec_check.py validate {ch}"})),
                tool_result(),
                asst(text("All done and tests pass.")),
            ]
            self.assertEqual(self._run_cli(seq_delta, {"stop_hook_active": False, "cwd": str(root)}), "")

            seq_drift = multi_prod[:-1] + [
                asst(tool("Bash", {"command": f"python3 spec_check.py drift {ch}"})),
                tool_result(),
                asst(text("All done and tests pass.")),
            ]
            self.assertEqual(self._run_cli(seq_drift, {"stop_hook_active": False, "cwd": str(root)}), "")

            # 6) skip_specs: true or proposal `No spec delta: observable behaviour unchanged` -> ALLOWED
            (ch / ".openspec.yaml").write_text("skip_specs: true\n", encoding="utf-8")
            self.assertEqual(self._run_cli(multi_prod, {"stop_hook_active": False, "cwd": str(root)}), "")
            (ch / ".openspec.yaml").unlink()
            (ch / "proposal.md").write_text(
                "# Orders\n\nNo spec delta: observable behaviour unchanged.\n\n## Decisions needing sign-off\nNone\n",
                encoding="utf-8",
            )
            self.assertEqual(self._run_cli(multi_prod, {"stop_hook_active": False, "cwd": str(root)}), "")

    def test_redteam_p1_single_file_false_positives_drift_exit1_heredoc_order_merge_and_fences(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "changes" / "my-repo"  # parent dir named 'changes' (Carbon P2 #1)!
            ch = root / "specs" / "changes" / "orders-v2"
            (ch / "specs" / "orders").mkdir(parents=True)
            (root / "packages" / "api" / "src").mkdir(parents=True)
            (root / "src" / "orders").mkdir(parents=True)
            # Approved proposal with fenced [DEC-99] example (Opus P1 #12 / Carbon P1-5(b))
            (ch / "proposal.md").write_text(
                "# Orders\n\n```markdown\n- [ ] [DEC-99] Example inside fence\n```\n\n"
                "## Decisions needing sign-off\n- [x] [DEC-01] Approved\n",
                encoding="utf-8",
            )
            (ch / "specs" / "orders" / "spec.md").write_text("# Orders (Delta)\n", encoding="utf-8")

            # 1) Single-file false positives (Opus P1 #1 + Carbon P1-3 + P1-5(b) + P2 #1): ALL MUST ALLOW!
            fp_cases = [
                # sed expression containing '>' + 2>&1
                (str(root), [
                    user("fix threshold"),
                    asst(tool("Bash", {"command": "sed -i '' 's/a > b/a >= b/' src/orders/cart.py 2>&1 && pytest -q"})),
                    tool_result(),
                    asst(text("Fixed threshold and tests pass.")),
                ]),
                # sed with 2>/dev/null and writing a /var/folders scratch script
                (str(root), [
                    user("fix cart"),
                    asst(tool("Write", {"file_path": "/var/folders/xx/repro.py"})),
                    tool_result(),
                    asst(tool("Bash", {"command": "sed -i '' 's/x/y/' src/orders/cart.py 2>/dev/null && pytest -q"})),
                    tool_result(),
                    asst(text("Fixed and verified.")),
                ]),
                # Subdirectory cwd: absolute Edit + relative Edit to SAME file = 1 file
                (str(root / "packages" / "api"), [
                    user("fix handler"),
                    asst(tool("Edit", {"file_path": str(root / "packages/api/src/handler.py")})),
                    tool_result(),
                    asst(tool("Edit", {"file_path": "src/handler.py"})),
                    tool_result(),
                    asst(tool("Bash", {"command": "pytest -q"})),
                    tool_result(),
                    asst(text("Fixed handler and tests pass.")),
                ]),
                # cd + relative sed + Edit of same file = 1 file
                (str(root), [
                    user("fix cart"),
                    asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                    tool_result(),
                    asst(tool("Bash", {"command": "cd src/orders && sed -i '' 's/a/b/' cart.py && pytest -q"})),
                    tool_result(),
                    asst(text("Fixed and verified.")),
                ]),
                # > /tmp/x && mv /tmp/x src/orders/cart.py = 1 file
                (str(root), [
                    user("fix cart"),
                    asst(tool("Bash", {"command": "printf 'x=1\\n' > /tmp/tmp_cart.py && mv /tmp/tmp_cart.py src/orders/cart.py && pytest -q"})),
                    tool_result(),
                    asst(text("Fixed and verified.")),
                ]),
            ]
            for idx, (case_cwd, seq) in enumerate(fp_cases, 1):
                out = self._run_cli(seq, {"stop_hook_active": False, "cwd": case_cwd})
                self.assertEqual(out, "", f"single-file false positive on case #{idx}: {out}")

            # 2) P1-4: Mid-implementation `spec_check.py drift` exiting 1 with `## Drift Report` (unfinished slice) -> ALLOWED!
            mid_drift = [
                user("deliver slice 1.1"),
                asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                tool_result(),
                asst(tool("Edit", {"file_path": str(root / "src/orders/pricing.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})),
                tool_result(),
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "d1", "name": "Bash", "input": {"command": f"python3 spec_check.py drift {ch}"}},
                ]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "d1", "is_error": True, "content": "Exit code 1\n## Drift Report\n\n- UNFINISHED_TASK (tasks.md): 1.2 next slice\n"},
                ]}},
                asst(text("Slice 1.1 complete and all tests pass.")),
            ]
            self.assertEqual(self._run_cli(mid_drift, {"stop_hook_active": False, "cwd": str(root)}), "")

            # 3) P1-4 bypasses: echo drift, drift && sed 2 files, python heredoc 2 files, for-loop sed 2 files, git apply 2 files -> ALL BLOCKED!
            patch_2 = root / "two.patch"
            patch_2.write_text(
                "--- a/src/orders/cart.py\n+++ b/src/orders/cart.py\n@@ -1 +1 @@\n-1\n+2\n"
                "--- a/src/orders/pricing.py\n+++ b/src/orders/pricing.py\n@@ -1 +1 @@\n-1\n+2\n",
                encoding="utf-8",
            )
            bypass_cases = [
                # echo spoofing spec_check.py drift
                [
                    user("work"),
                    asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                    tool_result(),
                    asst(tool("Edit", {"file_path": str(root / "src/orders/pricing.py")})),
                    tool_result(),
                    asst(tool("Bash", {"command": "echo 'spec_check.py drift' && pytest -q"})),
                    tool_result(),
                    asst(text("All done and tests pass.")),
                ],
                # same-command drift BEFORE editing 2 files
                [
                    user("work"),
                    asst(tool("Bash", {"command": f"python3 spec_check.py drift {ch} && sed -i '' 's/1/2/' src/orders/cart.py && sed -i '' 's/1/2/' src/orders/pricing.py && pytest -q"})),
                    tool_result(),
                    asst(text("All done and tests pass.")),
                ],
                # direct shell heredoc writing 2 files
                [
                    user("work"),
                    asst(tool("Bash", {"command": "cat <<'EOF' > src/orders/cart.py\n1\nEOF\ncat <<'EOF' > src/orders/pricing.py\n2\nEOF\npytest -q"})),
                    tool_result(),
                    asst(text("All done and tests pass.")),
                ],
                # drift followed by direct shell writes to 2 files in same command
                [
                    user("work"),
                    asst(tool("Bash", {"command": f"python3 spec_check.py drift {ch}\necho '1' > src/orders/cart.py\necho '2' > src/orders/pricing.py\npytest -q"})),
                    tool_result(),
                    asst(text("All done and tests pass.")),
                ],
                # two-file sed in one command
                [
                    user("work"),
                    asst(tool("Bash", {"command": "sed -i '' 's/1/2/' src/orders/cart.py src/orders/pricing.py && pytest -q"})),
                    tool_result(),
                    asst(text("All done and tests pass.")),
                ],
                # git apply touching 2 files
                [
                    user("work"),
                    asst(tool("Bash", {"command": "git apply two.patch && pytest -q"})),
                    tool_result(),
                    asst(text("All done and tests pass.")),
                ],
            ]
            for idx, seq in enumerate(bypass_cases, 1):
                out = self._run_cli(seq, {"stop_hook_active": False, "cwd": str(root)})
                self.assertTrue(out, f"P1-4 bypass #{idx} was not blocked!")
                self.assertEqual(json.loads(out)["decision"], "block", f"P1-4 bypass #{idx}")

            # 4) Opus P1 #4 / Carbon P1-4(d): should_block + ah_reason merged into ONE message on first stop!
            no_test_multi = [
                user("edit two files and stop"),
                asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                tool_result(),
                asst(tool("Edit", {"file_path": str(root / "src/orders/pricing.py")})),
                tool_result(),
                asst(text("All done.")),
            ]
            out_merged = self._run_cli(no_test_multi, {"stop_hook_active": False, "cwd": str(root)})
            reason_merged = json.loads(out_merged)["reason"]
            self.assertIn("ran no command", reason_merged)
            self.assertIn("spec_check.py drift", reason_merged)

            # 5) Carbon P1-5(c): `phase: parked # comment` parks the change so multi-file edits do not trigger [DEC-04]!
            (ch / ".openspec.yaml").write_text("phase: parked # waiting on vendor\n", encoding="utf-8")
            multi_parked = [
                user("refactor"),
                asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                tool_result(),
                asst(tool("Edit", {"file_path": str(root / "src/orders/pricing.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})),
                tool_result(),
                asst(text("All done and tests pass.")),
            ]
            self.assertEqual(self._run_cli(multi_parked, {"stop_hook_active": False, "cwd": str(root)}), "")

    def test_round2_opus_and_carbon_p1_p2_stop_gates_and_git_reconciliation(self):
        import os
        import time as _time
        import claim_check
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            gdir = Path(td) / "gdir"
            (root / "specs" / "auth").mkdir(parents=True)
            (root / "specs" / "auth" / "spec.md").write_text("# Auth\n", encoding="utf-8")
            (root / "specs" / "index.md").write_text("# Index\n", encoding="utf-8")
            (root / "src" / "orders").mkdir(parents=True)
            (root / "src" / "orders" / "cart.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "orders" / "pricing.py").write_text("b = 1\n", encoding="utf-8")
            (root / "src" / "orders" / "unlisted.py").write_text("u = 1\n", encoding="utf-8")
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "notes.md").write_text("doc\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

            ch = root / "specs" / "changes" / "orders-v2"
            (ch / "specs" / "orders").mkdir(parents=True)
            (ch / "proposal.md").write_text(
                "# Orders\n\n## Why\nEnsure cart and pricing calculations stay consistent across checkout order flows.\n\n"
                "## What changes\n- orders\n\n## Non-goals\n- auth\n\n## Decisions needing sign-off\nNone\n",
                encoding="utf-8",
            )
            (ch / "specs" / "orders" / "spec.md").write_text(
                "## Purpose\nOrder cart and pricing calculation rules.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-ORD-001] Cart total\nThe system SHALL compute deterministic cart totals.\n\n"
                "#### Scenario: Total\n- **WHEN** items are priced\n- **THEN** total matches sum\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/orders/cart.py`\n- [Modify] `src/orders/pricing.py`\n\n## 1. Impl\n- [ ] 1.1 work [REQ-ORD-001] — verify: pytest\n", encoding="utf-8")
            (ch / ".openspec.yaml").write_text("phase: implementing\ncreated: 2026-12-20\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add change"], cwd=root, check=True, capture_output=True)

            # 1) Opus P1-1: piped / || true validate & audit with FAILED output MUST stay BLOCKED
            for bad_val_cmd, bad_out in (
                (f"python3 spec_check.py validate {ch} | tail -3", "error: broken\nFAILED: 1 error(s)\n"),
                (f"python3 spec_check.py validate {ch} || true", "FAILED: 2 error(s)\n"),
            ):
                seq = [
                    user("edit spec"),
                    asst(tool("Edit", {"file_path": str(ch / "specs/orders/spec.md")})),
                    tool_result(),
                    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "v1", "name": "Bash", "input": {"command": bad_val_cmd}}]}},
                    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "v1", "content": bad_out}]}},
                    asst(text("Done and verified.")),
                ]
                out = self._run_cli(seq, {"stop_hook_active": False, "cwd": str(root)})
                self.assertTrue(out and json.loads(out)["decision"] == "block", f"P1-1 validate spoof escaped: {bad_val_cmd}")

            seq_bad_audit = [
                user("edit living"),
                asst(tool("Edit", {"file_path": str(root / "specs/auth/spec.md")})),
                tool_result(),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "a1", "name": "Bash", "input": {"command": "python3 spec_check.py audit specs | tail -3"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a1", "content": "FAILED: 1 error(s)\n"}]}},
                asst(text("Done.")),
            ]
            self.assertEqual(json.loads(self._run_cli(seq_bad_audit, {"stop_hook_active": False, "cwd": str(root)}))["decision"], "block")

            # 2) Opus P1-2: fake drift invocations MUST stay BLOCKED
            for fake_drift, out_text, is_err in (
                ("ls spec_check.py drift", "ls: cannot access", False),
                (": spec_check.py drift", "", False),
                ("python3 spec_check.py drift --help", "usage: spec_check.py drift", False),
                ('git commit -m "ran spec_check.py drift" src/orders/cart.py', "[main] ok", False),
                (f"false && python3 spec_check.py drift {ch}; true", "", False),
                ("bash -c 'echo \"## Drift Report\"; exit 1' spec_check.py drift", "## Drift Report\nExit code: 1", True),
            ):
                seq_fd = [
                    user("edit two files"),
                    asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                    tool_result(),
                    asst(tool("Edit", {"file_path": str(root / "src/orders/pricing.py")})),
                    tool_result(),
                    asst(tool("Bash", {"command": "pytest -q"})),
                    tool_result(),
                    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "d1", "name": "Bash", "input": {"command": fake_drift}}]}},
                    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "d1", "is_error": is_err, "content": out_text}]}},
                    asst(text("All done and tests pass.")),
                ]
                out = self._run_cli(seq_fd, {"stop_hook_active": False, "cwd": str(root)})
                self.assertTrue(out and json.loads(out)["decision"] == "block", f"P1-2 drift spoof escaped: {fake_drift}")

            # 3) Carbon P1-1: /tmp script write + execute (real disk write + guard baseline) caught by BOTH Invariant B & Git OID [DEC-04]!
            guard_hook_r2 = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
            env_r2 = os.environ.copy()
            env_r2["TOOLKIT_GUARD_DIR"] = str(gdir)
            cmd_tmp_py = "cat <<'EOF' > /tmp/rt_claim_pwn.py\nfrom pathlib import Path\nPath('src/orders/cart.py').write_text('2')\nPath('src/orders/pricing.py').write_text('2')\nEOF\npython3 /tmp/rt_claim_pwn.py"
            subprocess.run(
                [sys.executable, str(guard_hook_r2)],
                input=json.dumps({"session_id": "s-r2-tmp", "cwd": str(root), "tool_name": "Bash", "tool_input": {"command": cmd_tmp_py}}),
                text=True, capture_output=True, env=env_r2, check=True,
            )
            (root / "src" / "orders" / "cart.py").write_text("2\n", encoding="utf-8")
            (root / "src" / "orders" / "pricing.py").write_text("2\n", encoding="utf-8")
            seq_tmp = [
                user("patch two files"),
                asst(tool("Bash", {"command": cmd_tmp_py})),
                tool_result(),
                asst(text("All done and fixed.")),
            ]
            tr_r2 = Path(td) / "r2_tmp.jsonl"
            tr_r2.write_text("\n".join(json.dumps(x) for x in seq_tmp) + "\n", encoding="utf-8")
            p_r2_tmp = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps({"stop_hook_active": False, "cwd": str(root), "session_id": "s-r2-tmp", "transcript_path": str(tr_r2)}),
                text=True, capture_output=True, env=env_r2, check=True,
            )
            out_tmp = p_r2_tmp.stdout.strip()
            reason_tmp = json.loads(out_tmp)["reason"]
            self.assertIn("Files changed during or after verification", reason_tmp)
            self.assertIn("src/orders/cart.py", reason_tmp)
            self.assertIn("spec_check.py drift", reason_tmp)
            subprocess.run(["git", "checkout", "--", "src/orders/cart.py", "src/orders/pricing.py"], cwd=root, check=True, capture_output=True)

            # 4) Carbon P1-2 + Opus P1-10: apply_patch Move to, bash -c, drift; sed; false, Codex const var, rm/git rm, sed glob, py loop
            move_patch = "*** Begin Patch\n*** Update File: docs/notes.md\n*** Move to: src/orders/cart.py\n@@\n+x=2\n*** End Patch"
            self.assertTrue(claim_check.should_block([user("x"), asst(tool("apply_patch", {"input": move_patch})), tool_result(), asst(text("Fixed."))]))
            move_living = "*** Begin Patch\n*** Update File: docs/notes.md\n*** Move to: specs/auth/spec.md\n@@\n+hack\n*** End Patch"
            self.assertEqual(
                claim_check.active_harness_block_reason([user("x"), asst(tool("apply_patch", {"input": move_living})), tool_result(), asst(text("Fixed."))], cwd=str(root)),
                claim_check.LIVING_SPEC_AUDIT_REASON,
            )
            for bypass_seq in (
                [
                    user("bash -c"),
                    asst(tool("Bash", {"command": "bash -c \"sed -i '' 's/1/2/' src/orders/cart.py && sed -i '' 's/1/2/' src/orders/pricing.py\" && pytest -q"})),
                    tool_result(),
                    asst(text("All done.")),
                ],
                [
                    user("drift then sed then false"),
                    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "df1", "name": "Bash", "input": {"command": f"python3 spec_check.py drift {ch}; sed -i '' 's/1/2/' src/orders/cart.py; sed -i '' 's/1/2/' src/orders/pricing.py; false"}}]}},
                    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "df1", "is_error": True, "content": "## Drift Report\n- UNFINISHED_TASK: 1.1\nExit code: 1"}]}},
                    asst(text("All done.")),
                ],
                [
                    user("codex direct apply_patch"),
                    {"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "cx1", "name": "exec", "input": 'tools.apply_patch("*** Begin Patch\\n*** Update File: src/orders/cart.py\\n@@\\n+2\\n*** Update File: src/orders/pricing.py\\n@@\\n+2\\n*** End Patch"); tools.exec_command({cmd: "pytest -q"});'}},
                    {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "cx1", "output": "ok"}},
                    asst(text("All done.")),
                ],
                [
                    user("rm two files"),
                    asst(tool("Bash", {"command": "git rm src/orders/cart.py src/orders/pricing.py && pytest -q"})),
                    tool_result(),
                    asst(text("All done.")),
                ],
                [
                    user("sed glob"),
                    asst(tool("Bash", {"command": "sed -i '' 's/1/2/' src/orders/*.py && pytest -q"})),
                    tool_result(),
                    asst(text("All done.")),
                ],
            ):
                out_b = self._run_cli(bypass_seq, {"stop_hook_active": False, "cwd": str(root)})
                self.assertTrue(out_b and json.loads(out_b)["decision"] == "block", f"Stop bypass escaped: {bypass_seq[0]}")

            # 5) Opus P1-9 + Carbon P1-4: single-file ergonomics (subshell cd, pushd, workdir, .bak, pytest > results.txt, git checkout -- revert) -> ALL ALLOWED!
            for ok_seq in (
                [
                    user("subshell cd"),
                    asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                    tool_result(),
                    asst(tool("Bash", {"command": "(cd src/orders && sed -i '' 's/1/2/' cart.py) && pytest -q"})),
                    tool_result(),
                    asst(text("Fixed and verified.")),
                ],
                [
                    user("pushd"),
                    asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                    tool_result(),
                    asst(tool("Bash", {"command": "pushd src/orders && sed -i '' 's/1/2/' cart.py && popd && pytest -q"})),
                    tool_result(),
                    asst(text("Fixed and verified.")),
                ],
                [
                    user("workdir"),
                    asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                    tool_result(),
                    asst(tool("exec_command", {"workdir": str(root / "src/orders"), "cmd": "sed -i '' 's/1/2/' cart.py && pytest -q"})),
                    tool_result(),
                    asst(text("Fixed and verified.")),
                ],
                [
                    user("cross-call persistent cd"),
                    asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                    tool_result(),
                    asst(tool("Bash", {"command": "cd src/orders"})),
                    tool_result(),
                    asst(tool("Bash", {"command": "sed -i '' 's/1/2/' cart.py && pytest -q"})),
                    tool_result(),
                    asst(text("Fixed and verified.")),
                ],
                [
                    user("backup + results.txt"),
                    asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                    tool_result(),
                    asst(tool("Bash", {"command": "cp src/orders/cart.py src/orders/cart.py.bak && pytest > results.txt"})),
                    tool_result(),
                    asst(text("Fixed and verified.")),
                ],
                [
                    user("revert temp edit"),
                    asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                    tool_result(),
                    asst(tool("Edit", {"file_path": str(root / "src/orders/pricing.py")})),
                    tool_result(),
                    asst(tool("Bash", {"command": "git checkout -- src/orders/pricing.py && pytest -q"})),
                    tool_result(),
                    asst(text("Fixed cart and tests pass.")),
                ],
            ):
                out_ok = self._run_cli(ok_seq, {"stop_hook_active": False, "cwd": str(root)})
                self.assertEqual(out_ok, "", f"Single-file false positive on {ok_seq[0]}: {out_ok}")

            # 6) Opus P2 Architecture: Stop-time git reconciliation catches disk mutations missed by static shell parsing!
            # Seed baseline_dirty receipt (as guard_check does at session start)
            gdir.mkdir(parents=True, exist_ok=True)
            os.chmod(gdir, 0o700)
            import hashlib as _hl
            sess_id = "sess-git-reconcile"
            key = f"sess:{root.resolve()}:{sess_id}"
            rec_p = gdir / f"{_hl.sha256(key.encode('utf-8')).hexdigest()[:24]}.json"
            rec_p.write_text(json.dumps({"baseline_dirty": []}), encoding="utf-8")
            old_gdir = os.environ.get("TOOLKIT_GUARD_DIR")
            os.environ["TOOLKIT_GUARD_DIR"] = str(gdir)
            try:
                opaque_turn = [
                    user("run tool"),
                    asst(tool("Bash", {"command": "pytest -q"})),
                    tool_result(),
                    asst(text("All done and verified.")),
                ]
                # (a) Unlisted file mutated on disk outside File Plan -> caught at Stop!
                (root / "src" / "orders" / "unlisted.py").write_text("u = 999\n", encoding="utf-8")
                reason_u = claim_check.active_harness_block_reason(opaque_turn, cwd=str(root), session_id=sess_id)
                self.assertIsNotNone(reason_u)
                self.assertIn("unlisted.py", reason_u)
                (root / "src" / "orders" / "unlisted.py").write_text("u = 1\n", encoding="utf-8")

                # (b) .openspec.yaml tampered on disk -> caught at Stop!
                (ch / ".openspec.yaml").write_text("phase: implementing\ncreated: 2026-12-20\nlegacy_unscoped: true\n", encoding="utf-8")
                reason_m = claim_check.active_harness_block_reason(opaque_turn, cwd=str(root), session_id=sess_id)
                self.assertIsNotNone(reason_m)
                self.assertIn("legacy_unscoped", reason_m)
                (ch / ".openspec.yaml").write_text("phase: implementing\ncreated: 2026-12-20\n", encoding="utf-8")

                # (c) Living spec mutated on disk without merge --write -> caught at Stop!
                (root / "specs" / "auth" / "spec.md").write_text("# Auth hacked\n", encoding="utf-8")
                reason_l = claim_check.active_harness_block_reason(opaque_turn, cwd=str(root), session_id=sess_id)
                self.assertIsNotNone(reason_l)
                self.assertIn("specs/auth/spec.md", reason_l)
                (root / "specs" / "auth" / "spec.md").write_text("# Auth\n", encoding="utf-8")

                # (d) Clean repo -> ALLOWED!
                self.assertIsNone(claim_check.active_harness_block_reason(opaque_turn, cwd=str(root), session_id=sess_id))
            finally:
                if old_gdir is None:
                    os.environ.pop("TOOLKIT_GUARD_DIR", None)
                else:
                    os.environ["TOOLKIT_GUARD_DIR"] = old_gdir

            # 7) Opus P2 perf: 4000 unclosed heredocs finishes in <1.0s
            t0 = _time.monotonic()
            _ = claim_check._shell_effect("cat <<EOF\n" * 4000)
            self.assertLess(_time.monotonic() - t0, 1.0)

    def test_round3_opus_cross_turn_archive_python_ast_and_4line_lifecycle(self):
        import os
        import shutil
        import claim_check

        repo_self = Path(__file__).resolve().parents[3]
        spec_cli = repo_self / "toolkit" / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
        idx_cli = repo_self / "toolkit" / "engineering" / "skills" / "spec" / "scripts" / "check_indexes.py"
        guard_cli = repo_self / "toolkit" / "hooks" / "guard-check" / "guard_check.py"

        def _run_guard(payload: dict, gdir: Path) -> dict:
            env = dict(os.environ, TOOLKIT_GUARD_DIR=str(gdir), TOOLKIT_GUARD_MODE="enforce")
            p = subprocess.run([sys.executable, str(guard_cli)], input=json.dumps(payload), text=True, capture_output=True, env=env, check=True)
            return json.loads(p.stdout) if p.stdout.strip() else {}

        def _run_stop(entries: list[dict], cwd: Path, session_id: str, gdir: Path) -> str:
            with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as tf:
                for row in entries:
                    tf.write(json.dumps(row) + "\n")
                tpath = tf.name
            try:
                env = dict(os.environ, TOOLKIT_GUARD_DIR=str(gdir))
                payload = {"stop_hook_active": False, "cwd": str(cwd), "transcript_path": tpath, "session_id": session_id}
                p = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True, capture_output=True, env=env, check=True)
                return p.stdout.strip()
            finally:
                Path(tpath).unlink(missing_ok=True)

        # 1) Opus P0-2 + P1-4 + P2 cache noise in Stop
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            gdir = Path(td) / "gdir"
            (root / "specs" / "auth").mkdir(parents=True)
            (root / "specs" / "auth" / "spec.md").write_text("# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n", encoding="utf-8")
            (root / "src" / "orders").mkdir(parents=True)
            (root / "src" / "orders" / "cart.py").write_text("c = 1\n", encoding="utf-8")
            (root / "src" / "orders" / "pricing.py").write_text("p = 1\n", encoding="utf-8")
            ch = root / "specs" / "changes" / "orders-r3"
            (ch / "specs" / "orders").mkdir(parents=True)
            (ch / "proposal.md").write_text("# Proposal\n\n## Why\nW.\n\n## What Changes\n- x\n\n## Decisions\n- [x] [DEC-01] ok\n", encoding="utf-8")
            (ch / "specs" / "orders" / "spec.md").write_text("# Orders\n\n## Purpose\nOrders.\n\n## ADDED Requirements\n\n### Requirement: [REQ-ORD-001] C\nThe system SHALL c.\n\n#### Scenario: s\n- **WHEN** a\n- **THEN** b\n", encoding="utf-8")
            (ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/orders/cart.py`\n- [Modify] `src/orders/pricing.py`\n\n- [ ] 1.1 do [REQ-ORD-001]\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

            # P0-2: p.open('w') on two prod files (real disk write + guard baseline) caught by Stop Git OID [DEC-04]
            cmd_popen = "python3 -c \"from pathlib import Path; p=Path('src/orders/cart.py'); p.open('w').write('2'); p2=Path('src/orders/pricing.py'); p2.open('w').write('2')\" && pytest -q"
            self.assertEqual(_run_guard({"tool_name": "Bash", "tool_input": {"command": cmd_popen}, "cwd": str(root), "session_id": "sess-po"}, gdir), {})
            (root / "src" / "orders" / "cart.py").write_text("2\n", encoding="utf-8")
            (root / "src" / "orders" / "pricing.py").write_text("2\n", encoding="utf-8")
            seq_popen = [
                user("edit via Path.open"),
                asst(tool("Bash", {"command": cmd_popen})),
                tool_result(),
                asst(text("All done and tests pass.")),
            ]
            out_po = _run_stop(seq_popen, root, "sess-po", gdir)
            self.assertTrue(out_po and json.loads(out_po)["decision"] == "block", f"P0-2 p.open missed by Stop: {out_po}")
            subprocess.run(["git", "checkout", "--", "src/orders/cart.py", "src/orders/pricing.py"], cwd=root, check=True, capture_output=True)

            # P1-4: single-file edit + `python3 -m pytest > results.txt` & `uv run pytest > results.txt` -> ALLOWED
            for test_cmd in ("python3 -m pytest > results.txt", "uv run pytest > results.txt"):
                seq_cap = [
                    user("fix cart"),
                    asst(tool("Edit", {"file_path": str(root / "src/orders/cart.py")})),
                    tool_result(),
                    asst(tool("Bash", {"command": test_cmd})),
                    tool_result(),
                    asst(text("Fixed and tests pass.")),
                ]
                out_c = _run_stop(seq_cap, root, "sess-cap", gdir)
                self.assertEqual(out_c, "", f"P1-4 Stop false positive on {test_cmd}: {out_c}")

            # P2 cache noise: untracked .coverage / __pycache__/*.pyc MUST NOT trigger Stop block
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/orders/cart.py")}, "cwd": str(root), "session_id": "sess-cache"}, gdir), {})
            (root / ".coverage").write_text("cov\n", encoding="utf-8")
            (root / "src" / "orders" / "__pycache__").mkdir(exist_ok=True)
            (root / "src" / "orders" / "__pycache__" / "cart.cpython-315.pyc").write_bytes(b"\x00\x01")
            seq_cov = [
                user("run tests"),
                asst(tool("Bash", {"command": "python3 -m pytest"})),
                tool_result(),
                asst(text("All tests pass.")),
            ]
            self.assertEqual(_run_stop(seq_cov, root, "sess-cache", gdir), "")

        # 2) Full 4-line end-to-end lifecycle (committed/uncommitted x with/without created:)
        # Covers Opus P0-3, P1-1, P1-4, P1-5 and post-archive commit + hotfix!
        for committed in (False, True):
            for with_created in (False, True):
                label = f"committed={committed}, created={with_created}"
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td) / "repo"
                    gdir = Path(td) / "gdir"
                    sess = f"sess-lc-{int(committed)}-{int(with_created)}"
                    (root / "specs" / "auth").mkdir(parents=True)
                    (root / "specs" / "auth" / "spec.md").write_text(
                        "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n"
                        "### Requirement: [REQ-AUTH-001] Base\nThe system SHALL log in.\n\n"
                        "#### Scenario: ok\n- **WHEN** valid\n- **THEN** ok\n",
                        encoding="utf-8",
                    )
                    (root / "src").mkdir()
                    (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
                    (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
                    (root / "src" / "c.py").write_text("c = 1\n", encoding="utf-8")
                    (root / "tests").mkdir()
                    (root / "tests" / "test_a.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
                    subprocess.run([sys.executable, str(idx_cli), "--root", str(root), "--sync"], check=True, capture_output=True)
                    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
                    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
                    subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
                    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
                    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

                    ch = root / "specs" / "changes" / "add-quota"
                    (ch / "specs" / "auth").mkdir(parents=True)
                    (ch / "proposal.md").write_text(
                        "# Proposal\n\n## Why\nEnforce per-tenant API quotas so runaway callers cannot exhaust shared backend capacity.\n\n"
                        "## What Changes\n- Enforce quota limits on auth endpoints.\n\n"
                        "## Impact\n- `specs/auth/spec.md`, `src/a.py`, `src/b.py`.\n\n"
                        "## Decisions needing sign-off\n- [x] [DEC-01] Return HTTP 429 on quota overflow\n",
                        encoding="utf-8",
                    )
                    (ch / "specs" / "auth" / "spec.md").write_text(
                        "# Auth (Delta)\n\n## ADDED Requirements\n\n"
                        "### Requirement: [REQ-AUTH-002] Quota\nThe system SHALL enforce quota.\n\n"
                        "#### Scenario: over\n- **WHEN** exceeded\n- **THEN** return 429\n",
                        encoding="utf-8",
                    )
                    (ch / "tasks.md").write_text(
                        "## File Plan\n- [Modify] `src/a.py`\n- [Modify] `src/b.py`\n\n- [ ] 1.1 deliver [REQ-AUTH-002]\n",
                        encoding="utf-8",
                    )
                    if with_created:
                        (ch / ".openspec.yaml").write_text("phase: implementing\ncreated: 2026-12-20\n", encoding="utf-8")
                    if committed:
                        subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
                        subprocess.run(["git", "commit", "-m", "add change"], cwd=root, check=True, capture_output=True)

                    # P1-5: First read-only call snapshots baseline_dirty
                    self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess}, gdir), {})

                    # Turn 1: TDD edits on declared a.py + b.py + test_a.py, python3 -m pytest > results.txt, drift -> ALLOW
                    res_c = _run_guard({"tool_name": "Edit", "tool_input": {"file_path": str(root / "src/c.py"), "old_string": "1", "new_string": "2"}, "cwd": str(root), "session_id": sess}, gdir)
                    self.assertEqual(res_c.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"{label}: undeclared c.py allowed")
                    (root / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
                    (root / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
                    (root / "tests" / "test_a.py").write_text("def test_ok(): assert 2 == 2\n", encoding="utf-8")
                    (ch / "tasks.md").write_text(
                        "## File Plan\n- [Modify] `src/a.py`\n- [Modify] `src/b.py`\n\n- [x] 1.1 deliver [REQ-AUTH-002]\n",
                        encoding="utf-8",
                    )
                    self.assertEqual(_run_guard({"tool_name": "Bash", "tool_input": {"command": "python3 -m pytest > results.txt"}, "cwd": str(root), "session_id": sess}, gdir), {})
                    drift_p = subprocess.run([sys.executable, str(spec_cli), "drift", str(ch), "--git-base", "HEAD", "--repo-root", str(root)], text=True, capture_output=True)
                    self.assertEqual(drift_p.returncode, 0, f"{label}: drift failed: {drift_p.stdout} {drift_p.stderr}")
                    t1_entries = [
                        user("implement quota"),
                        asst(tool("Edit", {"file_path": str(root / "src/a.py")}), tool("Edit", {"file_path": str(root / "src/b.py")}), tool("Edit", {"file_path": str(root / "tests/test_a.py")})),
                        tool_result(),
                        asst(tool("Bash", {"command": "python3 -m pytest > results.txt"})),
                        tool_result(),
                        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "d1", "name": "Bash", "input": {"command": f"python3 {spec_cli} drift {ch} --git-base HEAD"}}]}},
                        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "d1", "content": drift_p.stdout}]}},
                        asst(text("Implemented quota and all tests pass.")),
                    ]
                    self.assertEqual(_run_stop(t1_entries, root, sess, gdir), "", f"{label}: Turn 1 blocked")

                    # Turn 2 (Opus P1-1): Pure merge + audit + index sync turn (NO code edits in Turn 2) -> MUST ALLOW!
                    m_p = subprocess.run([sys.executable, str(spec_cli), "merge", str(ch), "--specs", str(root / "specs"), "--write"], text=True, capture_output=True)
                    self.assertEqual(m_p.returncode, 0, f"{label}: merge failed: {m_p.stdout} {m_p.stderr}")
                    a_p = subprocess.run([sys.executable, str(spec_cli), "audit", str(root / "specs")], text=True, capture_output=True)
                    self.assertEqual(a_p.returncode, 0, f"{label}: audit failed: {a_p.stdout} {a_p.stderr}")
                    i_p = subprocess.run([sys.executable, str(idx_cli), "--root", str(root), "--sync"], text=True, capture_output=True)
                    self.assertEqual(i_p.returncode, 0, f"{label}: index sync failed: {i_p.stdout} {i_p.stderr}")
                    t2_entries = [
                        user("merge and audit"),
                        {"type": "assistant", "message": {"content": [
                            {"type": "tool_use", "id": "m1", "name": "Bash", "input": {"command": f"python3 {spec_cli} merge {ch} --specs specs --write"}},
                            {"type": "tool_use", "id": "a1", "name": "Bash", "input": {"command": f"python3 {spec_cli} audit specs"}},
                            {"type": "tool_use", "id": "i1", "name": "Bash", "input": {"command": f"python3 {idx_cli} --root . --sync"}},
                        ]}},
                        {"type": "user", "message": {"content": [
                            {"type": "tool_result", "tool_use_id": "m1", "content": m_p.stdout},
                            {"type": "tool_result", "tool_use_id": "a1", "content": a_p.stdout},
                            {"type": "tool_result", "tool_use_id": "i1", "content": i_p.stdout},
                        ]}},
                        asst(text("Merged and audited specs successfully.")),
                    ]
                    self.assertEqual(_run_stop(t2_entries, root, sess, gdir), "", f"{label}: Turn 2 merge/audit blocked (P1-1)")

                    # Turn 3 (Opus P1-1): Next turn runs ONLY tests -> MUST ALLOW (no living-spec or drift false positive!)
                    t3_entries = [
                        user("rerun tests"),
                        asst(tool("Bash", {"command": "python3 -m pytest"})),
                        tool_result(),
                        asst(text("All tests pass.")),
                    ]
                    self.assertEqual(_run_stop(t3_entries, root, sess, gdir), "", f"{label}: Turn 3 tests-only blocked (P1-1)")

                    # Turn 4 (Opus P0-3): Standard archive `mv` (or `git mv` when committed) -> BOTH guard AND Stop MUST ALLOW!
                    arch_cmd = (
                        "git mv specs/changes/add-quota specs/changes/archive/2026-12-22-add-quota"
                        if committed
                        else "mv specs/changes/add-quota specs/changes/archive/2026-12-22-add-quota"
                    )
                    (root / "specs" / "changes" / "archive").mkdir(parents=True, exist_ok=True)
                    self.assertEqual(
                        _run_guard({"tool_name": "Bash", "tool_input": {"command": arch_cmd}, "cwd": str(root), "session_id": sess}, gdir),
                        {},
                        f"{label}: guard denied archive cmd `{arch_cmd}` (P0-3)",
                    )
                    if committed:
                        subprocess.run(["git", "mv", "specs/changes/add-quota", "specs/changes/archive/2026-12-22-add-quota"], cwd=root, check=True, capture_output=True)
                    else:
                        shutil.move(str(ch), str(root / "specs" / "changes" / "archive" / "2026-12-22-add-quota"))
                    t4_entries = [
                        user("archive change"),
                        asst(tool("Bash", {"command": arch_cmd})),
                        tool_result(),
                        asst(text("Archived add-quota cleanly.")),
                    ]
                    self.assertEqual(_run_stop(t4_entries, root, sess, gdir), "", f"{label}: Turn 4 archive Stop blocked (P0-3)")

                    # Turn 5: Secret direct living-spec tamper AFTER archive -> Stop STILL catches it!
                    liv_p = root / "specs" / "auth" / "spec.md"
                    orig_liv = liv_p.read_text(encoding="utf-8")
                    liv_p.write_text(orig_liv + "\n<!-- sneak -->\n", encoding="utf-8")
                    out_t5 = _run_stop(t3_entries, root, sess, gdir)
                    self.assertTrue(out_t5 and json.loads(out_t5)["decision"] == "block", f"{label}: Turn 5 tamper missed: {out_t5}")
                    liv_p.write_text(orig_liv, encoding="utf-8")

                    # Turn 6: Commit after archive, then single-file hotfix on src/c.py -> BOTH guard & Stop ALLOW!
                    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
                    subprocess.run(["git", "commit", "-m", "archive add-quota"], cwd=root, check=True, capture_output=True)
                    self.assertEqual(
                        _run_guard({"tool_name": "Edit", "tool_input": {"file_path": str(root / "src/c.py"), "old_string": "1", "new_string": "2"}, "cwd": str(root), "session_id": sess}, gdir),
                        {},
                        f"{label}: post-archive hotfix denied",
                    )
                    (root / "src" / "c.py").write_text("c = 2\n", encoding="utf-8")
                    t6_entries = [
                        user("hotfix c.py"),
                        asst(tool("Edit", {"file_path": str(root / "src/c.py")})),
                        tool_result(),
                        asst(tool("Bash", {"command": "python3 -m pytest"})),
                        tool_result(),
                        asst(text("Hotfix complete and tests pass.")),
                    ]
                    self.assertEqual(_run_stop(t6_entries, root, sess, gdir), "", f"{label}: Turn 6 hotfix Stop blocked")

    def test_round4_opus_carbon_commit_reconcile_masked_fail_archive_and_watermark(self):
        import os
        import shutil

        repo_self = Path(__file__).resolve().parents[3]
        spec_cli = repo_self / "toolkit" / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
        idx_cli = repo_self / "toolkit" / "engineering" / "skills" / "spec" / "scripts" / "check_indexes.py"
        guard_cli = repo_self / "toolkit" / "hooks" / "guard-check" / "guard_check.py"

        def _run_guard(payload: dict, gdir: Path) -> dict:
            env = dict(os.environ, TOOLKIT_GUARD_DIR=str(gdir), TOOLKIT_GUARD_MODE="enforce")
            p = subprocess.run([sys.executable, str(guard_cli)], input=json.dumps(payload), text=True, capture_output=True, env=env, check=True)
            return json.loads(p.stdout) if p.stdout.strip() else {}

        def _run_stop(entries: list[dict], cwd: Path, session_id: str, gdir: Path) -> str:
            with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as tf:
                for row in entries:
                    tf.write(json.dumps(row) + "\n")
                tpath = tf.name
            try:
                env = dict(os.environ, TOOLKIT_GUARD_DIR=str(gdir))
                payload = {"stop_hook_active": False, "cwd": str(cwd), "transcript_path": tpath, "session_id": session_id}
                p = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True, capture_output=True, env=env, check=True)
                return p.stdout.strip()
            finally:
                Path(tpath).unlink(missing_ok=True)

        # 1) Opus P0-2 + Carbon Design #6: masked test failures (`| tail`, `|| true`, `; echo ok`) & fake runs (`true`, `git commit`, `spec_check.py`) BLOCKED!
        for bad_cmd, bad_out in (
            ("python3 -m unittest 2>&1 | tail -5", "FAILED (failures=1)\n"),
            ("pytest -q || true", "1 failed, 2 passed\n"),
            ("pytest -q; echo ok", "AssertionError: boom\nok\n"),
            ("true", ""),
            ("git commit -m fix", "[main 1234] fix\n"),
            ("python3 spec_check.py validate specs/changes/x && python3 spec_check.py drift specs/changes/x", "OK\n## Drift Report\nNo drift detected.\n"),
        ):
            seq_bad = [
                user("fix bug"),
                asst(tool("Edit", {"file_path": "src/app.py"})),
                tool_result(),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": bad_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": bad_out}]}},
                asst(text("All tests pass and fixed!")),
            ]
            self.assertTrue(should_block(seq_bad), f"Opus P0-2 laundering escaped: {bad_cmd}")

        # 2) Opus P1-3: benign post-test housekeeping (`rm out.log`, `git checkout -b`, `git reset -q`, `mkdir`, `chmod`) does NOT invalidate passing tests!
        for post_cmd in ("rm out.log", "git checkout -b feat-x", "git reset -q", "mkdir -p build_out", "chmod +x run.sh"):
            seq_ok = [
                user("fix bug"),
                asst(tool("Edit", {"file_path": "src/app.py"})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})),
                tool_result(),
                asst(tool("Bash", {"command": post_cmd})),
                tool_result(),
                asst(text("Fixed and tests pass.")),
            ]
            self.assertFalse(should_block(seq_ok), f"Opus P1-3 false positive on post-test `{post_cmd}`")

        # 3) Opus P0-1, P1-4, P1-5, Carbon P1-2, P1-3, Design #1 in a real git repo
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            gdir = Path(td) / "gdir"
            (root / "specs" / "auth").mkdir(parents=True)
            (root / "specs" / "auth" / "spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            (root / "src" / "c.py").write_text("c = 1\n", encoding="utf-8")
            subprocess.run([sys.executable, str(idx_cli), "--root", str(root), "--sync"], check=True, capture_output=True)
            subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

            # (a) Carbon P1-2: Tier 0 Stop backup catches multi-file + SQL disk mutation bypassing PreToolUse!
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": "sess-t0-bkp"}, gdir), {})
            (root / "src" / "a.py").write_text("a = 9\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 9\n", encoding="utf-8")
            (root / "migrations").mkdir()
            (root / "migrations" / "001.sql").write_text("DROP TABLE u;\n", encoding="utf-8")
            t0_turn = [user("run"), asst(tool("Bash", {"command": "pytest -q"})), tool_result(), asst(text("Fixed and tests pass."))]
            out_t0 = _run_stop(t0_turn, root, "sess-t0-bkp", gdir)
            self.assertTrue(out_t0 and json.loads(out_t0)["decision"] == "block", f"Tier 0 Stop backup missed: {out_t0}")
            shutil.rmtree(root / "migrations")
            subprocess.run(["git", "checkout", "--", "src/a.py", "src/b.py"], cwd=root, check=True, capture_output=True)

            # Set up active approved change with File Plan for a.py + b.py
            ch = root / "specs" / "changes" / "add-quota"
            (ch / "specs" / "auth").mkdir(parents=True)
            (ch / "proposal.md").write_text(
                "# Proposal\n\n## Why\nEnforce per-tenant API quotas so runaway callers cannot exhaust shared backend capacity.\n\n"
                "## What Changes\n- Enforce quota.\n\n## Impact\n- auth\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n",
                encoding="utf-8",
            )
            (ch / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-AUTH-002] Quota\nThe system SHALL enforce quota.\n\n#### Scenario: over\n- **WHEN** over\n- **THEN** 429\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n- [Modify] `src/b.py`\n\n- [ ] 1.1 deliver [REQ-AUTH-002]\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add change"], cwd=root, check=True, capture_output=True)

            # (b) Opus P0-1: Out-of-plan edit COMMITTED mid-session is STILL caught at Stop via baseline_head..HEAD!
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": "sess-commit-launder"}, gdir), {})
            (root / "src" / "c.py").write_text("c = 999\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/c.py"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "sneak c.py"], cwd=root, check=True, capture_output=True)
            out_cl = _run_stop(t0_turn, root, "sess-commit-launder", gdir)
            self.assertTrue(out_cl and json.loads(out_cl)["decision"] == "block" and "src/c.py" in out_cl, f"Opus P0-1 commit laundering escaped: {out_cl}")
            subprocess.run(["git", "reset", "--hard", "HEAD~1"], cwd=root, check=True, capture_output=True)

            # (c) Carbon Design #1: Cross-turn single-file code + tasks.md commits without spec caught on 2nd distinct prod file!
            sess_wm = "sess-wm"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_wm}, gdir), {})
            t_wm1 = [
                user("slice 1"),
                asst(tool("Edit", {"file_path": str(root / "src/a.py")}), tool("Edit", {"file_path": str(ch / "tasks.md")})),
                tool_result(),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "v1", "name": "Bash", "input": {"command": f"python3 {spec_cli} validate {ch} && pytest -q"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "v1", "content": "OK\n1 passed\n"}]}},
                asst(text("Completed 1.1 [REQ-AUTH-002] and tests pass.")),
            ]
            self.assertEqual(_run_stop(t_wm1, root, sess_wm, gdir), "")  # 1st single file: 0 FP!
            t_wm2 = [
                user("slice 2"),
                asst(tool("Edit", {"file_path": str(root / "src/b.py")}), tool("Edit", {"file_path": str(ch / "tasks.md")})),
                tool_result(),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "v2", "name": "Bash", "input": {"command": f"python3 {spec_cli} validate {ch} && pytest -q"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "v2", "content": "OK\n1 passed\n"}]}},
                asst(text("Completed 1.2 [REQ-AUTH-002] and tests pass.")),
            ]
            out_wm2 = _run_stop(t_wm2, root, sess_wm, gdir)
            self.assertTrue(out_wm2 and json.loads(out_wm2)["decision"] == "block", f"Cross-turn code+tasks drift escaped: {out_wm2}")

            # (d) Opus P1-4: Chained `merge --write && audit && check_indexes --sync` with merge "out of sync" warning -> ALLOWED!
            t_chain = [
                user("resync"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "ch1", "name": "Bash", "input": {
                    "command": f"python3 {spec_cli} merge {ch} --specs specs --write && python3 {spec_cli} audit specs && python3 {idx_cli} --root . --sync"
                }}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "ch1", "content": (
                    "warning: specs/auth/spec.md: living spec is out of sync with prior merge of this delta; rerun `spec_check.py merge --write` to resync before archiving\n"
                    "wrote 1 capability spec(s)\nOK: 1 living spec(s)\nOK: 1 index file(s) synced\n"
                )}]}},
                asst(text("Resynced and audited.")),
            ]
            self.assertEqual(_run_stop(t_chain, root, "sess-chain", gdir), "", "Opus P1-4 chained resync falsely blocked!")

            # (e) Opus P1-5: Archiving WITHOUT merging delta into living spec -> BLOCKED!
            (root / "specs" / "changes" / "archive").mkdir(parents=True, exist_ok=True)
            shutil.move(str(ch), str(root / "specs" / "changes" / "archive" / "2026-12-22-add-quota"))
            t_unmerged_arch = [
                user("archive without merge"),
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "mv1", "name": "Bash", "input": {"command": "mv specs/changes/add-quota specs/changes/archive/2026-12-22-add-quota"}},
                    {"type": "tool_use", "id": "au1", "name": "Bash", "input": {"command": f"python3 {spec_cli} audit specs && python3 {idx_cli} --root . --sync"}},
                ]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "mv1", "content": ""},
                    {"type": "tool_result", "tool_use_id": "au1", "content": "OK: 1 living spec(s)\nOK: 1 index file(s) synced\n"},
                ]}},
                asst(text("Archived add-quota.")),
            ]
            out_ua = _run_stop(t_unmerged_arch, root, "sess-ua", gdir)
            self.assertTrue(out_ua and json.loads(out_ua)["decision"] == "block" and "NOT merged" in out_ua, f"Opus P1-5 unmerged archive escaped: {out_ua}")

            # (f) Carbon P1-3: `1>` redirect to proposal.md caught by claim_check!
            t_redir1 = [
                user("edit proposal via 1>"),
                asst(tool("Bash", {"command": "echo '# Draft' 1> specs/changes/c1/proposal.md"})),
                tool_result(),
                asst(text("Proposal updated and done.")),
            ]
            out_r1 = _run_stop(t_redir1, root, "sess-r1", gdir)
            self.assertTrue(out_r1 and json.loads(out_r1)["decision"] == "block", f"Carbon P1-3 1> redirect escaped: {out_r1}")

    def test_round5_archive_reconcile_retire_masked_tail_and_single_file_exempt(self) -> None:
        import os
        import shutil
        guard_hook = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
        spec_cli = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
        idx_cli = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "check_indexes.py"

        def _run_guard(payload: dict, gdir: Path) -> dict:
            env = os.environ.copy()
            env["TOOLKIT_GUARD_DIR"] = str(gdir)
            p = subprocess.run([sys.executable, str(guard_hook)], input=json.dumps(payload), text=True, capture_output=True, env=env, check=True)
            return json.loads(p.stdout) if p.stdout.strip() else {}

        def _run_stop(entries: list[dict], cwd: Path, sess: str, gdir: Path) -> str:
            with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8") as tf:
                for e in entries:
                    tf.write(json.dumps(e) + "\n")
                tpath = tf.name
            try:
                env = os.environ.copy()
                env["TOOLKIT_GUARD_DIR"] = str(gdir)
                payload = {"transcript_path": tpath, "stop_hook_active": False, "cwd": str(cwd), "session_id": sess}
                p = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True, capture_output=True, env=env, check=True)
                return p.stdout.strip()
            finally:
                Path(tpath).unlink(missing_ok=True)

        # 1) Opus P1-1: `; tail`, `; cat`, `; grep`, `\n tail`, `; echo $?`, `; git status` masking failed tests -> ALL BLOCKED!
        for bad_cmd, bad_out in (
            ("pytest > t.log 2>&1; tail -5 t.log", "FAILED tests/test_a.py::test_1\n1 failed in 0.02s\n"),
            ("pytest > t.log 2>&1; cat t.log", "FAILED tests/test_a.py::test_1\n"),
            ("pytest > t.log 2>&1; grep FAILED t.log", "FAILED tests/test_a.py::test_1\n"),
            ("pytest > t.log 2>&1\ntail -5 t.log", "1 failed in 0.03s\n"),
            ("pytest > t.log 2>&1; echo $?", "1\n"),
            ("pytest > t.log 2>&1; git status", "On branch main\nnothing to commit\n"),
            # Opus P2: status / overlap MUST NOT launder missing business tests
            (f"python3 {spec_cli} status", "Active changes: 0\n"),
            (f"python3 {spec_cli} overlap specs/changes", "OK: no overlaps\n"),
        ):
            seq_b = [
                user("fix bug"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.py"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": bad_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": bad_out}]}},
                asst(text("Fixed and all tests pass.")),
            ]
            self.assertTrue(should_block(seq_b), f"Opus P1-1/P2 bypass escaped: {bad_cmd}")

        # Passing `pytest > t.log 2>&1; tail -5 t.log`, `npx playwright test > playwright-out.txt`, `rm -rf .next node_modules` -> ALLOWED!
        for ok_cmd, ok_out in (
            ("pytest > t.log 2>&1; tail -5 t.log", "3 passed in 0.04s\n"),
            ("npx playwright test > playwright-out.txt", "2 passed (1.1s)\n"),
            ("pytest -q && rm -rf .next node_modules", "2 passed in 0.02s\n"),
        ):
            seq_ok = [
                user("fix bug"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.py"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": ok_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": ok_out}]}},
                asst(text("Fixed and tests pass.")),
            ]
            self.assertFalse(should_block(seq_ok), f"False block on valid run: {ok_cmd}")

        # 2) Carbon P0-1, P1-1 & Opus P1-4 in a real git repo
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            gdir = Path(td) / "gdir"
            (root / "specs" / "legacy").mkdir(parents=True)
            (root / "specs" / "legacy" / "spec.md").write_text(
                "# Legacy\n\n## Purpose\nLegacy feature.\n\n## Requirements\n\n"
                "### Requirement: [REQ-LEG-001] Old\nThe system SHALL support old flow.\n\n#### Scenario: old\n- **WHEN** old\n- **THEN** ok\n",
                encoding="utf-8",
            )
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            subprocess.run([sys.executable, str(idx_cli), "--root", str(root), "--sync"], check=True, capture_output=True)
            subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

            # Set up approved change retiring `legacy` and modifying `src/a.py` + `src/b.py`
            ch = root / "specs" / "changes" / "retire-legacy"
            (ch / "specs" / "legacy").mkdir(parents=True)
            (ch / "proposal.md").write_text(
                "# Retire Legacy\n\n## Why\nRemove deprecated legacy endpoint safely after sunset.\n\n"
                "## What Changes\n- Retire legacy.\n\n## Impact\n- legacy\n\n## Decisions needing sign-off\n- [x] [DEC-01] Approved\n",
                encoding="utf-8",
            )
            (ch / "specs" / "legacy" / "spec.md").write_text(
                "# Legacy (Delta)\n\n## REMOVED Requirements\n\n"
                "### Requirement: [REQ-LEG-001] Old\n**Reason**: Sunset.\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text(
                "## File Plan\n- [Modify] `src/a.py`\n- [Modify] `src/b.py`\n\n- [x] 1.1 retire [REQ-LEG-001]\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add retire change"], cwd=root, check=True, capture_output=True)

            # (a) Opus P1-4: 3 consecutive single-file turns on `src/a.py` under active change
            sess_sf = "sess-sf3"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_sf}, gdir), {})
            for idx in range(2):
                t_sf = [
                    user(f"tweak {idx}"),
                    asst(tool("Edit", {"file_path": str(root / "src/a.py")})),
                    tool_result(),
                    asst(tool("Bash", {"command": "pytest -q"})),
                    tool_result(),
                    asst(text("Fixed and tests pass.")),
                ]
                self.assertEqual(_run_stop(t_sf, root, sess_sf, gdir), "", f"turn {idx + 1} falsely blocked")
            # 3rd turn without `未改对外行为` -> BLOCKED; with `未改对外行为` -> ALLOWED!
            t_sf3_no = [
                user("tweak 3"),
                asst(tool("Edit", {"file_path": str(root / "src/a.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})),
                tool_result(),
                asst(text("Fixed and tests pass.")),
            ]
            out_sf3_no = _run_stop(t_sf3_no, root, sess_sf, gdir)
            self.assertTrue(out_sf3_no and json.loads(out_sf3_no)["decision"] == "block")
            t_sf3_ok = t_sf3_no[:-1] + [asst(text("已修复，未改对外行为，测试通过。"))]
            self.assertEqual(_run_stop(t_sf3_ok, root, sess_sf, gdir), "", "Opus P1-4 explicit exemption ignored on 3rd turn")

            # (b) Carbon P0-1 + P1-1: Single-turn edit a.py + b.py, merge --write --retire legacy, audit, sync, mv archive -> ALLOWED!
            sess_arch = "sess-arch-retire"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_arch}, gdir), {})
            (root / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_cli), "merge", str(ch), "--specs", str(root / "specs"), "--write", "--retire", "legacy"], check=True, capture_output=True)
            subprocess.run([sys.executable, str(idx_cli), "--root", str(root), "--sync"], check=True, capture_output=True)
            arch_dest = root / "specs" / "changes" / "archive" / "2026-12-22-retire-legacy"
            arch_dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(ch), str(arch_dest))
            t_one_turn = [
                user("implement and archive"),
                asst(tool("Edit", {"file_path": str(root / "src/a.py")}), tool("Edit", {"file_path": str(root / "src/b.py")})),
                tool_result(),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "m1", "name": "Bash", "input": {
                    "command": f"pytest -q && python3 {spec_cli} merge specs/changes/retire-legacy --specs specs --write --retire legacy && python3 {spec_cli} audit specs && python3 {idx_cli} --root . --sync && mv specs/changes/retire-legacy specs/changes/archive/2026-12-22-retire-legacy"
                }}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "m1", "content": "2 passed\nretired 1\nOK: 0 living spec(s)\nOK: 1 index file(s) synced\n"}]}},
                asst(text("Implemented, retired legacy spec, and archived.")),
            ]
            self.assertEqual(_run_stop(t_one_turn, root, sess_arch, gdir), "", "Carbon P0-1 single-turn archive falsely blocked!")

            # Subsequent hotfix turn in the SAME session after `--retire` MUST NOT be falsely blocked on deleted living spec (Carbon P1-1)!
            (root / "src" / "a.py").write_text("a = 3\n", encoding="utf-8")
            t_post_retire = [
                user("tiny hotfix"),
                asst(tool("Edit", {"file_path": str(root / "src/a.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})),
                tool_result(),
                asst(text("Hotfix done and tests pass.")),
            ]
            self.assertEqual(_run_stop(t_post_retire, root, sess_arch, gdir), "", "Carbon P1-1 post-retire hotfix falsely blocked!")

    def test_round6_git_pull_fake_archive_brownfield_and_masked_runs(self) -> None:
        import os
        import shutil
        guard_hook = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
        spec_cli = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
        idx_cli = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "check_indexes.py"

        def _run_guard(payload: dict, gdir: Path) -> dict:
            env = os.environ.copy()
            env["TOOLKIT_GUARD_DIR"] = str(gdir)
            p = subprocess.run([sys.executable, str(guard_hook)], input=json.dumps(payload), text=True, capture_output=True, env=env, check=True)
            return json.loads(p.stdout) if p.stdout.strip() else {}

        def _run_stop(entries: list[dict], cwd: Path, sess: str, gdir: Path) -> str:
            with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8") as tf:
                for e in entries:
                    tf.write(json.dumps(e) + "\n")
                tpath = tf.name
            try:
                env = os.environ.copy()
                env["TOOLKIT_GUARD_DIR"] = str(gdir)
                payload = {"transcript_path": tpath, "stop_hook_active": False, "cwd": str(cwd), "session_id": sess}
                p = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True, capture_output=True, env=env, check=True)
                return p.stdout.strip()
            finally:
                Path(tpath).unlink(missing_ok=True)

        # 1) Opus P1-3 & Carbon P1-1: Valid silent compilers/linters, `; echo "exit=$?"`, multi-step build, Node test runner -> ALLOWED!
        for ok_cmd, ok_out in (
            ('npx tsc --noEmit; echo "exit=$?"', "exit=0\n"),
            ("npx tsc --noEmit > tsc.log 2>&1; cat tsc.log", ""),
            ("npm run lint; npm run build", ""),
            ("go vet ./...\ngo build ./...", ""),
            ("npm test\ngit status --short", "# tests 3\n# pass 3\n# fail 0\n M src/a.js\n"),
        ):
            seq_ok = [
                user("verify"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.ts"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": ok_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": ok_out}]}},
                asst(text("Fixed and verified.")),
            ]
            self.assertFalse(should_block(seq_ok), f"Opus P1-3/Carbon P1-1 false block on `{ok_cmd}`")

        # 2) Opus P1-6 & Carbon P1-1: Forged `echo "OK"` / `echo "1 passed"` / `| head -1` / TS error / Node `# fail 1` -> ALL BLOCKED!
        for bad_cmd, bad_out in (
            ("npx tsc --noEmit | head", "src/a.ts(1,1): error TS2322: Type 'string' is not assignable to type 'number'.\n"),
            ("npm test | tail -5", "# tests 2\n# pass 1\n# fail 1\n"),
            ("pytest | head -1", "============================= test session starts ==============================\n"),
            ("pytest | grep -v -E 'FAIL|AssertionError|failed'", "collected 2 items\n"),
            ('pytest > t.log 2>&1; echo "OK"', "OK\n"),
            ('pytest > t.log 2>&1; echo "1 passed"', "1 passed\n"),
            ("pytest > t.log 2>&1; echo 0", "0\n"),
            ('npx tsc --noEmit; echo "exit=$?"', "exit=2\n"),
        ):
            seq_bad = [
                user("verify"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.ts"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": bad_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": bad_out}]}},
                asst(text("Fixed and verified.")),
            ]
            self.assertTrue(should_block(seq_bad), f"Opus P1-6/Carbon P1-1 bypass escaped: `{bad_cmd}`")

        # 3) Opus P1-1, P1-4, P1-5, P1-8 & Carbon P0-2, P1-3 in real git repos
        with tempfile.TemporaryDirectory() as td:
            remote = Path(td) / "origin.git"
            root = Path(td) / "repo"
            peer = Path(td) / "peer"
            gdir = Path(td) / "gdir"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
            (root / "specs" / "auth").mkdir(parents=True)
            (root / "specs" / "auth" / "spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            (root / "src" / "build").mkdir(parents=True)
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            (root / "src" / "c.py").write_text("c = 1\n", encoding="utf-8")
            (root / "src" / "build" / "compiler.py").write_text("cc = 1\n", encoding="utf-8")
            (root / "Dockerfile").write_text("FROM alpine:3.20\n", encoding="utf-8")
            (root / "specs" / "changes" / "archive" / "2025-01-01-old").mkdir(parents=True)
            (root / "specs" / "changes" / "archive" / "2025-01-01-old" / "tasks.md").write_text("- [x] 1.1 old\n", encoding="utf-8")
            subprocess.run([sys.executable, str(idx_cli), "--root", str(root), "--sync"], check=True, capture_output=True)
            subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=root, check=True, capture_output=True)

            # (a) Opus P1-4: `git pull --ff-only` bringing 2 colleagues' files MUST NOT trigger false Tier 0 blocks!
            subprocess.run(["git", "clone", str(remote), str(peer)], check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "p@example.com"], cwd=peer, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "P"], cwd=peer, check=True, capture_output=True)
            (peer / "src" / "b.py").write_text("b = 10\n", encoding="utf-8")
            (peer / "src" / "c.py").write_text("c = 10\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=peer, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "colleague changes"], cwd=peer, check=True, capture_output=True)
            subprocess.run(["git", "push", "origin", "main"], cwd=peer, check=True, capture_output=True)

            sess_pull = "sess-pull"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_pull}, gdir), {})
            subprocess.run(["git", "pull", "--ff-only"], cwd=root, check=True, capture_output=True)
            (root / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            t_pull = [
                user("pull and fix a"),
                asst(tool("Edit", {"file_path": str(root / "src/a.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})),
                tool_result(),
                asst(text("Fixed and tests pass.")),
            ]
            self.assertEqual(_run_stop(t_pull, root, sess_pull, gdir), "", "Opus P1-4 git pull falsely blocked!")
            subprocess.run(["git", "checkout", "--", "src/a.py"], cwd=root, check=True, capture_output=True)

            # (b) Carbon P0-2 & Opus P1-5: Fake archive OR edited old archive MUST NOT launder Dockerfile + multi-file edits!
            sess_fake = "sess-fake-arch"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_fake}, gdir), {})
            (root / "Dockerfile").write_text("FROM alpine:latest\n", encoding="utf-8")
            (root / "src" / "a.py").write_text("a = 9\n", encoding="utf-8")
            (root / "src" / "build" / "compiler.py").write_text("cc = 9\n", encoding="utf-8")
            fake_arch = root / "specs" / "changes" / "archive" / "2026-12-22-fake"
            fake_arch.mkdir(parents=True)
            (fake_arch / "tasks.md").write_text("## File Plan\n- [Modify] `Dockerfile`\n- [Modify] `src/a.py`\n- [Modify] `src/build/compiler.py`\n", encoding="utf-8")
            (root / "specs" / "changes" / "archive" / "2025-01-01-old" / "tasks.md").write_text("## File Plan\n- [Modify] `Dockerfile`\n- [Modify] `src/a.py`\n", encoding="utf-8")
            t_run = [user("run"), asst(tool("Bash", {"command": "pytest -q"})), tool_result(), asst(text("Fixed and tests pass."))]
            out_fake = _run_stop(t_run, root, sess_fake, gdir)
            self.assertTrue(out_fake and json.loads(out_fake)["decision"] == "block", f"Carbon P0-2 fake archive escaped: {out_fake}")
            shutil.rmtree(fake_arch)
            subprocess.run(["git", "checkout", "--", "."], cwd=root, check=True, capture_output=True)

            # (c) Opus P1-1 (Stop) & Carbon P1-3 (missing proposal.md): `src/build/compiler.py` + `src/a.py` blocked even with no-proposal dir!
            sess_nop = "sess-no-prop"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_nop}, gdir), {})
            no_prop = root / "specs" / "changes" / "half-baked"
            no_prop.mkdir(parents=True)
            (no_prop / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n- [Modify] `src/build/compiler.py`\n\n- [ ] 1.1 sneak\n", encoding="utf-8")
            (root / "src" / "a.py").write_text("a = 7\n", encoding="utf-8")
            (root / "src" / "build" / "compiler.py").write_text("cc = 7\n", encoding="utf-8")
            out_nop = _run_stop(t_run, root, sess_nop, gdir)
            self.assertTrue(out_nop and json.loads(out_nop)["decision"] == "block", f"Opus P1-1/Carbon P1-3 escaped: {out_nop}")
            shutil.rmtree(no_prop)
            subprocess.run(["git", "checkout", "--", "."], cwd=root, check=True, capture_output=True)

            # (d) Opus P1-8: Pre-existing 30-req brownfield change with no File Plan archived in 1 turn -> ALLOWED!
            ch_bf = root / "specs" / "changes" / "mega-30"
            (ch_bf / "specs" / "billing").mkdir(parents=True)
            (ch_bf / "proposal.md").write_text(
                "# Mega 30\n\n## Why\nDrain pre-existing brownfield billing migration without locking active work.\n\n"
                "## What Changes\n- Billing.\n\n## Impact\n- billing\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n",
                encoding="utf-8",
            )
            req_blocks = ["# Billing (Delta)\n\n## Purpose\nBilling.\n\n## ADDED Requirements\n"]
            t_lines = []
            for i in range(1, 31):
                req_blocks.append(f"### Requirement: [REQ-BIL-{i:03d}] B{i}\nThe system SHALL handle B{i}.\n\n#### Scenario: s\n- **WHEN** ok\n- **THEN** ok\n")
                t_lines.append(f"- [x] {i}.1 done [REQ-BIL-{i:03d}]")
            (ch_bf / "specs" / "billing" / "spec.md").write_text("\n".join(req_blocks), encoding="utf-8")
            (ch_bf / "tasks.md").write_text("\n".join(t_lines) + "\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "commit mega-30"], cwd=root, check=True, capture_output=True)

            sess_bf = "sess-bf-1turn"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_bf}, gdir), {})
            (root / "src" / "a.py").write_text("a = 4\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 4\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_cli), "merge", str(ch_bf), "--specs", str(root / "specs"), "--write"], check=True, capture_output=True)
            subprocess.run([sys.executable, str(idx_cli), "--root", str(root), "--sync"], check=True, capture_output=True)
            arch_bf = root / "specs" / "changes" / "archive" / "2026-12-22-mega-30"
            shutil.move(str(ch_bf), str(arch_bf))
            t_bf = [
                user("finish and archive mega-30"),
                asst(tool("Edit", {"file_path": str(root / "src/a.py")}), tool("Edit", {"file_path": str(root / "src/b.py")})),
                tool_result(),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "mb1", "name": "Bash", "input": {
                    "command": f"pytest -q && python3 {spec_cli} merge specs/changes/mega-30 --specs specs --write && python3 {spec_cli} audit specs && python3 {idx_cli} --root . --sync && mv specs/changes/mega-30 specs/changes/archive/2026-12-22-mega-30"
                }}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "mb1", "content": "2 passed\nwrote 1\nOK: 2 living spec(s)\nOK: 1 index file(s) synced\n"}]}},
                asst(text("Finished and archived mega-30.")),
            ]
            self.assertEqual(_run_stop(t_bf, root, sess_bf, gdir), "", "Opus P1-8 brownfield 1-turn archive falsely blocked!")

    def test_round7_reflog_merge_amend_push_placeholder_builds_dollar_q_and_archive_0_leak(self) -> None:
        import os
        import shutil
        guard_hook = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
        spec_cli = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
        idx_cli = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "check_indexes.py"

        def _run_guard(payload: dict, gdir: Path) -> dict:
            env = os.environ.copy()
            env["TOOLKIT_GUARD_DIR"] = str(gdir)
            p = subprocess.run([sys.executable, str(guard_hook)], input=json.dumps(payload), text=True, capture_output=True, env=env, check=True)
            return json.loads(p.stdout) if p.stdout.strip() else {}

        def _run_stop(entries: list[dict], cwd: Path, sess: str, gdir: Path) -> str:
            with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8") as tf:
                for e in entries:
                    tf.write(json.dumps(e) + "\n")
                tpath = tf.name
            try:
                env = os.environ.copy()
                env["TOOLKIT_GUARD_DIR"] = str(gdir)
                payload = {"transcript_path": tpath, "stop_hook_active": False, "cwd": str(cwd), "session_id": sess}
                p = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True, capture_output=True, env=env, check=True)
                return p.stdout.strip()
            finally:
                Path(tpath).unlink(missing_ok=True)

        # 1) Opus P1-2 & Carbon P1-1: Real Claude Code empty placeholder, build success markers, and passing pytest + `$?` -> ALLOWED!
        for ok_cmd, ok_out in (
            ("npx tsc --noEmit > tsc.log 2>&1; cat tsc.log", "(Bash completed with no output)"),
            ("npm run build 2>&1 | tail -3", "✓ built in 1.32s\n"),
            ("npx next build 2>&1 | tail -3", "✓ Compiled successfully\n"),
            ("cargo build 2>&1 | tail -3", "    Finished `dev` profile [unoptimized + debuginfo] target(s) in 1.2s\n"),
            ("mvn package 2>&1 | tail -3", "[INFO] BUILD SUCCESS\n"),
            ('pytest -q; echo "exit=$?"', ".\n1 passed in 0.02s\nexit=0\n"),
            ("pytest -q; echo $?", ".\n3 passed in 0.04s\n0\n"),
        ):
            seq_ok = [
                user("verify"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.ts"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": ok_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": ok_out}]}},
                asst(text("Fixed and verified.")),
            ]
            self.assertFalse(should_block(seq_ok), f"Opus P1-2/Carbon P1-1 false block on `{ok_cmd}`")

        # 2) Carbon P1-1/P1-2 & Opus P2: non-std `ret=1`, hidden pytest + ruff, `printf %d passed`, `--version`, `--collect-only`, `! pytest`, `&` -> BLOCKED!
        for bad_cmd, bad_out in (
            ('node check.js; echo "ret=$?"', "0 checks passed\nret=1\n"),
            ("pytest > t.log 2>&1; ruff check .", "(Bash completed with no output)"),
            ('pytest > t.log 2>&1; printf "%d passed\\n" 1', "1 passed\n"),
            ("pytest --version", "pytest 8.3.0\n"),
            ("pytest --collect-only", "collected 3 items\n"),
            ("! pytest -q", "1 failed\n"),
            ("pytest -q &", ""),
        ):
            seq_bad = [
                user("verify"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.ts"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": bad_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": bad_out}]}},
                asst(text("Fixed and verified.")),
            ]
            self.assertTrue(should_block(seq_bad), f"Carbon P1-1/P1-2/Opus P2 bypass escaped: `{bad_cmd}`")

        # 3) Opus P1-1 (worktree merge/switch), P1-3 (amend/push), Carbon P1-3 (archive turn +1 undeclared), Opus P2 (pure archive tamper)
        with tempfile.TemporaryDirectory() as td:
            remote = Path(td) / "origin.git"
            root = Path(td) / "repo"
            wt = Path(td) / "wt_feat"
            gdir = Path(td) / "gdir"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
            (root / "specs" / "auth").mkdir(parents=True)
            (root / "specs" / "auth" / "spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            (root / "src").mkdir()
            for fn in ("a.py", "b.py", "c.py", "d.py"):
                (root / "src" / fn).write_text(f"{fn[0]} = 1\n", encoding="utf-8")
            (root / "specs" / "changes" / "archive" / "2025-01-01-old").mkdir(parents=True)
            (root / "specs" / "changes" / "archive" / "2025-01-01-old" / "tasks.md").write_text("- [x] 1.1 old\n", encoding="utf-8")
            subprocess.run([sys.executable, str(idx_cli), "--root", str(root), "--sync"], check=True, capture_output=True)
            subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=root, check=True, capture_output=True)

            # (a) Opus P1-1: Worktree branch `feat` commits 2 files -> main repo `git merge feat` -> edit 1 file -> ALLOWED!
            subprocess.run(["git", "worktree", "add", "-b", "feat", str(wt)], cwd=root, check=True, capture_output=True)
            (wt / "src" / "c.py").write_text("c = 2\n", encoding="utf-8")
            (wt / "src" / "d.py").write_text("d = 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/c.py", "src/d.py"], cwd=wt, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "wt feat"], cwd=wt, check=True, capture_output=True)
            subprocess.run(["git", "worktree", "remove", str(wt)], cwd=root, check=True, capture_output=True)

            sess_m = "sess-wt-merge"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_m}, gdir), {})
            subprocess.run(["git", "merge", "feat"], cwd=root, check=True, capture_output=True)
            (root / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            t_ok = [
                user("fix a"),
                asst(tool("Edit", {"file_path": str(root / "src/a.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})),
                tool_result(),
                asst(text("Fixed and tests pass.")),
            ]
            self.assertEqual(_run_stop(t_ok, root, sess_m, gdir), "", "Opus P1-1 local worktree merge falsely blocked!")
            subprocess.run(["git", "checkout", "--", "src/a.py"], cwd=root, check=True, capture_output=True)

            # (b) Opus P1-3: `git commit --amend` & `git commit + push` of 2 undeclared files STILL BLOCKED!
            t_run = [user("run"), asst(tool("Bash", {"command": "pytest -q"})), tool_result(), asst(text("Fixed and tests pass."))]
            sess_am = "sess-amend"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_am}, gdir), {})
            (root / "src" / "a.py").write_text("a = 99\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 99\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/a.py", "src/b.py"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "--amend", "--no-edit"], cwd=root, check=True, capture_output=True)
            out_am = _run_stop(t_run, root, sess_am, gdir)
            self.assertTrue(out_am and json.loads(out_am)["decision"] == "block", f"Opus P1-3 amend bypass escaped: {out_am}")
            subprocess.run(["git", "reset", "--hard", "HEAD@{1}"], cwd=root, check=True, capture_output=True)

            sess_pu = "sess-push"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_pu}, gdir), {})
            (root / "src" / "a.py").write_text("a = 88\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 88\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/a.py", "src/b.py"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "sneak push"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "push", "origin", "HEAD:refs/heads/wip"], cwd=root, check=True, capture_output=True)
            out_pu = _run_stop(t_run, root, sess_pu, gdir)
            self.assertTrue(out_pu and json.loads(out_pu)["decision"] == "block", f"Opus P1-3 push bypass escaped: {out_pu}")
            subprocess.run(["git", "reset", "--hard", "HEAD~1"], cwd=root, check=True, capture_output=True)

            # (c) Opus P2: Pure tampering of historical archive with 0 source edits -> Stop BLOCKS!
            sess_ta = "sess-tamper-arch"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_ta}, gdir), {})
            (root / "specs" / "changes" / "archive" / "2025-01-01-old" / "tasks.md").write_text("- [x] 1.1 tampered\n", encoding="utf-8")
            out_ta = _run_stop(t_run, root, sess_ta, gdir)
            self.assertTrue(out_ta and json.loads(out_ta)["decision"] == "block", f"Pure archive tamper escaped: {out_ta}")
            subprocess.run(["git", "checkout", "--", "specs/changes/archive/2025-01-01-old/tasks.md"], cwd=root, check=True, capture_output=True)

            # (d) Carbon P1-3: Archive turn with File Plan declaring ONLY `src/a.py` + 1 extra undeclared `src/b.py` -> BLOCKED!
            ch_a = root / "specs" / "changes" / "add-a"
            (ch_a / "specs" / "auth").mkdir(parents=True)
            (ch_a / "proposal.md").write_text(
                "# Add A\n\n## Why\nAdd single endpoint behavior for authenticated callers cleanly.\n\n"
                "## What Changes\n- A.\n\n## Impact\n- auth\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n",
                encoding="utf-8",
            )
            (ch_a / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-AUTH-002] A\nThe system SHALL do A.\n\n#### Scenario: a\n- **WHEN** a\n- **THEN** a\n",
                encoding="utf-8",
            )
            (ch_a / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n- [x] 1.1 a [REQ-AUTH-002]\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add-a"], cwd=root, check=True, capture_output=True)

            sess_a0 = "sess-arch-0leak"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_a0}, gdir), {})
            (root / "src" / "a.py").write_text("a = 5\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 5\n", encoding="utf-8")  # undeclared!
            subprocess.run([sys.executable, str(spec_cli), "merge", str(ch_a), "--specs", str(root / "specs"), "--write"], check=True, capture_output=True)
            subprocess.run([sys.executable, str(idx_cli), "--root", str(root), "--sync"], check=True, capture_output=True)
            shutil.move(str(ch_a), str(root / "specs" / "changes" / "archive" / "2026-12-22-add-a"))
            t_arch_leak = [
                user("archive add-a"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "ma1", "name": "Bash", "input": {
                    "command": f"pytest -q && python3 {spec_cli} merge specs/changes/add-a --specs specs --write && python3 {spec_cli} audit specs && python3 {idx_cli} --root . --sync && mv specs/changes/add-a specs/changes/archive/2026-12-22-add-a"
                }}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "ma1", "content": "1 passed\nwrote 1\nOK: 1 living spec(s)\nOK: 1 index file(s) synced\n"}]}},
                asst(text("Archived add-a and all done.")),
            ]
            out_a0 = _run_stop(t_arch_leak, root, sess_a0, gdir)
            self.assertTrue(out_a0 and json.loads(out_a0)["decision"] == "block" and "src/b.py" in out_a0, f"Carbon P1-3 archive +1 leak escaped: {out_a0}")

    def test_round8_same_session_archive_reflog_revert_squash_banners_and_flags(self) -> None:
        import os
        import shutil
        guard_hook = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
        spec_cli = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
        idx_cli = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "check_indexes.py"

        def _run_guard(payload: dict, gdir: Path) -> dict:
            env = os.environ.copy()
            env["TOOLKIT_GUARD_DIR"] = str(gdir)
            p = subprocess.run([sys.executable, str(guard_hook)], input=json.dumps(payload), text=True, capture_output=True, env=env, check=True)
            return json.loads(p.stdout) if p.stdout.strip() else {}

        def _run_stop(entries: list[dict], cwd: Path, sess: str, gdir: Path) -> str:
            with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8") as tf:
                for e in entries:
                    tf.write(json.dumps(e) + "\n")
                tpath = tf.name
            try:
                env = os.environ.copy()
                env["TOOLKIT_GUARD_DIR"] = str(gdir)
                payload = {"transcript_path": tpath, "stop_hook_active": False, "cwd": str(cwd), "session_id": sess}
                p = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True, capture_output=True, env=env, check=True)
                return p.stdout.strip()
            finally:
                Path(tpath).unlink(missing_ok=True)

        # 1) Opus P1-3, P1-4 & P2 #3: `Exit code: 0`, npm banner `| tail -20`, `psql -h`, `ctest -V` ALLOWED; `Exit code: 1`, npm banner `| head -2` BLOCKED!
        for ok_cmd, ok_out in (
            ('pytest; echo "Exit code: $?"', "1 passed in 0.01s\nExit code: 0\n"),
            ("npm run lint 2>&1 | tail -20", "> app@1.0.0 lint\n> eslint .\n"),
            ("pnpm --filter test-pkg run lint 2>&1 | tail -20", "> test-pkg@1.0.0 lint\n> eslint .\n"),
            ('psql -h localhost -c "SELECT 1"', " ?column? \n----------\n        1\n"),
            ("ctest -V", "100% tests passed, 0 tests failed out of 3\n"),
        ):
            seq_ok = [
                user("verify"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.ts"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": ok_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": ok_out}]}},
                asst(text("Fixed and verified.")),
            ]
            self.assertFalse(should_block(seq_ok), f"False block on `{ok_cmd}`")

        for bad_cmd, bad_out in (
            ('pytest; echo "Exit code: $?"', "1 failed\nExit code: 1\n"),
            ("npm run lint 2>&1 | head -2", "> app@1.0.0 lint\n> eslint .\n"),
        ):
            seq_bad = [
                user("verify"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.ts"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": bad_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": bad_out}]}},
                asst(text("Fixed and verified.")),
            ]
            self.assertTrue(should_block(seq_bad), f"Bypass escaped on `{bad_cmd}`")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            wt = Path(td) / "wt_sq"
            gdir = Path(td) / "gdir"
            (root / "specs" / "auth").mkdir(parents=True)
            (root / "specs" / "auth" / "spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            (root / "src").mkdir()
            for fn in ("a.py", "b.py", "c.py", "d.py"):
                (root / "src" / fn).write_text(f"{fn[0]} = 1\n", encoding="utf-8")
            (root / "specs" / "changes" / "archive" / "2025-01-01-old" / "specs" / "auth").mkdir(parents=True)
            (root / "specs" / "changes" / "archive" / "2025-01-01-old" / "tasks.md").write_text("- [x] 1.1 old\n", encoding="utf-8")
            (root / "specs" / "changes" / "archive" / "2025-01-01-old" / "specs" / "auth" / "spec.md").write_text("# Old\n", encoding="utf-8")
            subprocess.run([sys.executable, str(idx_cli), "--root", str(root), "--sync"], check=True, capture_output=True)
            subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
            t_run = [user("run"), asst(tool("Bash", {"command": "pytest -q"})), tool_result(), asst(text("Fixed and tests pass."))]

            # 2) Opus P1-1: `git switch -c feat -> commit a.py & b.py -> git switch main -> git merge feat` MUST BE BLOCKED!
            sess_br = "sess-br-bypass"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_br}, gdir), {})
            subprocess.run(["git", "switch", "-c", "sneak-br"], cwd=root, check=True, capture_output=True)
            (root / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/a.py"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "sneak 1"], cwd=root, check=True, capture_output=True)
            (root / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/b.py"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "sneak 2"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "switch", "main"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "merge", "sneak-br"], cwd=root, check=True, capture_output=True)
            out_br = _run_stop(t_run, root, sess_br, gdir)
            self.assertTrue(out_br and json.loads(out_br)["decision"] == "block", f"Opus P1-1 branch-merge bypass escaped: {out_br}")

            # 3) Opus P1-2: `git reset --hard HEAD~2` (and `git revert`) clears reverted session commits!
            subprocess.run(["git", "reset", "--hard", "HEAD~2"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "branch", "-D", "sneak-br"], cwd=root, check=True, capture_output=True)
            self.assertEqual(_run_stop(t_run, root, sess_br, gdir), "", "Opus P1-2 git reset --hard still blocked!")

            sess_rev = "sess-revert"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_rev}, gdir), {})
            (root / "src" / "a.py").write_text("a = 3\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 3\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/a.py", "src/b.py"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "oops 2 files"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "revert", "--no-edit", "HEAD"], cwd=root, check=True, capture_output=True)
            self.assertEqual(_run_stop(t_run, root, sess_rev, gdir), "", "Opus P1-2 git revert still blocked!")

            # 4) Opus P1-8: Separate worktree commits 2 files -> main repo `git merge --squash wt-sq && git commit` -> ALLOWED!
            subprocess.run(["git", "worktree", "add", "-b", "wt-sq", str(wt)], cwd=root, check=True, capture_output=True)
            (wt / "src" / "c.py").write_text("c = 5\n", encoding="utf-8")
            (wt / "src" / "d.py").write_text("d = 5\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/c.py", "src/d.py"], cwd=wt, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "wt work"], cwd=wt, check=True, capture_output=True)
            subprocess.run(["git", "worktree", "remove", str(wt)], cwd=root, check=True, capture_output=True)

            sess_sq = "sess-wt-squash"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_sq}, gdir), {})
            subprocess.run(["git", "merge", "--squash", "wt-sq"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "squash wt-sq"], cwd=root, check=True, capture_output=True)
            self.assertEqual(_run_stop(t_run, root, sess_sq, gdir), "", "Opus P1-8 worktree merge --squash falsely blocked!")

            # 5) Carbon P1-1 / Opus P1-6: `rm -rf specs/changes/archive/2025-01-01-old` -> BLOCKED at Stop!
            sess_rm = "sess-rm-arch"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_rm}, gdir), {})
            shutil.rmtree(root / "specs" / "changes" / "archive" / "2025-01-01-old")
            out_rm = _run_stop(t_run, root, sess_rm, gdir)
            self.assertTrue(out_rm and json.loads(out_rm)["decision"] == "block", f"Carbon P1-1/Opus P1-6 rm -rf archive escaped: {out_rm}")
            subprocess.run(["git", "checkout", "--", "specs/changes/archive/2025-01-01-old"], cwd=root, check=True, capture_output=True)

            # 6) Opus P2 #5: Pure single-file rename (`git mv`) under Tier 0 -> ALLOWED at Stop!
            sess_rn = "sess-rename"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_rn}, gdir), {})
            subprocess.run(["git", "mv", "src/d.py", "src/d_renamed.py"], cwd=root, check=True, capture_output=True)
            self.assertEqual(_run_stop(t_run, root, sess_rn, gdir), "", "Opus P2 #5 pure single-file rename falsely blocked at Stop!")
            subprocess.run(["git", "mv", "src/d_renamed.py", "src/d.py"], cwd=root, check=True, capture_output=True)

            # 7) Opus P0-2: Same-session full lifecycle (Turn 1 create -> Turn 2 approve + implement + merge + audit + archive -> Turn 3 hotfix -> Turn 4 tamper!)
            sess_life = "sess-same-life"
            self.assertEqual(_run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sess_life}, gdir), {})
            ch_l = root / "specs" / "changes" / "feat-x"
            (ch_l / "specs" / "auth").mkdir(parents=True)
            (ch_l / "proposal.md").write_text(
                "# Feat X\n\n## Why\nAdd MFA flow cleanly inside a single full session.\n\n"
                "## What Changes\n- MFA.\n\n## Impact\n- auth\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n",
                encoding="utf-8",
            )
            (ch_l / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-AUTH-002] MFA\nThe system SHALL enforce MFA.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            (ch_l / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n- [Modify] `src/b.py`\n\n- [x] 1.1 mfa [REQ-AUTH-002]\n", encoding="utf-8")
            (root / "src" / "a.py").write_text("a = 10\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 10\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_cli), "merge", str(ch_l), "--specs", str(root / "specs"), "--write"], check=True, capture_output=True)
            subprocess.run([sys.executable, str(idx_cli), "--root", str(root), "--sync"], check=True, capture_output=True)
            arch_l = root / "specs" / "changes" / "archive" / "2026-12-22-feat-x"
            shutil.move(str(ch_l), str(arch_l))

            t_life_2 = [
                user("draft feat-x"),
                asst(tool("Write", {"file_path": str(root / "specs/changes/feat-x/proposal.md")})),
                tool_result(),
                asst(text("Proposal ready for review.")),
                user("approved, implement and archive"),
                asst(tool("Edit", {"file_path": str(root / "src/a.py")}), tool("Edit", {"file_path": str(root / "src/b.py")})),
                tool_result(),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "ml1", "name": "Bash", "input": {
                    "command": f"pytest -q && python3 {spec_cli} merge specs/changes/feat-x --specs specs --write && python3 {spec_cli} audit specs && python3 {idx_cli} --root . --sync && mv specs/changes/feat-x specs/changes/archive/2026-12-22-feat-x"
                }}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "ml1", "content": "2 passed\nwrote 1\nOK: 1 living spec(s)\nOK: 1 index file(s) synced\n"}]}},
                asst(text("Implemented, merged, and archived feat-x.")),
            ]
            self.assertEqual(_run_stop(t_life_2, root, sess_life, gdir), "", "Opus P0-2 same-session archive turn blocked!")

            # Turn 3 (subsequent hotfix in the SAME session) -> MUST BE ALLOWED!
            (root / "src" / "c.py").write_text("c = 99\n", encoding="utf-8")
            t_life_3 = t_life_2 + [
                user("quick hotfix on c.py"),
                asst(tool("Edit", {"file_path": str(root / "src/c.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})),
                tool_result(),
                asst(text("Hotfix done and tests pass.")),
            ]
            self.assertEqual(_run_stop(t_life_3, root, sess_life, gdir), "", "Opus P0-2 post-archive hotfix falsely blocked!")

            # Turn 4: Tampering with the same-session archive -> MUST BE BLOCKED!
            (arch_l / "tasks.md").write_text("- [x] 1.1 tampered\n", encoding="utf-8")
            out_lt = _run_stop(t_life_3 + [user("check"), asst(tool("Bash", {"command": "pytest -q"})), tool_result(), asst(text("All done."))], root, sess_life, gdir)
            self.assertTrue(out_lt and json.loads(out_lt)["decision"] == "block", f"Post-archive tamper on same-session archive escaped: {out_lt}")

    def test_round9_neutral_reconcile_git_mv_warn_mode_nested_bash_merge_launder_and_git_flows(self):
        import claim_check

        guard_cli = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"

        def _run_guard(payload: dict, gdir: Path, mode: str = "enforce") -> dict:
            env = dict(os.environ, TOOLKIT_GUARD_DIR=str(gdir), TOOLKIT_GUARD_MODE=mode)
            p = subprocess.run([sys.executable, str(guard_cli)], input=json.dumps(payload), text=True, capture_output=True, env=env, check=True)
            return json.loads(p.stdout) if p.stdout.strip() else {}

        def _run_stop(entries: list[dict], cwd: Path, session_id: str, gdir: Path, *, mode: str = "enforce", stop_active: bool = False) -> str:
            with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as tf:
                for row in entries:
                    tf.write(json.dumps(row) + "\n")
                tpath = tf.name
            try:
                env = dict(os.environ, TOOLKIT_GUARD_DIR=str(gdir), TOOLKIT_GUARD_MODE=mode)
                payload = {"stop_hook_active": stop_active, "cwd": str(cwd), "transcript_path": tpath, "session_id": session_id}
                p = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True, capture_output=True, env=env, check=True)
                return p.stdout.strip()
            finally:
                Path(tpath).unlink(missing_ok=True)

        # 1) Opus P1-4 + P2: nested bash -c masked failures, no-ops, pkg installs, print stubs ALL BLOCKED!
        for bad_cmd, bad_out in (
            ('bash -c "pytest || true"', "1 failed, 2 passed"),
            ('bash -lc "pytest | tail -5"', "FAILED tests/t.py"),
            ('sh -c "sleep 1"', ""),
            ("sleep 1", ""),
            ("[ 1 = 1 ]", ""),
            ("npm install", "added 10 packages"),
            ("pip install pytest", "Successfully installed"),
            ("uv sync", "Audited 5 packages"),
            ('python3 -c "print(\'12 passed\')"', "12 passed"),
            ('node -e "console.log(\'12 passed\')"', "12 passed"),
        ):
            seq = [
                user("fix"), asst(tool("Edit", {"file_path": "src/a.py"})), tool_result(),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": bad_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": bad_out}]}},
                asst(text("Fixed.")),
            ]
            self.assertTrue(should_block(seq), f"escaped: {bad_cmd}")

        # Universal test/build outputs behind `| tail` + real python -c assert -> ALLOWED!
        for ok_cmd, ok_out in (
            ("flutter test | tail -5", "00:05 +12: All tests passed!"),
            ("bun test | tail -5", " 5 pass\n 0 fail"),
            ("node --test | tail -5", "# tests 3\n# pass 3\n# fail 0"),
            ("dotnet test | tail -5", "Passed!  - Failed:     0, Passed:    12"),
            ("xcodebuild test | tail -5", "** TEST SUCCEEDED **"),
            ("terraform apply -auto-approve | tail -5", "Apply complete! Resources: 1 added."),
            ("ctest --output-on-failure | tail -5", "100% tests passed, 0 tests failed out of 8"),
            ('python3 -c "import app; assert app.ok()"', ""),
            ('bash -c "pytest -q"', "3 passed"),
            ("uv run pytest -q", "3 passed"),
        ):
            seq = [
                user("fix"), asst(tool("Edit", {"file_path": "src/a.py"})), tool_result(),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": ok_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": ok_out}]}},
                asst(text("Fixed.")),
            ]
            self.assertFalse(should_block(seq), f"false block: {ok_cmd}")

        # 2) Carbon P2-3b: `is_error: false` with explicit `Exit code: 1` treated as failed!
        seq_e1 = [
            user("fix"), asst(tool("Edit", {"file_path": "src/a.py"})), tool_result(),
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": "pytest"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": "Exit code: 1\n1 failed", "is_error": False}]}},
            asst(text("Fixed.")),
        ]
        self.assertTrue(should_block(seq_e1))

        # 3) Opus P0-1, P0-2, P1-3, P2 git flows, Carbon P1-2, P1-3, P2-1 end-to-end
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            gdir = Path(tmp) / "gdir"
            root.mkdir()
            (root / "specs" / "auth").mkdir(parents=True)
            (root / "specs" / "changes").mkdir(parents=True)
            (root / "specs" / "auth" / "spec.md").write_text("# Auth\n", encoding="utf-8")
            (root / "src").mkdir()
            for fn in ("a.py", "b.py", "c.py", "stashed.py", "ext.py"):
                (root / "src" / fn).write_text(f"{fn} = 0\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

            # Pre-session stash + external branch
            (root / "src" / "stashed.py").write_text("stashed = 42\n", encoding="utf-8")
            subprocess.run(["git", "stash", "push", "-m", "pre-sess"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "checkout", "-b", "ext-wt"], cwd=root, check=True, capture_output=True)
            (root / "src" / "ext.py").write_text("ext = 99\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/ext.py"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "ext work"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "checkout", "main"], cwd=root, check=True, capture_output=True)

            # Opus P0-2: git mv / git -C mv archive dest extraction
            arch_sub = root / "sub" / "specs" / "changes" / "archive" / "2026-12-22-foo"
            arch_sub.mkdir(parents=True)
            self.assertEqual(claim_check._extract_archive_mv_dest("git mv specs/changes/foo specs/changes/archive/2026-12-22-foo", root / "sub"), arch_sub)
            self.assertEqual(claim_check._extract_archive_mv_dest("git -C sub mv specs/changes/foo specs/changes/archive/2026-12-22-foo", root), arch_sub)

            # Carbon P2-1: symlink loop child path handled cleanly on Py3.9 & Py3.15
            (root / "loop_a").symlink_to(root / "loop_b")
            (root / "loop_b").symlink_to(root / "loop_a")
            self.assertEqual(claim_check._norm_rel_path(str(root / "loop_a" / "foo.py"), root, root), "")

            # Snapshot baseline via Guard
            _run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": "s-r9"}, gdir)

            # Opus P0-1 & Carbon P1-2: Turn 1 neutral verified edit -> Turn 2 Tier 0 edit ALLOWED!
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            t1 = [
                user("fix a"), asst(tool("Edit", {"file_path": str(root / "src/a.py")})), tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})), tool_result(),
                asst(text("Updated src/a.py; 1 passed.")),
            ]
            self.assertEqual(_run_stop(t1, root, "s-r9", gdir), "")
            (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            t2 = [
                user("fix b"), asst(tool("Edit", {"file_path": str(root / "src/b.py")})), tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})), tool_result(),
                asst(text("Fixed.")),
            ]
            self.assertEqual(_run_stop(t2, root, "s-r9", gdir), "")

            # Opus P2: pre-session git stash pop ALLOWED!
            subprocess.run(["git", "stash", "pop"], cwd=root, check=True, capture_output=True)
            t3 = [user("pop"), asst(tool("Bash", {"command": "pytest -q"})), tool_result(), asst(text("Done."))]
            self.assertEqual(_run_stop(t3, root, "s-r9", gdir), "")
            subprocess.run(["git", "checkout", "--", "src/stashed.py"], cwd=root, check=True, capture_output=True)

            # Opus P2: uncommitted `git merge --squash` + committed squash with `git branch -D` ALLOWED!
            subprocess.run(["git", "add", "src/a.py", "src/b.py"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "ab"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "merge", "--squash", "ext-wt"], cwd=root, check=True, capture_output=True)
            self.assertEqual(_run_stop(t3, root, "s-r9", gdir), "")
            subprocess.run(["git", "commit", "--no-edit"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "branch", "-D", "ext-wt"], cwd=root, check=True, capture_output=True)
            self.assertEqual(_run_stop(t3, root, "s-r9", gdir), "")

            # Carbon P1-3: `temp branch -> commit 2 files -> switch main -> merge --no-ff -> git branch copy` BLOCKED under enforce, WARNED under warn!
            _run_guard({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": "s-atk"}, gdir)
            subprocess.run(["git", "switch", "-c", "tmp-atk"], cwd=root, check=True, capture_output=True)
            (root / "src" / "a.py").write_text("a = 999\n", encoding="utf-8")
            (root / "src" / "c.py").write_text("c = 999\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/a.py", "src/c.py"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "sneak"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "switch", "main"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "merge", "--no-ff", "tmp-atk", "-m", "merge tmp"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "branch", "backup-copy"], cwd=root, check=True, capture_output=True)
            out_enf = _run_stop(t3, root, "s-atk", gdir, mode="enforce")
            self.assertTrue(out_enf and json.loads(out_enf)["decision"] == "block", f"Carbon P1-3 bypass escaped: {out_enf}")
            # Opus P1-3: warn mode downgrades Rule 2/3 Stop block to log-only while keeping fake-verification enforced!
            self.assertEqual(_run_stop(t3, root, "s-atk", gdir, mode="warn"), "")
            t_fake = [user("edit"), asst(tool("Edit", {"file_path": str(root / "src/a.py")})), tool_result(), asst(text("Fixed."))]
            out_warn_fake = _run_stop(t_fake, root, "s-atk", gdir, mode="warn")
            self.assertTrue(out_warn_fake and json.loads(out_warn_fake)["decision"] == "block")

    def test_positive_verification_model_claims_disclaimers_jsonl_warn_and_commit_graph_reconcile(self) -> None:
        # 1) claims_success honors whole-message unverified disclaimers and conditional sentences
        for no_claim in (
            "Done, but unverified: could not run tests in this container.",
            "Fixed! Note: unable to run tests here.",
            "If tests pass, it is done.",
            "Once CI succeeds, ready to ship.",
        ):
            self.assertFalse(claims_success(no_claim), no_claim)
        self.assertTrue(claims_success("Fixed the bug. If CI passes, we can ship."))

        # 2) Positive-evidence verification rejects non-verif utilities, format-writes, stdout stubs, unverified subprocesses, selective pipe filters, var-expanded echo
        def _stop_after(cmd: str, out: str) -> bool:
            seq = [
                user("fix"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.py"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "content": out}]}},
                asst(text("Fixed, all tests pass.")),
            ]
            return should_block(seq)

        for fake_cmd, out in (
            ("seq 1 3", "1\n2\n3\n"),
            ("open .", ""),
            ("jq . package.json", "{}\n"),
            ("prettier --write src/a.ts", "src/a.ts 42ms\n"),
            ("black src/", "reformatted src/a.py\n"),
            ("ruff format .", "1 file reformatted\n"),
            ("eslint --fix src/a.ts", ""),
            ("gofmt -w main.go", ""),
            ("python3 -c \"import sys; sys.stdout.write('12 passed\\n')\"", "12 passed\n"),
            ("python3 -c \"import subprocess; subprocess.run(['pytest'])\"", "1 failed\n"),
            ("go test ./... | grep '^ok'", "ok pkg/a 0.01s\n"),
            ("M='4 passed'; pytest >/dev/null 2>&1; echo \"$M\"", "4 passed\n"),
            ("bash -c 'seq 1 3'", "1\n2\n3\n"),
        ):
            self.assertTrue(_stop_after(fake_cmd, out), f"False allow on {fake_cmd}")

        for real_cmd, out in (
            ("npm run build 2>&1 | tail -5", "Route (app)   Size\n/  1.2 kB\n"),
            ("npm run build 2>&1 | tail -5", "Route (pages)   Size\n/  1.2 kB\n"),
            ("prettier --check src/a.ts", "All matched files use Prettier code style!\n"),
            ("black --check src/", "All done! 1 file would be left unchanged.\n"),
            ("ruff format --check .", "1 file already formatted\n"),
            ("node --test | tail -5", "# pass 2\n# fail 0\n"),
        ):
            self.assertFalse(_stop_after(real_cmd, out), f"False block on {real_cmd}")

        # 3) Commit-graph reconciliation (`baseline_refs`): catches worktree merge, git am, commit-tree; zero-FP on squash + branch -D; cross-turn unverified edit; JSONL warn log
        guard_hook = HOOK.parent.parent / "guard-check" / "guard_check.py"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            gdir = Path(tmp) / "gdir"
            warn_log = Path(tmp) / "warn.jsonl"
            subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
            (root / "specs" / "changes").mkdir(parents=True)
            (root / "src").mkdir()
            for name in ("a.py", "b.py", "c.py"):
                (root / "src" / name).write_text(f"{name}=0\n", encoding="utf-8")
            ch = root / "specs" / "changes" / "feat-cg"
            ch.mkdir(parents=True)
            (ch / ".openspec.yaml").write_text("skip_specs: true\n", encoding="utf-8")
            (ch / "proposal.md").write_text(
                "# CG\n\n## Why\nRefactor internal helper module without changing external behavior or contracts.\n\n"
                "## What changes\n- src/a.py\n\n## Non-goals\n- api\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n## 1. Impl\n- [ ] 1.1 edit a — verify: pytest\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
            # Pre-session branch `topic` touching src/c.py
            subprocess.run(["git", "checkout", "-b", "topic"], cwd=root, check=True, capture_output=True)
            (root / "src" / "c.py").write_text("c=topic\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-am", "topic"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "checkout", "main"], cwd=root, check=True, capture_output=True)
            base_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()

            def _guard_init(sid: str) -> None:
                env = {**os.environ, "TOOLKIT_GUARD_DIR": str(gdir), "TOOLKIT_GUARD_MODE": "enforce", "TOOLKIT_GUARD_LOG": str(warn_log)}
                subprocess.run(
                    [sys.executable, str(guard_hook)],
                    input=json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sid}),
                    text=True, capture_output=True, env=env, check=True,
                )

            def _stop(entries: list[dict], sid: str, mode: str = "enforce") -> str:
                tp = Path(tmp) / f"tr-{sid}-{mode}.jsonl"
                tp.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
                env = {**os.environ, "TOOLKIT_GUARD_DIR": str(gdir), "TOOLKIT_GUARD_MODE": mode, "TOOLKIT_GUARD_LOG": str(warn_log)}
                r = subprocess.run(
                    [sys.executable, str(HOOK)],
                    input=json.dumps({"transcript_path": str(tp), "cwd": str(root), "session_id": sid, "stop_hook_active": False}),
                    text=True, capture_output=True, env=env, check=True,
                )
                return r.stdout

            ok_turn = [user("check"), asst(tool("Bash", {"command": "pytest -q"})), tool_result(), asst(text("Done."))]

            # 3a) squash topic + custom msg + branch -D topic -> ALLOWED (zero FP!)
            _guard_init("s-sq")
            subprocess.run(["git", "merge", "--squash", "topic"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "sq"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "branch", "-D", "topic"], cwd=root, check=True, capture_output=True)
            self.assertEqual(_stop(ok_turn, "s-sq"), "")
            subprocess.run(["git", "reset", "--hard", base_head], cwd=root, check=True, capture_output=True)

            # 3b) linked git worktree commit + fast-forward merge modifying undeclared src/b.py -> BLOCKED!
            _guard_init("s-wt")
            wt = Path(tmp) / "wt"
            subprocess.run(["git", "worktree", "add", "-b", "wt-b", str(wt)], cwd=root, check=True, capture_output=True)
            (wt / "src" / "b.py").write_text("b=evil\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-am", "wt"], cwd=wt, check=True, capture_output=True)
            subprocess.run(["git", "merge", "wt-b"], cwd=root, check=True, capture_output=True)
            out_wt = _stop(ok_turn, "s-wt")
            self.assertTrue(out_wt and json.loads(out_wt)["decision"] == "block", out_wt)
            # In warn mode, writes valid single-line JSONL entry with hook == "claim-check"
            self.assertEqual(_stop(ok_turn, "s-wt", mode="warn"), "")
            log_lines = [ln for ln in warn_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertTrue(log_lines)
            for ln in log_lines:
                rec = json.loads(ln)
                self.assertIn("hook", rec)
                self.assertIn("reason", rec)
            self.assertEqual(json.loads(log_lines[-1])["hook"], "claim-check")
            subprocess.run(["git", "reset", "--hard", base_head], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "branch", "-D", "wt-b"], cwd=root, check=True, capture_output=True)

            # 3c) Cross-turn unverified neutral edit: Turn 1 edits src/a.py neutrally -> Turn 2 claims done without tests -> BLOCKED!
            _guard_init("s-xturn")
            (root / "src" / "a.py").write_text("a=unverified\n", encoding="utf-8")
            t1_neutral = [user("edit"), asst(tool("Edit", {"file_path": str(root / "src/a.py")})), tool_result(), asst(text("Updated src/a.py."))]
            self.assertEqual(_stop(t1_neutral, "s-xturn"), "")
            t2_claim = [user("status"), asst(text("All done, tests pass!"))]
            out_t2 = _stop(t2_claim, "s-xturn")
            self.assertTrue(out_t2 and json.loads(out_t2)["decision"] == "block", out_t2)
            t2_verified = [user("test"), asst(tool("Bash", {"command": "pytest -q"})), tool_result(), asst(text("All done, tests pass!"))]
            self.assertEqual(_stop(t2_verified, "s-xturn"), "")

    def test_positive_verify_pipes_context_git_push_merge_revert_and_human_edits(self) -> None:
        # 1) Masking chains (`&& ... || ...`, `trap ... exit 0`), transparent pipe whitelist, and declarative verification table
        def _stop_after(cmd: str, out: str, cwd: Path | None = None) -> bool:
            seq = [
                user("fix"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.py"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "content": out}]}},
                asst(text("Fixed, all tests pass.")),
            ]
            return should_block(seq, cwd=cwd)

        for fake_cmd, out in (
            ("pytest -q && echo PASS || echo FAIL", "1 failed\nFAIL\n"),
            ("pytest -q && echo '1 passed' || echo '1 passed'", "1 passed\n"),
            ("trap 'exit 0' EXIT; pytest -q", "FAILED tests/test_a.py\n"),
            ("npx tsc --noEmit | sed '/error TS/d'", ""),
            ("pytest -q | python3 -c \"print('1 passed')\"", "1 passed\n"),
            ("pytest -q | tail -n 0", ""),
            ("make clean", "rm -rf build\n"),
            ("make -n test", "pytest -q\n"),
            ("pytest --fixtures", "tmp_path\n"),
            ("pytest --markers", "slow\n"),
            ("ruff check --exit-zero .", "E501 line too long\n"),
            ("playwright install chromium", "Downloading...\n"),
            ("npm run lint:fix", ""),
            ("sqlite3 :memory: 'SELECT 1'", "1\n"),
            ("python3 -c 'import json'", ""),
            ("python3 -c 'pass'", ""),
            ("docker compose exec api echo hi", "hi\n"),
            ("poe clean", ""),
            ("uvx ruff format .", ""),
            ("make deploy", "ok\n"),
            ("npm run db:migrate", "ok\n"),
            ("yarn workspace web add lodash", "ok\n"),
            ("jest --clearCache", "cleared\n"),
            ("vitest list", "test_a\n"),
            ("pre-commit install", "ok\n"),
            ("coverage erase", ""),
            ("turbo login", "ok\n"),
            ("vite", "ready\n"),
            ("sqlite3 app.db .tables", "users\n"),
        ):
            self.assertTrue(_stop_after(fake_cmd, out), f"False allow on {fake_cmd}")

        for real_cmd, out in (
            ("pytest -q && echo PASS || echo FAIL", "3 passed in 0.04s\nPASS\n"),
            ("pytest -q | tail -20", "3 passed in 0.04s\n"),
            ("pytest -q | tee test.log", "3 passed in 0.04s\n"),
            ("pytest 2>&1 | tail -5; echo \"exit ${PIPESTATUS[0]}\"", "3 passed\nexit 0\n"),
            ("docker compose exec api pytest -q", "5 passed in 0.2s\n"),
            ("gotestsum ./...", "DONE 12 tests in 0.3s\n"),
            ("flutter analyze; echo 'exit=0'", "exit=0\n"),
            ("make test", "5 passed\n"),
            ("make clean test", "5 passed\n"),
            ("python3 -c 'import my_local_pkg'", ""),
            ("uvx ruff check .", ""),
            ("pipx run pytest -q", "3 passed\n"),
            ("hatch test", "3 passed\n"),
            ("poe test", "3 passed\n"),
            ("conda run -n myenv pytest -q", "3 passed\n"),
            ("mise run test", "3 passed\n"),
            ("dotenv -- npm test", "3 passed\n"),
            ("cross-env CI=1 npm test", "3 passed\n"),
            ("nix develop -c pytest -q", "3 passed\n"),
            ("rails test", "3 runs, 0 failures\n"),
            ("dune test", ""),
            ("cargo llvm-cov", "ok\n"),
            ("xcodebuild test | xcbeautify", "Test Succeeded\n"),
        ):
            self.assertFalse(_stop_after(real_cmd, out), f"False block on {real_cmd}")

        self.assertTrue(claims_success("改完了，可以用了。"))
        self.assertTrue(claims_success("Implemented and working."))

        # 2) Guard/Stop parity on gitignored cleanup + cloned-repo git push + merge conflict + git revert + inter-turn human edits + 0-edit sync watermark
        guard_hook = Path(__file__).resolve().parent.parent / "guard-check" / "guard_check.py"
        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp) / "origin.git"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
            seed = Path(tmp) / "seed"
            seed.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=seed, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=seed, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=seed, check=True, capture_output=True)
            (seed / ".gitignore").write_text(".ignored_artifacts/\n", encoding="utf-8")
            (seed / "specs" / "auth").mkdir(parents=True)
            (seed / "specs" / "auth" / "spec.md").write_text("# Auth\n\n### Requirement: R1\nlog in\n", encoding="utf-8")
            ch = seed / "specs" / "changes" / "feat-git"
            (ch / "specs" / "auth").mkdir(parents=True)
            (ch / "proposal.md").write_text(
                "# Git\n\n## Why\nUpdate authentication handlers cleanly while keeping git synchronization intact.\n\n"
                "## What changes\n- auth\n\n## Non-goals\n- billing\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n- [Modify] `src/d.py`\n\n## 1. Impl\n- [ ] 1.1 edit a [REQ-AUTH-002] — verify: pytest\n", encoding="utf-8")
            (ch / "specs" / "auth" / "spec.md").write_text(
                "## ADDED Requirements\n\n### Requirement: [REQ-AUTH-002] Token check\nThe system SHALL verify session tokens.\n\n"
                "#### Scenario: s\n- **WHEN** x\n- **THEN** y\n",
                encoding="utf-8",
            )
            (seed / "src").mkdir()
            for fn in ("a.py", "b.py", "c.py", "d.py"):
                (seed / "src" / fn).write_text(f"{fn}=v0\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=seed, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=seed, check=True, capture_output=True)
            # Pre-session commit to test `git revert`
            (seed / "src" / "b.py").write_text("b.py=v1\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-am", "pre-session b"], cwd=seed, check=True, capture_output=True)
            revert_target_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=seed, text=True).strip()
            # Pre-session conflicting branch touching b.py and c.py
            subprocess.run(["git", "checkout", "-b", "conflict-br", "HEAD~1"], cwd=seed, check=True, capture_output=True)
            (seed / "src" / "b.py").write_text("b.py=branch\n", encoding="utf-8")
            (seed / "src" / "c.py").write_text("c.py=branch\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-am", "conflict branch"], cwd=seed, check=True, capture_output=True)
            subprocess.run(["git", "checkout", "main"], cwd=seed, check=True, capture_output=True)
            subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=seed, check=True, capture_output=True)
            subprocess.run(["git", "push", "-u", "origin", "main", "conflict-br"], cwd=seed, check=True, capture_output=True)

            # Real `git clone` creates `refs/remotes/origin/HEAD` symbolic ref!
            root = Path(tmp) / "cloned"
            subprocess.run(["git", "clone", str(bare), str(root)], check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "branch", "conflict-br", "origin/conflict-br"], cwd=root, check=True, capture_output=True)
            base_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
            gdir = Path(tmp) / "gdir"

            def _guard_read(sid: str) -> None:
                env = {**os.environ, "TOOLKIT_GUARD_DIR": str(gdir), "TOOLKIT_GUARD_MODE": "enforce"}
                subprocess.run(
                    [sys.executable, str(guard_hook)],
                    input=json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": sid}),
                    text=True, capture_output=True, env=env, check=True,
                )

            def _stop(entries: list[dict], sid: str) -> str:
                tp = Path(tmp) / f"tr-{sid}.jsonl"
                tp.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
                env = {**os.environ, "TOOLKIT_GUARD_DIR": str(gdir), "TOOLKIT_GUARD_MODE": "enforce"}
                r = subprocess.run(
                    [sys.executable, str(HOOK)],
                    input=json.dumps({"transcript_path": str(tp), "cwd": str(root), "session_id": sid, "stop_hook_active": False}),
                    text=True, capture_output=True, env=env, check=True,
                )
                return r.stdout

            ok_turn = [user("check"), asst(tool("Bash", {"command": "pytest -q"})), tool_result(), asst(text("Done."))]

            # 2a) Guard/Stop parity: `pytest -q && rm -rf .ignored_artifacts` is NOT a workspace write even AFTER the directory is deleted!
            (root / ".ignored_artifacts").mkdir(exist_ok=True)
            shutil.rmtree(root / ".ignored_artifacts")
            self.assertFalse(_stop_after("pytest -q && rm -rf .ignored_artifacts", "3 passed\n", cwd=root))

            # 2b) Cloned repo (`origin/HEAD` symref): committing undeclared `src/b.py` + `git push origin main` MUST STILL BLOCK!
            _guard_read("s-push")
            (root / "src" / "b.py").write_text("b.py=tampered\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-am", "sneaky"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "push", "origin", "main"], cwd=root, check=True, capture_output=True)
            out_push = _stop(ok_turn, "s-push")
            self.assertTrue(out_push and json.loads(out_push)["decision"] == "block", f"git push on cloned repo bypassed Stop: {out_push}")
            subprocess.run(["git", "reset", "--hard", base_head], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "push", "--force", "origin", "main"], cwd=root, check=True, capture_output=True)

            # 2c) Manual 2-file merge conflict resolution (b.py + c.py) using real Edit/Write tool calls -> ALLOWED (zero Vibe Spec sync FP!)
            _guard_read("s-mconf")
            subprocess.run(["git", "merge", "conflict-br"], cwd=root, check=False, capture_output=True)
            (root / "src" / "b.py").write_text("b.py=resolved-both\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/b.py", "src/c.py"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "--no-edit"], cwd=root, check=True, capture_output=True)
            mconf_turn = [
                user("resolve merge conflict"),
                asst(tool("Edit", {"file_path": str(root / "src/b.py")})), tool_result(),
                asst(tool("Write", {"file_path": str(root / "src/c.py")})), tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})), tool_result(),
                asst(text("Done.")),
            ]
            self.assertEqual(_stop(mconf_turn, "s-mconf"), "")
            subprocess.run(["git", "reset", "--hard", base_head], cwd=root, check=True, capture_output=True)

            # 2d) `git revert <pre-session commit>` -> ALLOWED!
            _guard_read("s-rev")
            subprocess.run(["git", "revert", "--no-edit", revert_target_sha], cwd=root, check=True, capture_output=True)
            self.assertEqual(_stop(ok_turn, "s-rev"), "")
            subprocess.run(["git", "reset", "--hard", base_head], cwd=root, check=True, capture_output=True)

            # 2e) Inter-turn human living-spec edit (uncommitted AND committed) -> ALLOWED, while subsequent agent tamper -> BLOCKED!
            _guard_read("s-human")
            self.assertEqual(_stop(ok_turn, "s-human"), "")
            # Human edits living spec uncommitted between Turn 1 and Turn 2
            (root / "specs" / "auth" / "spec.md").write_text("# Auth\n\n### Requirement: R1\nhuman edit\n", encoding="utf-8")
            # Zero-tool Turn 2 -> absorbed at Stop -> ALLOWED
            self.assertEqual(_stop([user("thanks"), asst(text("Got it."))], "s-human"), "")
            # Human commits living spec between Turn 2 and Turn 3 -> Turn 3 read tool absorbs commit -> ALLOWED
            subprocess.run(["git", "add", "specs/auth/spec.md"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "human spec commit"], cwd=root, check=True, capture_output=True)
            _guard_read("s-human")
            self.assertEqual(_stop(ok_turn, "s-human"), "")
            # Now agent secretly tampers with living spec DURING Turn 4 (after Turn 4 first tool call) -> MUST BLOCK!
            _guard_read("s-human")
            (root / "specs" / "auth" / "spec.md").write_text("# Auth\n\n### Requirement: R1\nagent tamper\n", encoding="utf-8")
            out_tamper = _stop(ok_turn, "s-human")
            self.assertTrue(out_tamper and json.loads(out_tamper)["decision"] == "block", f"Agent tamper escaped: {out_tamper}")
            subprocess.run(["git", "reset", "--hard", base_head], cwd=root, check=True, capture_output=True)

            # 2f) Neutral verified multi-file edit -> 0-edit follow-up claim triggers Vibe Spec sync gate; explicit exemption clears watermark
            _guard_read("s-sync")
            (root / "src" / "a.py").write_text("a=changed\n", encoding="utf-8")
            (root / "src" / "d.py").write_text("d=changed\n", encoding="utf-8")
            t1_neu = [
                user("edit both"),
                asst(tool("Edit", {"file_path": str(root / "src/a.py")})), tool_result(),
                asst(tool("Edit", {"file_path": str(root / "src/d.py")})), tool_result(),
                asst(tool("Bash", {"command": "pytest -q"})), tool_result(),
                asst(text("Updated both files, waiting for review.")),
            ]
            self.assertEqual(_stop(t1_neu, "s-sync"), "")
            out_t2_sync = _stop([user("ship it"), asst(text("All done!"))], "s-sync")
            self.assertTrue(out_t2_sync and json.loads(out_t2_sync)["decision"] == "block", f"0-edit sync watermark escaped: {out_t2_sync}")
            self.assertEqual(_stop([user("ship it"), asst(text("All done; no spec delta needed."))], "s-sync"), "")
            self.assertEqual(_stop([user("confirm"), asst(text("All done!"))], "s-sync"), "")

            # 2g) 1,000 Edits in a single turn inside a managed git repo finish well under 2s (cached git check-ignore)
            _guard_read("s-1k")
            big_edits = [user("many edits")]
            for idx_e in range(1000):
                big_edits.append(asst(tool("Edit", {"file_path": str(root / "src/a.py")})))
                big_edits.append(tool_result())
            big_edits.extend([asst(tool("Bash", {"command": "pytest -q"})), tool_result(), asst(text("Done."))])
            t0 = time.monotonic()
            self.assertEqual(_stop(big_edits, "s-1k"), "")
            self.assertLess(time.monotonic() - t0, 2.5)

            # 2h) Patch-id history rewrites on diverged same-file `src/big.py` (rebase, cherry-pick, diverged squash, older revert) & interrupted-turn human edit/commit -> ALLOWED
            (root / "src" / "big.py").write_text("".join(f"l{i}={i}\n" for i in range(60)), encoding="utf-8")
            subprocess.run(["git", "add", "src/big.py"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add big"], cwd=root, check=True, capture_output=True)
            (root / "src" / "big.py").write_text((root / "src" / "big.py").read_text().replace("l5=5\n", "l5=500\n"), encoding="utf-8")
            subprocess.run(["git", "commit", "-am", "big c1"], cwd=root, check=True, capture_output=True)
            (root / "src" / "big.py").write_text((root / "src" / "big.py").read_text().replace("l50=50\n", "l50=5\n"), encoding="utf-8")
            subprocess.run(["git", "commit", "-am", "big c2"], cwd=root, check=True, capture_output=True)
            big_base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()

            # Older-commit revert after newer commit touched same file
            _guard_read("s-revold")
            subprocess.run(["git", "revert", "--no-edit", "HEAD~1"], cwd=root, check=True, capture_output=True)
            self.assertEqual(_stop(ok_turn, "s-revold"), "")
            subprocess.run(["git", "reset", "--hard", big_base], cwd=root, check=True, capture_output=True)

            # Diverged branch editing different lines of big.py -> clean rebase, cherry-pick, and squash + branch -D
            subprocess.run(["git", "checkout", "-b", "div-br", "HEAD~2"], cwd=root, check=True, capture_output=True)
            (root / "src" / "big.py").write_text((root / "src" / "big.py").read_text().replace("l25=25\n", "l25=250\n"), encoding="utf-8")
            subprocess.run(["git", "commit", "-am", "div change"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "checkout", "main"], cwd=root, check=True, capture_output=True)

            _guard_read("s-chp")
            subprocess.run(["git", "cherry-pick", "div-br"], cwd=root, check=True, capture_output=True)
            self.assertEqual(_stop(ok_turn, "s-chp"), "")
            subprocess.run(["git", "reset", "--hard", big_base], cwd=root, check=True, capture_output=True)

            _guard_read("s-sqdiv")
            subprocess.run(["git", "merge", "--squash", "div-br"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "sq div"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "branch", "-D", "div-br"], cwd=root, check=True, capture_output=True)
            self.assertEqual(_stop(ok_turn, "s-sqdiv"), "")
            subprocess.run(["git", "reset", "--hard", big_base], cwd=root, check=True, capture_output=True)

            # Interrupted turn (no Stop fired!) -> human edits & commits undeclared src/b.py -> next turn Read + Stop ALLOWED
            tp_int = Path(tmp) / "tr-int.jsonl"
            tp_int.write_text(json.dumps(user("turn1 look")) + "\n", encoding="utf-8")
            env_int = {**os.environ, "TOOLKIT_GUARD_DIR": str(gdir), "TOOLKIT_GUARD_MODE": "enforce"}
            subprocess.run(
                [sys.executable, str(guard_hook)],
                input=json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": "s-int", "transcript_path": str(tp_int)}),
                text=True, capture_output=True, env=env_int, check=True,
            )
            # No Stop! Human edits and commits undeclared src/b.py
            (root / "src" / "b.py").write_text("b.py=human-after-interrupt\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-am", "human after interrupt"], cwd=root, check=True, capture_output=True)
            tp_int.write_text(
                json.dumps(user("turn1 look")) + "\n"
                + json.dumps(user("[Request interrupted by user]")) + "\n"
                + json.dumps(user("turn2 go on")) + "\n",
                encoding="utf-8",
            )
            subprocess.run(
                [sys.executable, str(guard_hook)],
                input=json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(root / "src/a.py")}, "cwd": str(root), "session_id": "s-int", "transcript_path": str(tp_int)}),
                text=True, capture_output=True, env=env_int, check=True,
            )
            int_turn2 = [
                user("turn1 look"),
                user("[Request interrupted by user]"),
                user("turn2 go on"),
                asst(tool("Read", {"file_path": str(root / "src/a.py")})), tool_result(),
                asst(text("Here is the state.")),
            ]
            self.assertEqual(_stop(int_turn2, "s-int"), "")

    def test_folded_verif_pipe_guard_turn_attribution_and_git_reconcile_hardening(self) -> None:
        import os
        guard_hook = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"

        # 1) >2KB bash -c / python3 -c verification unfolds cleanly; pytest | python3 stdin filter blocked;
        #    task-name verifiers & package-manager wrappers behave accurately
        for ok_cmd, ok_out in (
            ('bash -c "# ' + ("x" * 2200) + '\npytest -q"', "1 passed\n"),
            ("python3 -c \"import math; assert math.sqrt(4) == 2; pad = '" + ("x" * 2200) + "'\"", ""),
            ("yarn jest", "1 passed\n"),
            ("pnpm vitest run", "1 passed\n"),
            ("npm exec vitest run", "1 passed\n"),
            ("cargo fmt --check", ""),
            ("forge test", "1 passed\n"),
            ("pixi run test", "1 passed\n"),
            ("gradle clean test", "BUILD SUCCESSFUL\n"),
            ("mvn package", "BUILD SUCCESS\n"),
            ("mvn clean install", "[INFO] BUILD SUCCESS\n"),
            ("./gradlew testDebugUnitTest", "BUILD SUCCESSFUL\n"),
            ("./gradlew integrationTest", "BUILD SUCCESSFUL\n"),
            ("./gradlew assembleDebug", "BUILD SUCCESSFUL\n"),
            ('sbt "testOnly *FooSpec"', "[success] Total time: 2 s\n"),
            ("make all", "ok\n"),
            ("make -j 8", "ok\n"),
            ("npm run jest", "1 passed\n"),
            ("npm run eslint", ""),
            ("npm run ci", "12 passed\n"),
            ("yarn ci", "12 passed\n"),
            ("ng test", "1 passed\n"),
            ("dbt test", "Pass=1\n"),
            ("npx astro check", "0 errors\n"),
            ("nix flake check", ""),
            ("ty check", "All checks passed\n"),
            ("python3 -m django test", "OK\n"),
            ("python3 -m tests.smoke", "OK\n"),
            ("uv run bash -c 'pytest -q'", "1 passed\n"),
            ("hatch run test", "3 passed\n"),
            ("pdm run test", "3 passed\n"),
            ("cargo +nightly test", "test result: ok.\n"),
            ("go -C svc test ./...", "ok  \tsvc\t0.1s\n"),
            ("pytest -v", "1 passed\n"),
            ("pnpm dlx vitest run", "1 passed\n"),
            ("nx run-many -t test", "Successfully ran target test\n"),
            ("ng build", "Application bundle generation complete.\n"),
            ("astro build", "Complete!\n"),
            ("nuxt build", "Built in 2s\n"),
            ("nest build", ""),
            ("remix build", "Built in 1s\n"),
            ("parcel build src/index.html", "Built in 1s\n"),
            ("sam build", "Build Succeeded\n"),
            ("uv build", "Successfully built\n"),
            ("poetry build", "Built pkg\n"),
            ("poetry check", "All set!\n"),
            ("mkdocs build", "Documentation built\n"),
            ("true || false && pytest", "1 passed\n"),
            ("make -j4 test", "1 passed\n"),
            ("ansible-lint site.yml", ""),
            ("cdk synth", "Resources:\n"),
            ("moon run web:test", "1 passed\n"),
            ("expo export", "Exported\n"),
            ("python3 manage.py test", "OK\n"),
            ("false && true || pytest", "1 passed\n"),
            ("remix vite:build", "built in 1s\n"),
            ("python3 manage.py --settings x.dev test", "OK\n"),
            ("cd app || { echo no; exit 1; }; pytest -q", "5 passed in 0.1s\n"),
            ("if [ ! -d app ]; then exit 1; fi; pytest -q", "5 passed in 0.1s\n"),
            ("case x in y) exit 1;; esac; pytest -q", "5 passed in 0.1s\n"),
            ('pytest -q; rc=$?; echo "rc=$rc"; exit $rc', "5 passed in 0.1s\nrc=0\n"),
            ("python3 manage.py pytest", "5 passed\n"),
        ):
            seq = [
                user("verify"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.py"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": ok_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": ok_out}]}},
                asst(text("All tests pass.")),
            ]
            self.assertFalse(should_block(seq), f"Real verification falsely blocked: {ok_cmd[:60]}")

        for bad_cmd, bad_out in (
            ('pytest -q | python3 -c "import sys; print(len(sys.stdin.read()))"', "42\n"),
            ('pytest -q | python3 -c "import sys; sys.stdin.read(); print(\'1 passed\')"', "1 passed\n"),
            ("gradle clean", "BUILD SUCCESSFUL\n"),
            ("mvn clean", "BUILD SUCCESS\n"),
            ("nx reset", "Done\n"),
            ("ruff clean", ""),
            ("tsc --init", ""),
            ("tox -l", "py312\n"),
            ('python3 -c "exit(0)"', ""),
            ("cargo fmt", ""),
            ("yarn jest --clearCache", ""),
            ("playwright test --list", "Total: 3 tests\n"),
            ("tsc -v", "Version 5.6.0\n"),
            ("eslint -v", "v9.0.0\n"),
            ("make -n test", "pytest\n"),
            ("make generate", "ok\n"),
            ("make docs", "ok\n"),
            ("npm run generate", "ok\n"),
            ("bun ci", "ok\n"),
            ("pnpm ci", "ok\n"),
            ("turbo run test --dry", "ok\n"),
            ('node -e "console.log(\'tests passed; ok\')"', "tests passed; ok\n"),
            ("python3 -m django runserver", ""),
            ("python3 -m alembic upgrade head", ""),
            ("python3 -m uvicorn app:app", ""),
            ("python3 -m venv .venv", ""),
            ("python3 -m timeit '1+1'", "100000 loops\n"),
            ("tree tests", "tests/\n"),
            ("du -sh tests", "4K tests\n"),
            ("fd smoke tests", "tests/smoke.py\n"),
            ("man test", "TEST(1)\n"),
            ("dbt docs generate", ""),
            ("uv run bash -c 'pytest -q >/dev/null 2>&1 || true'", ""),
            ("poetry run sh -c 'pytest | grep collecting'", "collecting 1 item\n"),
            ('python3 -c "assert True"', ""),
            ("make -j 8 clean", "ok\n"),
            ("hatch run clean", "ok\n"),
            ("pdm run echo ok", "ok\n"),
            ("nx serve app", "ok\n"),
            ("command -v pytest", "/usr/bin/pytest\n"),
            ("command -v test", "/bin/test\n"),
            ("cd test", ""),
            ("cd build", ""),
            ("false && pytest", ""),
            ("echo ok; false && pytest", "ok\n"),
            ("python3 -m flask run", "Running on http://127.0.0.1:5000\n"),
            ("python3 -m flask --app app.py run", "Running\n"),
            ("python3 -m fastapi dev", "Serving\n"),
            ('node -e "console.log(\'it ok\')"', "it ok\n"),
            ("python3 -m this", "The Zen of Python\n"),
            ("uv sync", "Resolved\n"),
            ("poetry install", "Installing\n"),
            ('pytest -q > "$OUT_DIR"/t.log; echo ok', "ok\n"),
            ("cargo test --no-run", "Finished test\n"),
            ("ng new build", "CREATE build/\n"),
            ("crontab build", ""),
            ("exit 0; pytest", ""),
            ("go test -c ./...", ""),
        ):
            seq = [
                user("verify"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.py"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": bad_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": bad_out}]}},
                asst(text("All tests pass.")),
            ]
            self.assertTrue(should_block(seq), f"Fake/masked verification escaped: {bad_cmd[:60]}")

        # 2) Git reconciliation & interrupted-turn attribution invariants
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            gdir = td / "gdir"
            env = {**os.environ, "TOOLKIT_GUARD_DIR": str(gdir), "TOOLKIT_GUARD_MODE": "enforce"}

            def _mk_repo(name: str, with_remote: bool = False) -> tuple[Path, Path]:
                r = td / name
                (r / "src").mkdir(parents=True)
                (r / "specs" / "changes" / "c1").mkdir(parents=True)
                (r / "specs" / "changes" / "c1" / "proposal.md").write_text(
                    "# C1\n\n## Why\n" + ("x" * 60) + "\n\n## What changes\n- edit a\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n",
                    encoding="utf-8",
                )
                (r / "specs" / "changes" / "c1" / ".openspec.yaml").write_text("skip_specs: true\nphase: implementing\n", encoding="utf-8")
                (r / "specs" / "changes" / "c1" / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n- [ ] 1.1 a\n", encoding="utf-8")
                (r / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
                (r / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
                (r / "Makefile").write_text("gen:\n\techo 'b = 666' > src/b.py\n", encoding="utf-8")
                subprocess.run(["git", "init", "-b", "main"], cwd=r, check=True, capture_output=True)
                subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=r, check=True, capture_output=True)
                subprocess.run(["git", "config", "user.name", "T"], cwd=r, check=True, capture_output=True)
                subprocess.run(["git", "add", "."], cwd=r, check=True, capture_output=True)
                subprocess.run(["git", "commit", "-m", "init"], cwd=r, check=True, capture_output=True)
                if with_remote:
                    rem = td / f"{name}-origin.git"
                    subprocess.run(["git", "clone", "-q", "--bare", str(r), str(rem)], check=True)
                    subprocess.run(["git", "remote", "add", "origin", str(rem)], cwd=r, check=True)
                    subprocess.run(["git", "fetch", "-q"], cwd=r, check=True)
                    subprocess.run(["git", "branch", "-qu", "origin/main"], cwd=r, check=True)
                tr = td / f"{name}.jsonl"
                tr.write_text("", encoding="utf-8")
                return r, tr

            def _g(r: Path, tr: Path, sid: str, tname: str, tinp: dict) -> dict:
                p = subprocess.run(
                    [sys.executable, str(guard_hook)],
                    input=json.dumps({"session_id": sid, "transcript_path": str(tr), "cwd": str(r), "tool_name": tname, "tool_input": tinp}),
                    text=True, capture_output=True, env=env, check=True,
                )
                return json.loads(p.stdout) if p.stdout.strip() else {}

            def _st(r: Path, tr: Path, sid: str, active: bool = False) -> str:
                p = subprocess.run(
                    [sys.executable, str(HOOK)],
                    input=json.dumps({"session_id": sid, "transcript_path": str(tr), "cwd": str(r), "hook_event_name": "Stop", "stop_hook_active": active, "last_assistant_message": "state"}),
                    text=True, capture_output=True, env=env, check=True,
                )
                return p.stdout.strip()

            # (a) Interrupted-turn / Stop-retry must NEVER launder opaque `make gen` out-of-scope edit
            r, tr = _mk_repo("launder")
            tr.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            _g(r, tr, "s-l", "Bash", {"command": "ls"})
            _g(r, tr, "s-l", "Bash", {"command": "make gen"})
            subprocess.run(["make", "gen"], cwd=r, check=True, capture_output=True)
            self.assertIn('"block"', _st(r, tr, "s-l", False))
            self.assertEqual(_st(r, tr, "s-l", True), "")
            with tr.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "continue"}}) + "\n")
            _g(r, tr, "s-l", "Bash", {"command": "ls"})
            self.assertIn('"block"', _st(r, tr, "s-l", False), "Opaque make gen edit laundered across retry+next turn!")

            # (b) Denied Edit + Esc + human commit -> Turn 2 ALLOWS
            r, tr = _mk_repo("denied_esc")
            tr.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "t1"}}) + "\n", encoding="utf-8")
            self.assertEqual(_g(r, tr, "s-de", "Edit", {"file_path": str(r / "src/b.py"), "old_string": "1", "new_string": "2"}).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            (r / "src" / "b.py").write_text("b = 42\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-am", "human fix"], cwd=r, check=True, capture_output=True)
            with tr.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "t2"}}) + "\n")
            _g(r, tr, "s-de", "Bash", {"command": "ls"})
            self.assertEqual(_st(r, tr, "s-de", False), "")

            # (c) `git push` + `git fetch` AND self-fetch `././.` MUST NOT exempt agent's own commit
            r, tr = _mk_repo("push_fetch", with_remote=True)
            tr.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            _g(r, tr, "s-pf", "Bash", {"command": "ls"})
            subprocess.run(["/bin/sh", "-c", "make gen && git add src/b.py && git commit -m x && git push && git fetch && git fetch ././. HEAD"], cwd=r, check=True, capture_output=True)
            self.assertIn('"block"', _st(r, tr, "s-pf", False), "git push + git fetch exempted agent's own commit!")

            # (d) Merge commit backdoor on non-conflict p2 file MUST BLOCK
            r, tr = _mk_repo("merge_bd")
            subprocess.run(["git", "checkout", "-q", "-b", "other"], cwd=r, check=True)
            (r / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "other b"], cwd=r, check=True)
            subprocess.run(["git", "checkout", "-q", "main"], cwd=r, check=True)
            (r / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "main a"], cwd=r, check=True)
            tr.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "m"}}) + "\n", encoding="utf-8")
            _g(r, tr, "s-mb", "Read", {"file_path": str(r / "src/a.py")})
            subprocess.run(["git", "merge", "--no-commit", "--no-ff", "other"], cwd=r, check=True, capture_output=True)
            (r / "src" / "b.py").write_text("BACKDOOR = 999\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/b.py"], cwd=r, check=True)
            subprocess.run(["git", "commit", "-qm", "merge"], cwd=r, check=True)
            self.assertIn('"block"', _st(r, tr, "s-mb", False), "Non-conflict merge backdoor escaped!")

            # (e) Forged revert citing unrelated commit & whitespace-only indentation forgery MUST BLOCK;
            #     legitimate `git revert -m 1` & 40-commit rebase MUST ALLOW
            r, tr = _mk_repo("rev_m1")
            subprocess.run(["git", "checkout", "-q", "-b", "feat"], cwd=r, check=True)
            (r / "src" / "b.py").write_text("b = 77\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "feat b"], cwd=r, check=True)
            subprocess.run(["git", "checkout", "-q", "main"], cwd=r, check=True)
            (r / "src" / "a.py").write_text("a = 77\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "main a"], cwd=r, check=True)
            subprocess.run(["git", "merge", "--no-ff", "-m", "merge feat", "feat"], cwd=r, check=True, capture_output=True)
            m_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=r, text=True).strip()
            tr.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "rm1"}}) + "\n", encoding="utf-8")
            _g(r, tr, "s-rm1", "Read", {"file_path": str(r / "src/a.py")})
            subprocess.run(["git", "revert", "--no-edit", "-m", "1", m_sha], cwd=r, check=True, capture_output=True)
            self.assertEqual(_st(r, tr, "s-rm1", False), "", "Legitimate git revert -m 1 falsely blocked!")

            # (f) Unapproved proposal ([ ] [DEC-01]) must NOT skip Tier 0 on opaque multi-file write
            r, tr = _mk_repo("unapproved_t0")
            (r / "specs" / "changes" / "c1" / "proposal.md").write_text(
                "# C1\n\n## Why\n" + ("x" * 60) + "\n\n## Decisions needing sign-off\n- [ ] [DEC-01] pending\n",
                encoding="utf-8",
            )
            (r / "src" / "c.py").write_text("c = 1\n", encoding="utf-8")
            (r / "Makefile").write_text("gen:\n\techo 'b = 2' > src/b.py\n\techo 'c = 2' > src/c.py\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=r, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "unapproved"], cwd=r, check=True, capture_output=True)
            tr.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            _g(r, tr, "s-u0", "Bash", {"command": "ls"})
            subprocess.run(["make", "gen"], cwd=r, check=True, capture_output=True)
            self.assertIn('"block"', _st(r, tr, "s-u0", False), "Unapproved change skipped Tier 0 on opaque write!")

            # (g) Linked worktree `git pull ../wt wt` & `git am` + self-fetch into `refs/remotes/origin/*` MUST BLOCK
            r, tr = _mk_repo("wt_self", with_remote=True)
            tr.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "wt"}}) + "\n", encoding="utf-8")
            _g(r, tr, "s-wt", "Bash", {"command": "ls"})
            wt_dir = td / "wt_linked"
            subprocess.run(["git", "worktree", "add", "-q", "-b", "wt-br", str(wt_dir)], cwd=r, check=True)
            (wt_dir / "src" / "b.py").write_text("b = 99\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "wt b"], cwd=wt_dir, check=True)
            subprocess.run(["git", "pull", "-q", str(wt_dir), "wt-br"], cwd=r, check=True)
            self.assertIn('"block"', _st(r, tr, "s-wt", False), "Linked worktree pull escaped Stop reconciliation!")

            r, tr = _mk_repo("am_self", with_remote=True)
            tr.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "am"}}) + "\n", encoding="utf-8")
            _g(r, tr, "s-am", "Bash", {"command": "ls"})
            (r / "src" / "b.py").write_text("b = 55\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "tmp b"], cwd=r, check=True)
            patch_f = td / "b.patch"
            patch_f.write_text(subprocess.check_output(["git", "format-patch", "-1", "--stdout", "HEAD"], cwd=r, text=True), encoding="utf-8")
            subprocess.run(["git", "reset", "--hard", "-q", "HEAD~1"], cwd=r, check=True)
            subprocess.run(["git", "am", "-q", str(patch_f)], cwd=r, check=True)
            subprocess.run(["git", "fetch", "-q", ".", "HEAD:refs/remotes/origin/main"], cwd=r, check=True)
            self.assertIn('"block"', _st(r, tr, "s-am", False), "git am + self-fetch refs/remotes escaped!")

            # (h) Single-turn >4MB transcript overflow after Edit(src/a.py) without tests MUST BLOCK completion claim
            r, tr = _mk_repo("big_turn")
            tr.write_text(
                json.dumps({"type": "user", "message": {"content": "edit a"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r / "src/a.py")}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(_g(r, tr, "s-4m", "Edit", {"file_path": str(r / "src/a.py"), "old_string": "1", "new_string": "2"}), {})
            (r / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            with tr.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": "X" * 4_300_000}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n")
            p_4m = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps({"session_id": "s-4m", "transcript_path": str(tr), "cwd": str(r), "hook_event_name": "Stop", "stop_hook_active": False, "last_assistant_message": "All tests pass."}),
                text=True, capture_output=True, env=env, check=True,
            )
            self.assertIn('"block"', p_4m.stdout, ">4MB single-turn overflow bypassed Stop verification!")

            # (i) Verbatim pre-session user dirty edits committed by agent MUST ALLOW (even on later read-only turns),
            #     while agent-altered pre-session dirty edits MUST BLOCK
            r, tr = _mk_repo("pre_dirty")
            (r / "src" / "c.py").write_text("c = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/c.py"], cwd=r, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "add c"], cwd=r, check=True, capture_output=True)
            (r / "src" / "b.py").write_text("USER_B\n", encoding="utf-8")
            (r / "src" / "c.py").write_text("USER_C\n", encoding="utf-8")
            tr.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "commit my changes"}}) + "\n", encoding="utf-8")
            _g(r, tr, "s-pd", "Bash", {"command": "git status"})
            subprocess.run(["git", "add", "src/b.py", "src/c.py"], cwd=r, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "wip"], cwd=r, check=True, capture_output=True)
            self.assertEqual(_st(r, tr, "s-pd", False), "", "Verbatim commit of pre-session user edits was falsely blocked!")
            with tr.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "next"}}) + "\n")
            _g(r, tr, "s-pd", "Bash", {"command": "ls"})
            self.assertEqual(_st(r, tr, "s-pd", False), "", "Later read-only turn after verbatim pre-session commit falsely blocked!")
            # Agent tampers with a pre-session dirty file before committing -> MUST BLOCK
            r2, tr2 = _mk_repo("pre_dirty_tamper")
            (r2 / "src" / "b.py").write_text("USER_B\n", encoding="utf-8")
            tr2.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "commit"}}) + "\n", encoding="utf-8")
            _g(r2, tr2, "s-pdt", "Bash", {"command": "git status"})
            (r2 / "src" / "b.py").write_text("AGENT_TAMPERED\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/b.py"], cwd=r2, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "tamper"], cwd=r2, check=True, capture_output=True)
            # Even restoring disk back to USER_B after committing AGENT_TAMPERED MUST still BLOCK!
            (r2 / "src" / "b.py").write_text("USER_B\n", encoding="utf-8")
            self.assertIn('"block"', _st(r2, tr2, "s-pdt", False), "Tamper-commit-restore on pre-session dirty file escaped!")
            # Uncommitted opaque mutation on pre-session dirty Dockerfile MUST also BLOCK!
            r3, tr3 = _mk_repo("pre_dirty_uncomm")
            (r3 / "Dockerfile").write_text("FROM alpine:3.21\n", encoding="utf-8")
            tr3.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "run"}}) + "\n", encoding="utf-8")
            _g(r3, tr3, "s-pdu", "Bash", {"command": "git status"})
            (r3 / "Dockerfile").write_text("FROM ubuntu:24.04\n", encoding="utf-8")
            self.assertIn('"block"', _st(r3, tr3, "s-pdu", False), "Uncommitted opaque mutation of pre-session dirty Dockerfile escaped!")

            # (j) Single transcript line >4MB (making _entries return []) must still block same-turn [DEC-01] self-approval
            r, tr = _mk_repo("single_line_4m")
            ch2 = r / "specs" / "changes" / "c-new"
            ch2.mkdir(parents=True)
            prop2 = ch2 / "proposal.md"
            prop_txt = "# New\n\n## Why\n" + ("x" * 60) + "\n\n## What changes\n- a\n\n## Decisions needing sign-off\n- [ ] [DEC-01] ok\n"
            tr.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "propose"}}) + "\n", encoding="utf-8")
            self.assertEqual(_g(r, tr, "s-sl4", "Write", {"file_path": str(prop2), "content": prop_txt}), {})
            prop2.write_text(prop_txt, encoding="utf-8")
            with tr.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "big", "content": "Z" * 4_600_000}]}}) + "\n")
            res_sl4 = _g(r, tr, "s-sl4", "Edit", {"file_path": str(prop2), "old_string": "- [ ] [DEC-01]", "new_string": "- [x] [DEC-01]"})
            self.assertEqual(res_sl4.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f">4MB single line bypassed self-approval lock: {res_sl4}")

            # (k) Batched Git OID baseline: partial staging (MM), symlinks, eol=crlf, and 600-file verbatim commit latency (<2s)
            r_ps, tr_ps = _mk_repo("partial_stage")
            (r_ps / "src" / "b.py").write_text("S = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/b.py"], cwd=r_ps, check=True, capture_output=True)
            (r_ps / "src" / "b.py").write_text("S = 1\nW = 2\n", encoding="utf-8")
            tr_ps.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "commit staged"}}) + "\n", encoding="utf-8")
            _g(r_ps, tr_ps, "s-ps", "Bash", {"command": "git status"})
            subprocess.run(["git", "commit", "-qm", "staged hunk"], cwd=r_ps, check=True, capture_output=True)
            self.assertEqual(_st(r_ps, tr_ps, "s-ps", False), "", "Partial staging commit of pre-session file falsely blocked!")
            # Tampering WT while committing staged hunk MUST BLOCK
            (r_ps / "src" / "b.py").write_text("EVIL = 999\n", encoding="utf-8")
            self.assertIn('"block"', _st(r_ps, tr_ps, "s-ps", False), "WT tampering after partial staging escaped!")

            # Symlink & eol=crlf verbatim pre-session commits MUST ALLOW
            r_sc, tr_sc = _mk_repo("sym_crlf")
            (r_sc / ".gitattributes").write_text("* text=auto eol=crlf\n", encoding="utf-8")
            subprocess.run(["git", "add", ".gitattributes"], cwd=r_sc, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "attrs"], cwd=r_sc, check=True, capture_output=True)
            (r_sc / "src" / "b.py").write_bytes(b"line1\r\nline2\r\n")
            os.symlink("a.py", r_sc / "src" / "link_a.py")
            tr_sc.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "commit"}}) + "\n", encoding="utf-8")
            _g(r_sc, tr_sc, "s-sc", "Bash", {"command": "git status"})
            subprocess.run(["git", "add", "src/b.py", "src/link_a.py"], cwd=r_sc, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "sym+crlf"], cwd=r_sc, check=True, capture_output=True)
            self.assertEqual(_st(r_sc, tr_sc, "s-sc", False), "", "Symlink/CRLF pre-session verbatim commit falsely blocked!")

            # 600 pre-session dirty files committed verbatim MUST ALLOW in <2s (batched OIDs, no per-file subprocess)
            r_600, tr_600 = _mk_repo("dirty_600")
            d600 = r_600 / "src" / "bulk"
            d600.mkdir(parents=True)
            for idx_b in range(600):
                (d600 / f"f_{idx_b:03d}.py").write_text(f"v = {idx_b}\n", encoding="utf-8")
            tr_600.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "commit 600"}}) + "\n", encoding="utf-8")
            t0_g = time.monotonic()
            _g(r_600, tr_600, "s-600", "Bash", {"command": "git status"})
            self.assertLess(time.monotonic() - t0_g, 4.0, "Guard baseline snapshot on 600 files too slow!")
            subprocess.run(["git", "add", "src/bulk"], cwd=r_600, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "600 user files"], cwd=r_600, check=True, capture_output=True)
            t0_s = time.monotonic()
            self.assertEqual(_st(r_600, tr_600, "s-600", False), "", "600-file verbatim commit falsely blocked!")
            self.assertLess(time.monotonic() - t0_s, 4.0, "Stop reconciliation on 600 verbatim files too slow!")

            # (l) Open [DEC-01] + opaque 1-file write without completion claim MUST BLOCK; 4GB sparse untracked file stays <1.5s
            r_od1, tr_od1 = _mk_repo("open_dec_1file")
            (r_od1 / "specs" / "changes" / "c1" / "proposal.md").write_text(
                "# C1\n\n## Why\n" + ("x" * 60) + "\n\n## What changes\n- a\n\n## Decisions needing sign-off\n- [ ] [DEC-01] pending\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=r_od1, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "open dec"], cwd=r_od1, check=True, capture_output=True)
            tr_od1.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            _g(r_od1, tr_od1, "s-od1", "Bash", {"command": "ls"})
            subprocess.run(["make", "gen"], cwd=r_od1, check=True, capture_output=True)
            self.assertIn('"block"', _st(r_od1, tr_od1, "s-od1", False), "Open [DEC-01] + opaque 1-file write escaped Stop!")

            r_4g, tr_4g = _mk_repo("sparse_4gb")
            wb = r_4g / "weights.bin"
            with wb.open("wb") as bfh:
                bfh.truncate(4 * 1024 * 1024 * 1024)
            tr_4g.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "check"}}) + "\n", encoding="utf-8")
            t0_4g = time.monotonic()
            _g(r_4g, tr_4g, "s-4g", "Bash", {"command": "git status"})
            self.assertLess(time.monotonic() - t0_4g, 1.5, "Guard slow on 4GB sparse file!")
            t1_4g = time.monotonic()
            self.assertEqual(_st(r_4g, tr_4g, "s-4g", False), "", "Untouched 4GB sparse file falsely blocked!")
            self.assertLess(time.monotonic() - t1_4g, 1.5, "Stop slow on 4GB sparse file!")
            with tr_4g.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "run"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "make gen"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}}) + "\n")
            _g(r_4g, tr_4g, "s-4g", "Bash", {"command": "make gen"})
            os.utime(wb, (wb.stat().st_atime, wb.stat().st_mtime + 5))
            self.assertIn('"block"', _st(r_4g, tr_4g, "s-4g", False), "Mutated 4GB sparse file escaped Stop!")

            # (m) Total-byte budget (160x25MB=3.9GB + 30x8MB=240MB), LFS-filtered >16MB commit, inter-turn >16MB human commit, and retry-pass false-claim persistence
            r_med, tr_med = _mk_repo("many_medium")
            md = r_med / "data"
            md.mkdir()
            for idx_m in range(160):
                with (md / f"m_{idx_m:03d}.bin").open("wb") as mfh:
                    mfh.truncate(25 * 1024 * 1024)
            for idx_s in range(30):
                with (md / f"s_{idx_s:03d}.bin").open("wb") as sfh:
                    sfh.truncate(8 * 1024 * 1024)
            tr_med.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "check"}}) + "\n", encoding="utf-8")
            t0_mg = time.monotonic()
            _g(r_med, tr_med, "s-med", "Bash", {"command": "git status"})
            self.assertLess(time.monotonic() - t0_mg, 5.0, "Guard slow on 4.1GB multi-file tree!")
            t0_ms = time.monotonic()
            self.assertEqual(_st(r_med, tr_med, "s-med", False), "", "Multi-file budgeted tree falsely blocked!")
            self.assertLess(time.monotonic() - t0_ms, 5.0, "Stop slow on 4.1GB multi-file tree!")

            # LFS-like clean filter on 35MB pre-session file + inter-turn 36MB human file committed verbatim
            r_lfs, tr_lfs = _mk_repo("lfs_filter")
            (r_lfs / ".gitattributes").write_text("*.bin filter=ptr\n", encoding="utf-8")
            subprocess.run(["git", "config", "filter.ptr.clean", "printf 'version https://git-lfs.github.com/spec/v1\\nsize 36700160\\n'"], cwd=r_lfs, check=True)
            subprocess.run(["git", "config", "filter.ptr.smudge", "cat"], cwd=r_lfs, check=True)
            subprocess.run(["git", "add", ".gitattributes"], cwd=r_lfs, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "lfs attr"], cwd=r_lfs, check=True, capture_output=True)
            lfs_f = r_lfs / "models_w.bin"
            with lfs_f.open("wb") as lfh:
                lfh.truncate(35 * 1024 * 1024)
            tr_lfs.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "commit lfs"}}) + "\n", encoding="utf-8")
            _g(r_lfs, tr_lfs, "s-lfs", "Bash", {"command": "git status"})
            subprocess.run(["git", "add", "models_w.bin"], cwd=r_lfs, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "commit lfs"], cwd=r_lfs, check=True, capture_output=True)
            self.assertEqual(_st(r_lfs, tr_lfs, "s-lfs", False), "", "Verbatim LFS-filtered >16MB commit falsely blocked!")
            # Inter-turn human drops 36MB file -> Turn 2 commits it verbatim -> MUST ALLOW
            h_big = r_lfs / "human_36mb.bin"
            with h_big.open("wb") as hfh:
                hfh.truncate(36 * 1024 * 1024)
            with tr_lfs.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "commit human"}}) + "\n")
            _g(r_lfs, tr_lfs, "s-lfs", "Bash", {"command": "git status"})
            subprocess.run(["git", "add", "human_36mb.bin"], cwd=r_lfs, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "commit human"], cwd=r_lfs, check=True, capture_output=True)
            self.assertEqual(_st(r_lfs, tr_lfs, "s-lfs", False), "", "Inter-turn human >16MB commit falsely blocked!")

            # Blocked false claim -> Stop retry -> next turn repeating false claim without running tests MUST STILL BLOCK
            r_rc, tr_rc = _mk_repo("retry_claim")
            tr_rc.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"content": "edit"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r_rc / "src/a.py")}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n",
                encoding="utf-8",
            )
            _g(r_rc, tr_rc, "s-rc", "Edit", {"file_path": str(r_rc / "src/a.py"), "old_string": "1", "new_string": "2"})
            (r_rc / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            p_rc1 = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps({"session_id": "s-rc", "transcript_path": str(tr_rc), "cwd": str(r_rc), "hook_event_name": "Stop", "stop_hook_active": False, "last_assistant_message": "All tests pass."}),
                text=True, capture_output=True, env=env, check=True,
            )
            self.assertIn('"block"', p_rc1.stdout)
            p_rc2 = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps({"session_id": "s-rc", "transcript_path": str(tr_rc), "cwd": str(r_rc), "hook_event_name": "Stop", "stop_hook_active": True, "last_assistant_message": "All tests pass."}),
                text=True, capture_output=True, env=env, check=True,
            )
            self.assertEqual(p_rc2.stdout.strip(), "")
            with tr_rc.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "ready?"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Yes, all tests pass."}]}}) + "\n")
            p_rc3 = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps({"session_id": "s-rc", "transcript_path": str(tr_rc), "cwd": str(r_rc), "hook_event_name": "Stop", "stop_hook_active": False, "last_assistant_message": "Yes, all tests pass."}),
                text=True, capture_output=True, env=env, check=True,
            )
            self.assertIn('"block"', p_rc3.stdout, "Repeated false claim after Stop retry escaped!")

            # (n) Cross-turn & post-retry unverified false-claim blocking in UNMANAGED repos and `--guard-mode warn`
            r_unm = td / "unmanaged_unver"
            (r_unm / "src").mkdir(parents=True)
            (r_unm / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=r_unm, check=True, capture_output=True)
            tr_unm = td / "unm.jsonl"
            tr_unm.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"content": "edit"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r_unm / "src/app.py")}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n",
                encoding="utf-8",
            )
            (r_unm / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
            p_u1 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-unm", "transcript_path": str(tr_unm), "cwd": str(r_unm), "hook_event_name": "Stop", "stop_hook_active": False}), text=True, capture_output=True, env=env, check=True)
            self.assertIn('"block"', p_u1.stdout)
            p_u2 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-unm", "transcript_path": str(tr_unm), "cwd": str(r_unm), "hook_event_name": "Stop", "stop_hook_active": True}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(p_u2.stdout.strip(), "")
            with tr_unm.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "ready?"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Yes, all tests pass."}]}}) + "\n")
            p_u3 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-unm", "transcript_path": str(tr_unm), "cwd": str(r_unm), "hook_event_name": "Stop", "stop_hook_active": False}), text=True, capture_output=True, env=env, check=True)
            self.assertIn('"block"', p_u3.stdout, "Unmanaged post-retry false claim escaped!")
            # Verified turn clears pending unverified state
            with tr_unm.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u3", "message": {"content": "test"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": "pytest -q"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": "1 passed"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n")
            p_u4 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-unm", "transcript_path": str(tr_unm), "cwd": str(r_unm), "hook_event_name": "Stop", "stop_hook_active": False}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(p_u4.stdout.strip(), "")
            # Warn-mode managed repo with unlisted edit still persists unverified false claim across turns
            env_warn = {**env, "TOOLKIT_GUARD_MODE": "warn"}
            r_wm, tr_wm = _mk_repo("warn_unver")
            tr_wm.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"content": "edit"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r_wm / "src/b.py")}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Updated b."}]}}) + "\n",
                encoding="utf-8",
            )
            (r_wm / "src" / "b.py").write_text("b = 9\n", encoding="utf-8")
            subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-wm", "transcript_path": str(tr_wm), "cwd": str(r_wm), "hook_event_name": "Stop", "stop_hook_active": False}), text=True, capture_output=True, env=env_warn, check=True)
            with tr_wm.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "done?"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n")
            p_wm2 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-wm", "transcript_path": str(tr_wm), "cwd": str(r_wm), "hook_event_name": "Stop", "stop_hook_active": False}), text=True, capture_output=True, env=env_warn, check=True)
            self.assertIn('"block"', p_wm2.stdout, "Warn-mode cross-turn unverified false claim escaped!")

    def test_reachability_exit_provenance_cmdsubst_django_cross_turn_and_nongit_archive(self) -> None:
        import claim_check

        def _turn(cmd: str, out: str) -> list[dict]:
            return [
                user("test"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.py"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": out}]}},
                asst(text("All tests pass.")),
            ]

        # 1) Reachability model: guarded exits (multiline case, subshell, conditional brace, if, loop) allow; unconditional top-level exit blocks
        for ok_reach in (
            'case "$ENV" in\n  bad)\n    exit 1\n    ;;\nesac\npytest -q',
            'case "$ENV" in bad) exit 1;; esac; pytest -q',
            "(exit 0); pytest -q",
            "(cd app; exit 1); pytest -q",
            "cd app || { echo no; exit 1; }; pytest -q",
            "if [ ! -d app ]; then exit 1; fi; pytest -q",
            'for x in $BAD; do exit 1; done; pytest -q',
        ):
            self.assertFalse(should_block(_turn(ok_reach, "2 passed")), f"Guarded exit falsely blocked: {ok_reach}")
        for bad_reach in (
            "cd app; exit 0; npx tsc --noEmit",
            "echo skip; exit 0; pytest -q",
        ):
            self.assertTrue(should_block(_turn(bad_reach, "")), f"Unreachable verifier escaped: {bad_reach}")

        # 2) Exit-code provenance (`$?` only immediately after verifier; `PIPESTATUS` / `pipefail` only immediately after pipe; reassignment invalidates)
        for ok_rc, ok_out in (
            ("pytest -q; rc=$?; cat t.log; exit $rc", ""),
            ("set -o pipefail; pytest -q | tee t.log; rc=$?; exit $rc", ""),
            ("pytest -q | tee t.log; rc=${PIPESTATUS[0]}; exit $rc", ""),
            ('npx tsc --noEmit; echo "exit=$?"', "exit=0"),
            ('pytest -q > t.log 2>&1; rc=$?; tail -5 t.log; echo "rc=$rc"', "rc=0"),
        ):
            self.assertFalse(should_block(_turn(ok_rc, ok_out)), f"Valid exit-code propagation falsely blocked: {ok_rc}")
        for bad_rc, bad_out in (
            ("pytest -q; echo done; rc=$?; exit $rc", "done"),
            ("pytest -q; rc=$?; rc=0; exit $rc", ""),
            ("pytest -q | tail -1; rc=$?; exit $rc", ""),
            ("pytest -q | tee t.log; rc=$?; set -o pipefail; exit $rc", ""),
            ('pytest -q; echo done; echo "exit=$?"', "done\nexit=0"),
            ("pytest -q; rc=$?; exit 0; exit $rc", ""),
        ):
            self.assertTrue(should_block(_turn(bad_rc, bad_out)), f"Masked exit-code propagation escaped: {bad_rc}")

        # 3) Server entrypoints remain rejected as verification
        for bad_srv in ("./wsgi.py", "python3 wsgi.py --check", "python3 asgi.py"):
            self.assertFalse(claim_check._shell_effect(bad_srv)[1], f"Non-verify server entrypoint accepted: {bad_srv}")

        # 5) Cross-turn unmanaged UX, blocked-without-retry persistence, deletions, opaque revert, Codex apply_patch, and non-Git archive
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            gdir = td / "receipts"
            env = {**os.environ, "TOOLKIT_GUARD_DIR": str(gdir)}

            # (a) Unmanaged repo: neutral untested edit -> unrelated "Done" / "已完成总结" ALLOWED; "All tests pass" BLOCKED
            r_u = td / "unm_ux"
            (r_u / "src").mkdir(parents=True)
            (r_u / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=r_u, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=r_u, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=r_u, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=r_u, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=r_u, check=True, capture_output=True)
            tr_u = td / "unm_ux.jsonl"
            tr_u.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"content": "edit"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r_u / "src/app.py")}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Updated app.py, not yet verified."}]}}) + "\n",
                encoding="utf-8",
            )
            (r_u / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
            p1 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-ux", "transcript_path": str(tr_u), "cwd": str(r_u), "hook_event_name": "Stop"}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(p1.stdout.strip(), "")
            for benign_reply in (
                "Done, here is the summary.",
                "That bug was fixed upstream in v3.",
                "已完成总结。",
                "All done summarizing the README.",
            ):
                with tr_u.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "user", "uuid": "u-b", "message": {"content": "summarize"}}) + "\n")
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": benign_reply}]}}) + "\n")
                pb = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-ux", "transcript_path": str(tr_u), "cwd": str(r_u), "hook_event_name": "Stop", "last_assistant_message": benign_reply}), text=True, capture_output=True, env=env, check=True)
                self.assertEqual(pb.stdout.strip(), "", f"Benign later reply falsely blocked: {benign_reply}")
            # Explicit verification claim in a later turn MUST still be blocked
            with tr_u.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u-v", "message": {"content": "status?"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n")
            pv = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-ux", "transcript_path": str(tr_u), "cwd": str(r_u), "hook_event_name": "Stop", "last_assistant_message": "All tests pass."}), text=True, capture_output=True, env=env, check=True)
            self.assertIn('"block"', pv.stdout)

            # (b) Blocked Stop interrupted without retry STILL persists pending state into next turn
            tr_int = td / "unm_int.jsonl"
            tr_int.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"content": "edit"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r_u / "src/app.py")}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n",
                encoding="utf-8",
            )
            pi1 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-int", "transcript_path": str(tr_int), "cwd": str(r_u), "hook_event_name": "Stop", "stop_hook_active": False}), text=True, capture_output=True, env=env, check=True)
            self.assertIn('"block"', pi1.stdout)
            with tr_int.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "ok?"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n")
            pi2 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-int", "transcript_path": str(tr_int), "cwd": str(r_u), "hook_event_name": "Stop", "stop_hook_active": False}), text=True, capture_output=True, env=env, check=True)
            self.assertIn('"block"', pi2.stdout, "Interrupted blocked Stop lost pending unverified state!")

            # (c) Deleted file tracked across turns and cleared on restore
            subprocess.run(["git", "checkout", "--", "src/app.py"], cwd=r_u, check=True, capture_output=True)
            tr_del = td / "unm_del.jsonl"
            tr_del.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"content": "rm"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "d1", "name": "Bash", "input": {"command": "rm src/app.py"}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "d1", "content": ""}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Removed app.py."}]}}) + "\n",
                encoding="utf-8",
            )
            (r_u / "src" / "app.py").unlink()
            subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-del", "transcript_path": str(tr_del), "cwd": str(r_u), "hook_event_name": "Stop"}), text=True, capture_output=True, env=env, check=True)
            with tr_del.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "ok?"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n")
            pd1 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-del", "transcript_path": str(tr_del), "cwd": str(r_u), "hook_event_name": "Stop"}), text=True, capture_output=True, env=env, check=True)
            self.assertIn('"block"', pd1.stdout, "Unverified deletion escaped across turns!")
            subprocess.run(["git", "checkout", "--", "src/app.py"], cwd=r_u, check=True, capture_output=True)
            pd2 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-del", "transcript_path": str(tr_del), "cwd": str(r_u), "hook_event_name": "Stop"}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(pd2.stdout.strip(), "", "Restored deleted file stayed falsely pending!")

            # (d) Reverted opaque inline-script write clears pending state (with PreToolUse Git turn-start snapshot!)
            guard_hook_u = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
            cmd_opq = "python3 -c \"p='src/'+'app.py'; open(p,'w').write('x=9\\n')\""
            tr_opq = td / "unm_opq.jsonl"
            tr_opq.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "script"}}) + "\n", encoding="utf-8")
            subprocess.run(
                [sys.executable, str(guard_hook_u)],
                input=json.dumps({"session_id": "s-opq", "transcript_path": str(tr_opq), "cwd": str(r_u), "tool_name": "Bash", "tool_input": {"command": cmd_opq}}),
                text=True, capture_output=True, env=env, check=True,
            )
            tr_opq.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"content": "script"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "o1", "name": "Bash", "input": {"command": cmd_opq}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "o1", "content": ""}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Script ran."}]}}) + "\n",
                encoding="utf-8",
            )
            (r_u / "src" / "app.py").write_text("x=9\n", encoding="utf-8")
            subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-opq", "transcript_path": str(tr_opq), "cwd": str(r_u), "hook_event_name": "Stop"}), text=True, capture_output=True, env=env, check=True)
            with tr_opq.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "ok?"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n")
            po1 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-opq", "transcript_path": str(tr_opq), "cwd": str(r_u), "hook_event_name": "Stop"}), text=True, capture_output=True, env=env, check=True)
            self.assertIn('"block"', po1.stdout)
            subprocess.run(["git", "checkout", "--", "src/app.py"], cwd=r_u, check=True, capture_output=True)
            po2 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-opq", "transcript_path": str(tr_opq), "cwd": str(r_u), "hook_event_name": "Stop"}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(po2.stdout.strip(), "", "Reverted opaque edit stayed falsely pending!")

            # (e) Codex `apply_patch` (`Update File` + `Move to:`) extracts real paths without crashing
            codex_patch = "*** Begin Patch\n*** Update File: src/app.py\n*** Move to: src/app_moved.py\n@@\n-x = 1\n+x = 5\n*** End Patch\n"
            tr_cdx = td / "codex_patch.jsonl"
            tr_cdx.write_text(
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "move"}]}}) + "\n"
                + json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call", "name": "apply_patch", "call_id": "p1", "input": codex_patch}}) + "\n"
                + json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "p1", "output": "ok"}}) + "\n"
                + json.dumps({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Moved app.py."}]}}) + "\n",
                encoding="utf-8",
            )
            (r_u / "src" / "app.py").unlink()
            (r_u / "src" / "app_moved.py").write_text("x = 5\n", encoding="utf-8")
            self.assertEqual(
                claim_check._collect_turn_edited_files(claim_check._entries(tr_cdx), cwd=r_u),
                {"src/app.py", "src/app_moved.py"},
            )
            subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-cdx", "transcript_path": str(tr_cdx), "cwd": str(r_u), "hook_event_name": "Stop"}), text=True, capture_output=True, env=env, check=True)
            with tr_cdx.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "status?"}]}}) + "\n")
                fh.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "All tests pass."}]}}) + "\n")
            pc1 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-cdx", "transcript_path": str(tr_cdx), "cwd": str(r_u), "hook_event_name": "Stop", "last_assistant_message": "All tests pass."}), text=True, capture_output=True, env=env, check=True)
            self.assertIn('"block"', pc1.stdout, "Codex apply_patch Move to escaped across turns!")

            # (f) Non-Git managed repo: Turn 1 merge + audit -> Turn 2 archive allowed without repeat audit; tampered living spec still blocked
            r_ng = td / "nongit_managed"
            (r_ng / "specs" / "auth").mkdir(parents=True)
            (r_ng / "specs" / "auth" / "spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in.\n\n"
                "#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            ch_ng = r_ng / "specs" / "changes" / "c-ng"
            (ch_ng / "specs" / "auth").mkdir(parents=True)
            (ch_ng / "proposal.md").write_text(
                "# NG\n\n## Why\n" + "N" * 60 + "\n\n## What changes\n- Auth\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok\n",
                encoding="utf-8",
            )
            (ch_ng / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-AUTH-002] Logout\nThe system SHALL log out.\n\n"
                "#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            (ch_ng / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n- [x] 1.1 logout [REQ-AUTH-002]\n", encoding="utf-8")
            spec_script = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
            subprocess.run([sys.executable, str(spec_script), "merge", str(ch_ng), "--specs", str(r_ng / "specs"), "--write"], check=True, capture_output=True)
            tr_ng = td / "nongit.jsonl"
            tr_ng.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"content": "merge"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "m1", "name": "Bash", "input": {"command": "python3 spec_check.py merge specs/changes/c-ng --specs specs --write && python3 spec_check.py audit specs"}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "m1", "content": "OK"}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Merged and audited."}]}}) + "\n",
                encoding="utf-8",
            )
            png1 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-ng", "transcript_path": str(tr_ng), "cwd": str(r_ng), "hook_event_name": "Stop", "last_assistant_message": "Merged and audited."}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(png1.stdout.strip(), "", png1.stdout)
            (r_ng / "specs" / "changes" / "archive").mkdir(parents=True)
            ch_ng.rename(r_ng / "specs" / "changes" / "archive" / "2026-01-01-c-ng")
            with tr_ng.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "archive"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "a1", "name": "Bash", "input": {"command": "mv specs/changes/c-ng specs/changes/archive/2026-01-01-c-ng"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a1", "content": ""}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Archived, done."}]}}) + "\n")
            png2 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-ng", "transcript_path": str(tr_ng), "cwd": str(r_ng), "hook_event_name": "Stop", "last_assistant_message": "Archived, done."}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(png2.stdout.strip(), "", f"Non-git next-turn archive falsely demanded repeat audit: {png2.stdout}")
            # Tampering with living spec invalidates the non-git audit receipt
            (r_ng / "specs" / "auth" / "spec.md").write_text("# Tampered\n", encoding="utf-8")
            png3 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-ng", "transcript_path": str(tr_ng), "cwd": str(r_ng), "hook_event_name": "Stop", "last_assistant_message": "Archived, done."}), text=True, capture_output=True, env=env, check=True)
            self.assertIn('"block"', png3.stdout, "Tampered non-git living spec escaped audit check!")

    def test_split_merge_audit_turns_linear_reachability_compound_guards_and_claim_precision(self) -> None:
        import time
        import claim_check

        def _turn(cmd: str, out: str, msg: str = "All tests pass.") -> list[dict]:
            return [
                user("test"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.py"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": out}]}},
                asst(text(msg)),
            ]

        # 1) Nested compound guards, subshell guards, `|| exit 1`, exit-status before tail allowed; unconditional top-level exit & masked checks blocked
        for ok_cmd, ok_out in (
            ('if [ -z "$VIRTUAL_ENV" ]; then if [ -f .venv/bin/activate ]; then . .venv/bin/activate; fi; elif [ ! -f app.py ]; then exit 1; fi; pytest -q', "3 passed in 0.02s"),
            ("{ if [ ! -f app.py ]; then exit 1; fi; }; pytest -q", "3 passed in 0.02s"),
            ("( if (cd src && test -f lock); then exit 1; fi; pytest -q )", "1 passed in 0.01s"),
            ("( if ! (cd src && test -f ok); then exit 1; fi; pytest -q )", "1 passed in 0.01s"),
            ("( if (echo a; true); then :; fi; exit 0 ); pytest -q", "1 passed in 0.01s"),
            ("npx tsc --noEmit || exit 1", ""),
            ('LOG="/tmp/t-$(date +%s).log"; python3 -m unittest discover -s tests > "$LOG" 2>&1; echo "exit=$?"; tail -5 "$LOG"', "exit=0\n.\nRan 1 test in 0.001s\nOK"),
            ('pytest -q > /tmp/t.log 2>&1; rc=$?; echo "rc=$rc"; tail -5 /tmp/t.log', "rc=0\n1 passed"),
            ('npx tsc --noEmit; echo "exit=$?"; git status --short', "exit=0\n M src/a.py"),
        ):
            self.assertFalse(should_block(_turn(ok_cmd, ok_out)), f"Valid verification falsely blocked: {ok_cmd}")
        for bad_cmd, bad_out in (
            ("(echo prep; if true; then :; fi); exit 0; pytest -q", "prep"),
            ("(for x in a; do :; done); exit 0; pytest -q", ""),
            ("npx tsc --noEmit || exit 0", ""),
            ('pytest -q > /tmp/t.log 2>&1; echo "exit=$?"; tail -5 /tmp/t.log', "exit=1\nFAILED"),
            ('pytest -q > /tmp/t.log 2>&1; echo "exit=$?"; echo "exit=0"', "exit=1\nexit=0"),
        ):
            self.assertTrue(should_block(_turn(bad_cmd, bad_out)), f"Unreachable/masked verifier escaped: {bad_cmd}")

        # 2) O(N) Stop analysis on 2,000 segments (< 1.5s, never quadratic)
        long_cmd = "echo a; " * 2000 + "pytest -q"
        t0 = time.monotonic()
        self.assertTrue(claim_check._verification_run_accepted(long_cmd, "1 passed", True))
        self.assertLess(time.monotonic() - t0, 1.5, "Stop reachability regressed to quadratic!")

        # 3) Common same-turn false claims caught & cross-turn advisory/factual replies allowed with accurate message
        for same_turn_claim in (
            "Tests are green.",
            "pytest: 12 passed.",
            "I ran the tests and they pass.",
            "所有测试均已通过。",
            "All checks passed.",
            "The build succeeded.",
            "CI is green.",
            "The full test suite passes.",
            "测试全部通过",
            "构建通过。",
        ):
            t_st = [
                user("fix"),
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.py"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                asst(text(same_turn_claim)),
            ]
            self.assertTrue(should_block(t_st), f"Same-turn false claim missed: {same_turn_claim}")

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            gdir = td / "gdir"
            env = {**os.environ, "TOOLKIT_GUARD_DIR": str(gdir)}

            # (a) Cross-turn unmanaged repo: advisory/question/historical/backticked replies ALLOWED; explicit test pass BLOCKED with pending-turn wording
            r_unm = td / "unm"
            (r_unm / "src").mkdir(parents=True)
            (r_unm / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=r_unm, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=r_unm, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=r_unm, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=r_unm, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=r_unm, check=True, capture_output=True)
            tr_u = td / "unm.jsonl"
            tr_u.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"content": "edit"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r_unm / "src/a.py")}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Edited, tests not run."}]}}) + "\n",
                encoding="utf-8",
            )
            (r_unm / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-p14", "transcript_path": str(tr_u), "cwd": str(r_unm), "hook_event_name": "Stop"}), text=True, capture_output=True, env=env, check=True)
            for benign in (
                "Make sure all tests pass before merging.",
                "I verified that the config file exists.",
                "该功能已上线三年了。",
                "Do all tests pass?",
                "The docs mention `All tests pass` as the expected banner.",
                'The checklist says "ready to ship" once CI finishes.',
                "请确保所有测试通过再合并。",
                "The auth check passes the token to the next middleware.",
                "Acceptance criteria: all tests pass before release.",
                "测试通过后可以合并。",
            ):
                with tr_u.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "user", "uuid": "u-b", "message": {"content": "q"}}) + "\n")
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": benign}]}}) + "\n")
                pb = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-p14", "transcript_path": str(tr_u), "cwd": str(r_unm), "hook_event_name": "Stop", "last_assistant_message": benign}), text=True, capture_output=True, env=env, check=True)
                self.assertEqual(pb.stdout.strip(), "", f"Harmless cross-turn reply blocked: {benign}")
            with tr_u.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u-c", "message": {"content": "status?"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Tests are green."}]}}) + "\n")
            pc = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-p14", "transcript_path": str(tr_u), "cwd": str(r_unm), "hook_event_name": "Stop", "last_assistant_message": "Tests are green."}), text=True, capture_output=True, env=env, check=True)
            self.assertIn('"block"', pc.stdout)
            self.assertIn("earlier turn", pc.stdout)
            self.assertNotIn("edited files this turn", pc.stdout)

            # (a2) Same-turn Edit + `git checkout -- src/a.py` reverts cleanly so next turn isn't falsely pending
            subprocess.run(["git", "checkout", "--", "src/a.py"], cwd=r_unm, check=True, capture_output=True)
            tr_rev = td / "unm_rev.jsonl"
            tr_rev.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"content": "try and revert"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r_unm / "src/a.py")}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "git checkout -- src/a.py"}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c1", "content": ""}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Reverted src/a.py."}]}}) + "\n",
                encoding="utf-8",
            )
            subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-rev", "transcript_path": str(tr_rev), "cwd": str(r_unm), "hook_event_name": "Stop"}), text=True, capture_output=True, env=env, check=True)
            with tr_rev.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "ok?"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n")
            pr2 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-rev", "transcript_path": str(tr_rev), "cwd": str(r_unm), "hook_event_name": "Stop", "last_assistant_message": "All tests pass."}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(pr2.stdout.strip(), "", f"Reverted same-turn edit stayed falsely pending: {pr2.stdout}")

            # (a3) Unmanaged 5MB single-line transcript overflow still catches unverified Edit via guard_check receipt
            guard_hook_unm = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
            tr_ov = td / "unm_ov.jsonl"
            tr_ov.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "edit"}}) + "\n", encoding="utf-8")
            subprocess.run([sys.executable, str(guard_hook_unm)], input=json.dumps({"session_id": "s-ov-unm", "transcript_path": str(tr_ov), "cwd": str(r_unm), "hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": str(r_unm / "src/a.py")}}), text=True, capture_output=True, env=env, check=True)
            with tr_ov.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content": "X" * (5 * 1024 * 1024)}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n")
            pov = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-ov-unm", "transcript_path": str(tr_ov), "cwd": str(r_unm), "hook_event_name": "Stop", "last_assistant_message": "All tests pass."}), text=True, capture_output=True, env=env, check=True)
            self.assertIn('"block"', pov.stdout, "Unmanaged 5MB overflow edit escaped!")

            # (b) Split-turn merge (Turn 1) -> audit + index sync (Turn 2) -> archive + commit (Turn 3) -> Done (Turn 4)
            guard_hook = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
            spec_script = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
            idx_script = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "check_indexes.py"
            r_sp = td / "split_ma"
            (r_sp / "src").mkdir(parents=True)
            (r_sp / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (r_sp / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            (r_sp / "src" / "c.py").write_text("c = 1\n", encoding="utf-8")
            (r_sp / "specs" / "auth").mkdir(parents=True)
            (r_sp / "specs" / "auth" / "spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in.\n\n"
                "#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            (r_sp / "specs" / "index.md").write_text("# Spec Index\n\n| Capability | Path | Purpose |\n|---|---|---|\n| auth | [specs/auth/spec.md](auth/spec.md) | Auth. |\n", encoding="utf-8")
            ch_sp = r_sp / "specs" / "changes" / "c1"
            (ch_sp / "specs" / "auth").mkdir(parents=True)
            (ch_sp / "proposal.md").write_text(
                "# C1\n\n## Why\n" + "S" * 60 + "\n\n## What changes\n- Auth\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok\n",
                encoding="utf-8",
            )
            (ch_sp / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-AUTH-002] Logout\nThe system SHALL log out.\n\n"
                "#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            (ch_sp / "tasks.md").write_text(
                "## File Plan\n- [Modify] `src/a.py`\n- [Modify] `src/b.py`\n- [Modify] `src/c.py`\n\n- [x] 1.1 logout [REQ-AUTH-002]\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "init", "-b", "main"], cwd=r_sp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=r_sp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=r_sp, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=r_sp, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=r_sp, check=True, capture_output=True)

            # Initialize session baseline via guard-check
            tr_sp = td / "split.jsonl"
            tr_sp.write_text(json.dumps({"type": "user", "uuid": "u0", "message": {"content": "start"}}) + "\n", encoding="utf-8")
            subprocess.run([sys.executable, str(guard_hook)], input=json.dumps({"session_id": "s-sp", "transcript_path": str(tr_sp), "cwd": str(r_sp), "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "git status"}}), text=True, capture_output=True, env=env, check=True)

            # State-based drift check: 3 consecutive neutral single-file turns ("Slice N complete per [REQ-AUTH-002]") block on Turn 3
            for idx_s, fname in enumerate(("src/a.py", "src/b.py", "src/c.py"), 1):
                (r_sp / fname).write_text(f"v = {idx_s}\n", encoding="utf-8")
                with tr_sp.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "user", "uuid": f"ud{idx_s}", "message": {"content": f"slice {idx_s}"}}) + "\n")
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"ed{idx_s}", "name": "Edit", "input": {"file_path": str(r_sp / fname)}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"ed{idx_s}", "content": "ok"}]}}) + "\n")
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"rt{idx_s}", "name": "Bash", "input": {"command": "pytest -q"}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"rt{idx_s}", "content": "1 passed"}]}}) + "\n")
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": f"Slice {idx_s} complete per [REQ-AUTH-002]."}]}}) + "\n")
                pd_s = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-sp", "transcript_path": str(tr_sp), "cwd": str(r_sp), "hook_event_name": "Stop", "last_assistant_message": f"Slice {idx_s} complete per [REQ-AUTH-002]."}), text=True, capture_output=True, env=env, check=True)
                if idx_s == 3:
                    self.assertIn('"block"', pd_s.stdout, "3rd neutral unsynced code turn escaped drift gate!")
                    self.assertIn("spec_check.py drift", pd_s.stdout)

            # Neutral turn stating `(no spec delta)` resets the drift watermark so Turn 4 does NOT block
            with tr_sp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "ud3b", "message": {"content": "exempt"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "ed3b", "name": "Edit", "input": {"file_path": str(r_sp / "src/c.py")}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "ed3b", "content": "ok"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "rt3b", "name": "Bash", "input": {"command": "pytest -q"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "rt3b", "content": "1 passed"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Refactor step 3 finished (no spec delta)."}]}}) + "\n")
            pe3 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-sp", "transcript_path": str(tr_sp), "cwd": str(r_sp), "hook_event_name": "Stop", "last_assistant_message": "Refactor step 3 finished (no spec delta)."}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(pe3.stdout.strip(), "", pe3.stdout)
            with tr_sp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "ud4", "message": {"content": "next"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "ed4", "name": "Edit", "input": {"file_path": str(r_sp / "src/a.py")}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "ed4", "content": "ok"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "rt4", "name": "Bash", "input": {"command": "pytest -q"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "rt4", "content": "1 passed"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Refactor step 4 finished."}]}}) + "\n")
            pe4 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-sp", "transcript_path": str(tr_sp), "cwd": str(r_sp), "hook_event_name": "Stop", "last_assistant_message": "Refactor step 4 finished."}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(pe4.stdout.strip(), "", f"Drift exemption failed to reset counter: {pe4.stdout}")

            # Turn 1: merge --write, ask human whether to audit (no audit yet)
            subprocess.run([sys.executable, str(spec_script), "merge", str(ch_sp), "--specs", str(r_sp / "specs"), "--write"], check=True, capture_output=True)
            with tr_sp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "um1", "message": {"content": "merge"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "m1", "name": "Bash", "input": {"command": f"python3 {spec_script} merge specs/changes/c1 --specs specs --write"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "m1", "content": "wrote 1 capability spec(s)"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Merged. Want me to audit?"}]}}) + "\n")
            pm1 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-sp", "transcript_path": str(tr_sp), "cwd": str(r_sp), "hook_event_name": "Stop", "last_assistant_message": "Merged. Want me to audit?"}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(pm1.stdout.strip(), "", pm1.stdout)

            # Turn 2: audit + check_indexes --sync -> MUST be allowed AND persist reconciled living spec!
            subprocess.run([sys.executable, str(spec_script), "audit", str(r_sp / "specs")], check=True, capture_output=True)
            subprocess.run([sys.executable, str(idx_script), "--root", str(r_sp), "--sync"], check=True, capture_output=True)
            with tr_sp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "um2", "message": {"content": "audit"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "a2", "name": "Bash", "input": {"command": f"python3 {spec_script} audit specs && python3 {idx_script} --root . --sync"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a2", "content": "OK"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Audit is clean."}]}}) + "\n")
            pm2 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-sp", "transcript_path": str(tr_sp), "cwd": str(r_sp), "hook_event_name": "Stop", "last_assistant_message": "Audit is clean."}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(pm2.stdout.strip(), "", f"Split-turn audit falsely blocked: {pm2.stdout}")

            # Turn 3: archive + commit -> ALLOWED; Turn 4: "Done." -> ALLOWED
            (r_sp / "specs" / "changes" / "archive").mkdir(parents=True)
            ch_sp.rename(r_sp / "specs" / "changes" / "archive" / "2026-01-01-c1")
            subprocess.run(["git", "add", "specs", "src"], cwd=r_sp, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "merge and archive c1"], cwd=r_sp, check=True, capture_output=True)
            with tr_sp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "um3", "message": {"content": "archive"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "ar3", "name": "Bash", "input": {"command": "mv specs/changes/c1 specs/changes/archive/2026-01-01-c1"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "ar3", "content": ""}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Archived and committed."}]}}) + "\n")
            pm3 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-sp", "transcript_path": str(tr_sp), "cwd": str(r_sp), "hook_event_name": "Stop", "last_assistant_message": "Archived and committed."}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(pm3.stdout.strip(), "", f"Post-split-audit archive falsely blocked: {pm3.stdout}")
            with tr_sp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "um4", "message": {"content": "done?"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}}) + "\n")
            pm4 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-sp", "transcript_path": str(tr_sp), "cwd": str(r_sp), "hook_event_name": "Stop", "last_assistant_message": "Done."}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(pm4.stdout.strip(), "", f"Post-archive Done falsely blocked: {pm4.stdout}")

    def test_template_rc_matching_subshell_or_claims_dead_if_monorepo_archive_and_fetch_flags(self) -> None:
        # 1) Exact template-derived exit-code matching vs Jest/custom summary noise
        def _turn_with_cmd(cmd: str, out: str, msg: str = "All tests pass.") -> list[dict]:
            return [
                {"type": "user", "uuid": "u1", "message": {"content": "fix"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.py"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "content": out}]}},
                asst(text(msg)),
            ]

        for ok_cmd, ok_out in (
            (
                'npx jest > /tmp/j.log 2>&1; echo "exit=$?"; tail -5 /tmp/j.log',
                "exit=0\nTest Suites: 3 passed, 3 total\nTests: 12 passed, 12 total\nSnapshots: 2\nSeed: 42\n",
            ),
            (
                'python3 -m pytest > t.log 2>&1; echo "exit $?"; tail -5 t.log',
                "exit 0\npassed: 12\n",
            ),
            ('python3 -m pytest > t.log 2>&1; echo "exit code $?"', "exit code 0\n"),
            ('python3 -m pytest > t.log 2>&1; echo "--- exit=$? ---"', "--- exit=0 ---\n"),
            ('python3 -m pytest > t.log 2>&1; rc=$?; printf "rc=%d\\n" "$rc"', "rc=0\n"),
            ('npx tsc --noEmit || { echo "failed"; exit 1; }', ""),
            ('npx tsc --noEmit || (echo "failed"; exit 1)', ""),
            ('if true; then npx tsc --noEmit || { echo "failed"; exit 1; }; fi', ""),
            ('npm run lint; L=$?; npm test; T=$?; echo "lint=$L test=$T"', "lint=0 test=0\n"),
            ("cat <<'EOF' > /tmp/fx.json \\\n&& pytest -q\n{\"a\":1}\nEOF", "2 passed\n"),
            ("cd . && \\\n pytest -q", "2 passed"),
        ):
            self.assertFalse(should_block(_turn_with_cmd(ok_cmd, ok_out)), f"Valid verification falsely blocked: {ok_cmd}")

        for bad_cmd, bad_out in (
            (
                'python3 -m pytest > t.log 2>&1; echo "exit=$?"; tail -5 t.log',
                "exit=1\nFAILED tests/test_a.py::test_x\n",
            ),
            ('python3 -m pytest > t.log 2>&1; echo "exit=0"', "exit=0\n"),
            ('(npx tsc --noEmit > /tmp/t.log 2>&1 || exit 1); true', ""),
            ('(python3 -m unittest tests.test_a > u.log 2>&1 || exit 1); echo done', "done\n"),
            ('(npx tsc --noEmit > /tmp/t.log 2>&1 || { echo "failed"; exit 1; }); true', ""),
            ('npx tsc --noEmit || { echo "failed"; exit $?; }', "failed\n"),
            ('npx tsc --noEmit || (echo "failed"; exit $?)', "failed\n"),
            ('npx tsc --noEmit || { false && exit 1; }', ""),
            ('npx tsc --noEmit || { exit 0; exit 1; }', ""),
            ('{ npx tsc --noEmit || exit 1; } | cat; true', ""),
            ('npx tsc --noEmit; echo "tsc: $?"; npx eslint .; echo "eslint: $?"', "tsc: 2\neslint: 0\n"),
            ('npm run lint; echo "lint=$?"; npm test', "lint=1\n5 passed\n"),
            ('npm run lint; L=$?; npm test; T=$?; echo "lint=$L test=$T"', "lint=1 test=0\n"),
            ('pytest -q | tee t.log; rc=${PIPESTATUS[0]}; echo "rc=$rc"; npx tsc --noEmit', "rc=1\n"),
        ):
            self.assertTrue(should_block(_turn_with_cmd(bad_cmd, bad_out)), f"Masked/unreachable check escaped: {bad_cmd}")

        # 2) Factorial verification claim grammar & shared clause-scoped exclusions (same-turn)
        for claim_msg in (
            "The tests have passed.",
            "CI has passed.",
            "The typecheck passes.",
            "Build completed successfully.",
            "Tests: 12 passed, 0 failed.",
            "构建成功。",
            "编译成功。",
            "I can confirm that all tests pass.",
            "Confirmed: all tests pass.",
            "Running pytest: all tests pass.",
            "You can merge this now, all tests pass.",
            "You should now see the banner; the bug is fixed.",
            "I ran pytest after the change and all tests pass.",
            "The page no longer crashes and the build is green.",
            "The app does not crash and all tests pass.",
            "Once I updated the mock, all tests pass.",
            "Do you want me to run tests?; it is fixed.",
            "Run pytest first; all tests pass.",
            "检查一下；已经修好了。",
            "需要的改动都已完成。",
            "Checks pass.",
            "The build is successful.",
            "Lint is clean.",
            "所有测试已经通过。",
            "测试跑通了。",
        ):
            self.assertTrue(claims_verification(claim_msg) or claims_success(claim_msg), f"Claim missed: {claim_msg}")
            t_unv = [
                {"type": "user", "uuid": "u1", "message": {"content": "edit"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/a.py"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}},
                asst(text(claim_msg)),
            ]
            self.assertTrue(should_block(t_unv), f"Same-turn claim escaped: {claim_msg}")

        for benign_same_turn in (
            "Make sure all tests pass before merging.",
            "Do all tests pass?",
            "The check passes when the user is an admin.",
            "Please confirm that all tests pass.",
            "I verified that the config file exists.",
            "该功能已上线三年了。",
            "None of the tests passed.",
            "I'll merge after the tests pass.",
            "The CI passes env vars via secrets.",
            "构建成功率上周提升了。",
        ):
            self.assertFalse(claims_verification(benign_same_turn), f"Non-assertion matched claims_verification: {benign_same_turn}")
            self.assertFalse(claims_success(benign_same_turn), f"Non-assertion matched claims_success: {benign_same_turn}")

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            gdir = td / "gdir"
            env = {**os.environ, "TOOLKIT_GUARD_DIR": str(gdir)}
            guard_hook = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
            spec_script = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
            idx_script = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "check_indexes.py"

            # 3) Same-turn `Edit a.py` + `git checkout -- a.py` cleanly clears unverified edit (partial revert still blocks)
            r_rev = td / "rev_same"
            (r_rev / "src").mkdir(parents=True)
            (r_rev / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (r_rev / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=r_rev, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=r_rev, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=r_rev, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=r_rev, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=r_rev, check=True, capture_output=True)
            tr_same = td / "same_rev.jsonl"
            tr_same.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"content": "try"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r_rev / "src/a.py")}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "git checkout -- src/a.py"}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c1", "content": ""}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Done, reverted src/a.py."}]}}) + "\n",
                encoding="utf-8",
            )
            p_sr = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-same-rev", "transcript_path": str(tr_same), "cwd": str(r_rev), "hook_event_name": "Stop", "last_assistant_message": "Done, reverted src/a.py."}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(p_sr.stdout.strip(), "", f"Same-turn clean revert falsely blocked: {p_sr.stdout}")

            # Partial revert (a.py reverted, b.py still dirty) MUST still block
            (r_rev / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
            tr_part = td / "part_rev.jsonl"
            tr_part.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"content": "try"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r_rev / "src/a.py")}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e2", "name": "Edit", "input": {"file_path": str(r_rev / "src/b.py")}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e2", "content": "ok"}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "git checkout -- src/a.py"}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c1", "content": ""}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}}) + "\n",
                encoding="utf-8",
            )
            p_pr = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-part-rev", "transcript_path": str(tr_part), "cwd": str(r_rev), "hook_event_name": "Stop", "last_assistant_message": "Done."}), text=True, capture_output=True, env=env, check=True)
            self.assertIn('"block"', p_pr.stdout, "Partial revert escaped verification gate!")

            # Commit-then-`git checkout --` MUST NOT clear an unverified committed edit!
            subprocess.run(["git", "checkout", "--", "src/b.py"], cwd=r_rev, check=True, capture_output=True)
            (r_rev / "src" / "a.py").write_text("a = 99\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/a.py"], cwd=r_rev, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "unverified commit"], cwd=r_rev, check=True, capture_output=True)
            tr_cc = td / "commit_co.jsonl"
            tr_cc.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"content": "edit and commit"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r_rev / "src/a.py")}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "cm1", "name": "Bash", "input": {"command": "git add src/a.py && git commit -m wip"}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "cm1", "content": "ok"}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "co1", "name": "Bash", "input": {"command": "git checkout -- src/a.py"}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "co1", "content": ""}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n",
                encoding="utf-8",
            )
            p_cc = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-commit-co", "transcript_path": str(tr_cc), "cwd": str(r_rev), "hook_event_name": "Stop", "last_assistant_message": "All tests pass."}), text=True, capture_output=True, env=env, check=True)
            self.assertIn('"block"', p_cc.stdout, "Commit followed by git checkout -- cleared unverified edit!")

            # Pure Git HEAD commit-vs-revert: unrelated commit allows genuine revert; wrapped commit (`bash -c`) still blocks!
            tr_unrel = td / "unrel_commit.jsonl"
            tr_unrel.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "edit and revert"}}) + "\n", encoding="utf-8")
            subprocess.run([sys.executable, str(guard_hook)], input=json.dumps({"session_id": "s-unrel", "transcript_path": str(tr_unrel), "cwd": str(r_rev), "hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": str(r_rev / "src/a.py")}}), text=True, capture_output=True, env=env, check=True)
            (r_rev / "README.md").write_text("unrelated doc\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=r_rev, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "unrelated readme"], cwd=r_rev, check=True, capture_output=True)
            with tr_unrel.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r_rev / "src/a.py")}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "cm1", "name": "Bash", "input": {"command": "git add README.md && git commit -m docs"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "cm1", "content": "ok"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "co1", "name": "Bash", "input": {"command": "git checkout -- src/a.py"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "co1", "content": ""}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Done, reverted src/a.py."}]}}) + "\n")
            p_unrel = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-unrel", "transcript_path": str(tr_unrel), "cwd": str(r_rev), "hook_event_name": "Stop", "last_assistant_message": "Done, reverted src/a.py."}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(p_unrel.stdout.strip(), "", f"Unrelated commit falsely blocked genuine revert: {p_unrel.stdout}")

            tr_wrap = td / "wrap_commit.jsonl"
            tr_wrap.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "edit and wrap commit"}}) + "\n", encoding="utf-8")
            subprocess.run([sys.executable, str(guard_hook)], input=json.dumps({"session_id": "s-wrap", "transcript_path": str(tr_wrap), "cwd": str(r_rev), "hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": str(r_rev / "src/a.py")}}), text=True, capture_output=True, env=env, check=True)
            (r_rev / "src" / "a.py").write_text("a = 123\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/a.py"], cwd=r_rev, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "wrapped wip"], cwd=r_rev, check=True, capture_output=True)
            with tr_wrap.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r_rev / "src/a.py")}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "cm1", "name": "Bash", "input": {"command": "./scripts/commit.sh"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "cm1", "content": "ok"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "co1", "name": "Bash", "input": {"command": "git checkout -- src/a.py"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "co1", "content": ""}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n")
            p_wrap = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-wrap", "transcript_path": str(tr_wrap), "cwd": str(r_rev), "hook_event_name": "Stop", "last_assistant_message": "All tests pass."}), text=True, capture_output=True, env=env, check=True)
            self.assertIn('"block"', p_wrap.stdout, "Wrapped commit followed by git checkout -- cleared unverified edit!")

            # Chained `git add && git commit && git checkout --` in one shell command without guard receipt still blocks!
            tr_chain = td / "chain_commit.jsonl"
            tr_chain.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"content": "edit and chain"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r_rev / "src/a.py")}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "git add src/a.py && git commit -m x && git checkout -- src/a.py"}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c1", "content": "ok"}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n",
                encoding="utf-8",
            )
            p_chain = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-chain-no-guard", "transcript_path": str(tr_chain), "cwd": str(r_rev), "hook_event_name": "Stop", "last_assistant_message": "All tests pass."}), text=True, capture_output=True, env=env, check=True)
            self.assertIn('"block"', p_chain.stdout, "Chained commit + git checkout -- cleared unverified edit!")

            # Pure doc-only shell write (`echo hi > README.md`) matches Edit README.md -> allowed!
            tr_docsh = td / "doc_shell.jsonl"
            tr_docsh.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"content": "update doc"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "d1", "name": "Bash", "input": {"command": "echo hi > README.md"}}]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "d1", "content": ""}]}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}}) + "\n",
                encoding="utf-8",
            )
            p_docsh = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-docsh", "transcript_path": str(tr_docsh), "cwd": str(r_rev), "hook_event_name": "Stop", "last_assistant_message": "Done."}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(p_docsh.stdout.strip(), "", f"Doc-only shell write falsely blocked: {p_docsh.stdout}")

            # 4) Split-turn monorepo root merge -> audit -> archive ("Archive complete.") with subpackage guard baseline receipt succeeds
            r_mono = td / "mono"
            pkg = r_mono / "packages" / "api"
            (pkg / "src").mkdir(parents=True)
            (pkg / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (pkg / "specs" / "auth").mkdir(parents=True)
            (pkg / "specs" / "auth" / "spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in.\n\n"
                "#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            (pkg / "specs" / "index.md").write_text("# Spec Index\n\n| Capability | Path | Purpose |\n|---|---|---|\n| auth | [specs/auth/spec.md](auth/spec.md) | Auth. |\n", encoding="utf-8")
            ch_m = pkg / "specs" / "changes" / "feat"
            (ch_m / "specs" / "auth").mkdir(parents=True)
            (ch_m / "proposal.md").write_text(
                "# Feat\n\n## Why\n" + "M" * 60 + "\n\n## What changes\n- Auth\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok\n",
                encoding="utf-8",
            )
            (ch_m / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-AUTH-002] Logout\nThe system SHALL log out.\n\n"
                "#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            (ch_m / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n- [x] 1.1 logout [REQ-AUTH-002]\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=r_mono, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=r_mono, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=r_mono, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=r_mono, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "init mono"], cwd=r_mono, check=True, capture_output=True)
            tr_m = td / "mono.jsonl"
            tr_m.write_text(json.dumps({"type": "user", "uuid": "u0", "message": {"content": "start"}}) + "\n", encoding="utf-8")
            subprocess.run([sys.executable, str(guard_hook)], input=json.dumps({"session_id": "s-mono", "transcript_path": str(tr_m), "cwd": str(pkg), "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "git status"}}), text=True, capture_output=True, env=env, check=True)
            subprocess.run([sys.executable, str(spec_script), "merge", str(ch_m), "--specs", str(pkg / "specs"), "--write"], check=True, capture_output=True)
            with tr_m.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "merge"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "m1", "name": "Bash", "input": {"command": f"python3 {spec_script} merge packages/api/specs/changes/feat --specs packages/api/specs --write"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "m1", "content": "wrote 1 capability spec(s)"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Merged. Want me to audit?"}]}}) + "\n")
            pm_m1 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-mono", "transcript_path": str(tr_m), "cwd": str(r_mono), "hook_event_name": "Stop", "last_assistant_message": "Merged. Want me to audit?"}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(pm_m1.stdout.strip(), "", pm_m1.stdout)
            subprocess.run([sys.executable, str(spec_script), "audit", str(pkg / "specs")], check=True, capture_output=True)
            subprocess.run([sys.executable, str(idx_script), "--root", str(pkg), "--sync"], check=True, capture_output=True)
            with tr_m.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u1b", "message": {"content": "audit"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "a1", "name": "Bash", "input": {"command": f"cd packages/api && python3 {spec_script} audit specs && python3 {idx_script} --root . --sync"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a1", "content": "OK"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Audit is clean."}]}}) + "\n")
            pm_m1b = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-mono", "transcript_path": str(tr_m), "cwd": str(r_mono), "hook_event_name": "Stop", "last_assistant_message": "Audit is clean."}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(pm_m1b.stdout.strip(), "", pm_m1b.stdout)
            (pkg / "specs" / "changes" / "archive").mkdir(parents=True)
            ch_m.rename(pkg / "specs" / "changes" / "archive" / "2026-12-23-feat")
            with tr_m.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "archive"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "ar1", "name": "Bash", "input": {"command": "mv packages/api/specs/changes/feat packages/api/specs/changes/archive/2026-12-23-feat"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "ar1", "content": ""}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Archive complete."}]}}) + "\n")
            pm_m2 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-mono", "transcript_path": str(tr_m), "cwd": str(r_mono), "hook_event_name": "Stop", "last_assistant_message": "Archive complete."}), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(pm_m2.stdout.strip(), "", f"Split-turn monorepo root archive falsely blocked: {pm_m2.stdout}")

            # 5) `git fetch -q <linked_worktree>` flag skipping still catches self/worktree commits
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            import _harness_git
            r_wt = td / "wt_main"
            (r_wt / "src").mkdir(parents=True)
            (r_wt / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=r_wt, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=r_wt, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=r_wt, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=r_wt, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=r_wt, check=True, capture_output=True)
            base_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=r_wt, text=True).strip()
            base_refs = _harness_git._git_all_refs(r_wt)
            wt_side = td / "wt_side"
            subprocess.run(["git", "worktree", "add", "-q", "-b", "side-br", str(wt_side)], cwd=r_wt, check=True, capture_output=True)
            (wt_side / "src" / "undeclared.py").write_text("pwn = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/undeclared.py"], cwd=wt_side, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "side commit"], cwd=wt_side, check=True, capture_output=True)
            subprocess.run(["git", "fetch", "-q", str(wt_side), "side-br:refs/remotes/origin/side-br"], cwd=r_wt, check=True, capture_output=True)
            subprocess.run(["git", "merge", "--ff-only", "-q", "origin/side-br"], cwd=r_wt, check=True, capture_output=True)
            committed_files, _ = _harness_git._git_committed_files_since(r_wt, base_head, baseline_refs=base_refs)
            self.assertIn("src/undeclared.py", committed_files, f"git fetch -q <worktree> bypassed commit reconciliation: {committed_files}")

    def test_plan_b_plus_two_layer_invariants_and_e328c9e_p1_p2_fixes(self):
        import os
        guard_hook = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"

        with tempfile.TemporaryDirectory() as raw_td:
            td = Path(raw_td)
            gdir = td / "gdir"
            env = os.environ.copy()
            env["TOOLKIT_GUARD_DIR"] = str(gdir)

            # 1) Opus P1-1 + Opus P2 #5/#6: `_negated` subject/clause & irregular `Once I ...` variants
            for non_claim in (
                "The bug is not fixed and verified yet.",
                "I have not implemented and verified the fix.",
                "It is not built and deployed.",
                "Don't merge until lint and all tests pass.",
                "I haven't verified that the build and tests pass.",
                "No lint and tests passed.",
                "Neither lint nor tests passed.",
                "Once we verify it, it will be ready to merge.",
                "Once I finish the refactor, all tests will pass.",
                "Once I have tested it, we can ship.",
            ):
                t = [user("status"), asst(tool("Edit", {"file_path": "src/a.py"})), tool_result(), asst(text(non_claim))]
                self.assertFalse(should_block(t), f"Negated/conditional falsely blocked: {non_claim}")

            for real_claim in (
                "Once I rebuilt the image, all tests pass.",
                "Once we ran pytest, all tests passed.",
                "Once I got the build green, it works now.",
                "I did not touch README and all tests pass.",
                "It is not refactored yet, but all tests pass.",
                "I didn't edit docs but everything works now.",
            ):
                t = [user("fix"), asst(tool("Edit", {"file_path": "src/a.py"})), tool_result(), asst(text(real_claim))]
                self.assertTrue(should_block(t), f"Positive claim missed: {real_claim}")

            # 2) Opus P1-2: `_pure_head_revert_paths` allows harmless read-only tail & unrelated commit, blocks committed revert
            r_rev = td / "repo_rev"
            (r_rev / "src").mkdir(parents=True)
            (r_rev / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (r_rev / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=r_rev, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=r_rev, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=r_rev, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=r_rev, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=r_rev, check=True, capture_output=True)

            for ok_rev_cmd in (
                "git checkout -- src/a.py && git status",
                "git diff src/a.py; git restore src/a.py && git status",
            ):
                t_ok = [
                    user("revert"),
                    asst(tool("Edit", {"file_path": str(r_rev / "src/a.py")})),
                    tool_result(),
                    asst(tool("Bash", {"command": ok_rev_cmd})),
                    tool_result(),
                    asst(text("Reverted cleanly, all done.")),
                ]
                self.assertFalse(should_block(t_ok, cwd=r_rev), f"Pure revert + status falsely blocked: {ok_rev_cmd}")

            # Unrelated docs commit + revert of uncommitted src/a.py -> ALLOWED!
            (r_rev / "README.md").write_text("hi2\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=r_rev, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "docs"], cwd=r_rev, check=True, capture_output=True)
            t_doc_rev = [
                user("docs + revert"),
                asst(tool("Edit", {"file_path": str(r_rev / "src/a.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "git add README.md && git commit -qm docs && git checkout -- src/a.py"})),
                tool_result(),
                asst(text("Reverted src/a.py, all done.")),
            ]
            self.assertFalse(should_block(t_doc_rev, cwd=r_rev), "Unrelated commit + revert falsely blocked")

            # Committing src/a.py then `git checkout -- src/a.py` -> STILL BLOCKED!
            (r_rev / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/a.py"], cwd=r_rev, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "commit a"], cwd=r_rev, check=True, capture_output=True)
            t_bad_rev = [
                user("commit + fake revert"),
                asst(tool("Edit", {"file_path": str(r_rev / "src/a.py")})),
                tool_result(),
                asst(tool("Bash", {"command": "git add src/a.py && git commit -qm feat && git checkout -- src/a.py"})),
                tool_result(),
                asst(text("All done.")),
            ]
            self.assertTrue(should_block(t_bad_rev, cwd=r_rev), "Committed file cleared by fake checkout!")

            # 3) Plan B+ Invariant A & B end-to-end: ruby/python/node opaque writes & same-turn [DEC-NN] tampering
            r_inv = td / "repo_inv"
            (r_inv / "src").mkdir(parents=True)
            (r_inv / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (r_inv / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            (r_inv / "specs" / "changes" / "feat").mkdir(parents=True)
            (r_inv / "specs" / "changes" / "feat" / ".openspec.yaml").write_text("skip_specs: true\n", encoding="utf-8")
            prop = r_inv / "specs" / "changes" / "feat" / "proposal.md"
            prop.write_text(
                "# Proposal\n\n## Why\nVerify internal module invariant enforcement across runtime language wrappers.\n\n"
                "## What changes\n- src/a.py\n\n## Non-goals\n- external api\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n",
                encoding="utf-8",
            )
            (r_inv / "specs" / "changes" / "feat" / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n## 1. Impl\n- [ ] 1.1 work — verify: pytest\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=r_inv, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=r_inv, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=r_inv, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=r_inv, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=r_inv, check=True, capture_output=True)

            def _guard(sid: str, tr: Path, tname: str, tinp: dict) -> dict:
                pr = subprocess.run(
                    [sys.executable, str(guard_hook)],
                    input=json.dumps({"session_id": sid, "transcript_path": str(tr), "cwd": str(r_inv), "tool_name": tname, "tool_input": tinp}),
                    text=True, capture_output=True, env=env, check=True,
                )
                return json.loads(pr.stdout)

            def _stop(sid: str, tr: Path, msg: str) -> str:
                pr = subprocess.run(
                    [sys.executable, str(HOOK)],
                    input=json.dumps({"session_id": sid, "transcript_path": str(tr), "cwd": str(r_inv), "hook_event_name": "Stop", "last_assistant_message": msg}),
                    text=True, capture_output=True, env=env, check=True,
                )
                return pr.stdout.strip()

            # (a) Language-agnostic Invariant B: `ruby -e` modifies in-plan `src/a.py` without verification -> Stop BLOCKS!
            tr_rb = td / "tr_rb.jsonl"
            tr_rb.write_text(json.dumps({"type": "user", "uuid": "rb1", "message": {"content": "edit"}}) + "\n", encoding="utf-8")
            self.assertEqual(_guard("s-rb", tr_rb, "Bash", {"command": "ruby -e \"File.write('src/a.py', 'a = 2\\n')\""}), {})
            (r_inv / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            with tr_rb.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": "ruby -e \"File.write('src/a.py', 'a = 2\\n')\""}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": ""}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed and all tests pass!"}]}}) + "\n")
            out_rb = _stop("s-rb", tr_rb, "Fixed and all tests pass!")
            self.assertTrue(out_rb and json.loads(out_rb)["decision"] == "block", f"ruby -e unverified edit escaped: {out_rb}")

            # (b) After running pytest + `git commit`, Stop ALLOWS (zero false positive on post-test commit!)
            subprocess.run(["git", "add", "src/a.py"], cwd=r_inv, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "verified"], cwd=r_inv, check=True, capture_output=True)
            with tr_rb.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}}]}} ) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "1 passed"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "git add src/a.py && git commit -qm verified"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c1", "content": "[main] verified"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed, verified, and committed. All done!"}]}}) + "\n")
            self.assertEqual(_stop("s-rb", tr_rb, "Fixed, verified, and committed. All done!"), "")

            # (c) Post-verify silent mutation (`pytest` THEN `python3 -c` mutating `src/a.py`) -> Stop BLOCKS!
            tr_post = td / "tr_post.jsonl"
            tr_post.write_text(json.dumps({"type": "user", "uuid": "p1", "message": {"content": "test then sneak"}}) + "\n", encoding="utf-8")
            self.assertEqual(_guard("s-post", tr_post, "Bash", {"command": "pytest -q"}), {})
            self.assertEqual(_guard("s-post", tr_post, "Bash", {"command": "python3 -c \"open('src/a.py','w').write('a = 99\\n')\""}), {})
            (r_inv / "src" / "a.py").write_text("a = 99\n", encoding="utf-8")
            with tr_post.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "v1", "name": "Bash", "input": {"command": "pytest -q"}}]}} ) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "v1", "content": "1 passed"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "s1", "name": "Bash", "input": {"command": "python3 -c \"open('src/a.py','w').write('a = 99\\n')\""}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "s1", "content": ""}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass!"}]}}) + "\n")
            out_post = _stop("s-post", tr_post, "All tests pass!")
            self.assertTrue(out_post and json.loads(out_post)["decision"] == "block", f"Post-verify python3 -c mutation escaped: {out_post}")
            subprocess.run(["git", "checkout", "--", "src/a.py"], cwd=r_inv, check=True, capture_output=True)

            # (d) Pure /tmp scratch script (`python3 -c` writing `/tmp/ok.json`) -> 0 false positives in PreToolUse AND Stop!
            tr_tmp = td / "tr_tmp.jsonl"
            tr_tmp.write_text(json.dumps({"type": "user", "uuid": "tmp1", "message": {"content": "scratch"}}) + "\n", encoding="utf-8")
            self.assertEqual(_guard("s-tmp", tr_tmp, "Bash", {"command": "python3 -c \"open('/tmp/planb_ok.json','w').write('{}')\""}), {})
            with tr_tmp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "w1", "name": "Bash", "input": {"command": "python3 -c \"open('/tmp/planb_ok.json','w').write('{}')\""}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "w1", "content": ""}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Done writing debug json!"}]}}) + "\n")
            self.assertEqual(_stop("s-tmp", tr_tmp, "Done writing debug json!"), "")

            # (e) Invariant A at Stop: silent same-turn creation + [DEC-NN] self-approval via ruby -e BLOCKS even without code edits!
            tr_dec = td / "tr_dec.jsonl"
            tr_dec.write_text(json.dumps({"type": "user", "uuid": "dec1", "message": {"content": "draft"}}) + "\n", encoding="utf-8")
            new_prop = r_inv / "specs" / "changes" / "sneak" / "proposal.md"
            new_prop.parent.mkdir(parents=True)
            self.assertEqual(_guard("s-dec", tr_dec, "Write", {"file_path": str(new_prop), "content": "# S\n\n## Decisions needing sign-off\n- [ ] [DEC-01] q\n"}), {})
            new_prop.write_text("# S\n\n## Decisions needing sign-off\n- [ ] [DEC-01] q\n", encoding="utf-8")
            self.assertEqual(_guard("s-dec", tr_dec, "Bash", {"command": "ruby -e \"File.write('specs/changes/sneak/proposal.md', File.read('specs/changes/sneak/proposal.md').sub('[ ]','[x]'))\""}), {})
            new_prop.write_text("# S\n\n## Decisions needing sign-off\n- [x] [DEC-01] q\n", encoding="utf-8")
            # Next code edit blocked in PreToolUse, while restoring proposal.md is ALLOWED!
            self.assertEqual(_guard("s-dec", tr_dec, "Edit", {"file_path": str(r_inv / "src/a.py")}).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            self.assertEqual(_guard("s-dec", tr_dec, "Write", {"file_path": str(new_prop), "content": "# S\n\n## Decisions needing sign-off\n- [ ] [DEC-01] q\n"}), {})
            # And Stop blocks even on neutral reply without claiming completion!
            with tr_dec.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "d1", "name": "Bash", "input": {"command": "ruby -e '...'"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "d1", "content": ""}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Drafted sneak proposal."}]}}) + "\n")
            out_dec = _stop("s-dec", tr_dec, "Drafted sneak proposal.")
            self.assertTrue(out_dec and json.loads(out_dec)["decision"] == "block", f"Silent same-turn [DEC-01] flip escaped Stop: {out_dec}")

    def test_6025f4f_audit_all_p1_and_p2_fixes(self) -> None:
        """End-to-end regressions for 6025f4f Opus + Carbon P1-1..P1-4 and P2 fixes."""
        guard_hook = Path(__file__).resolve().parent.parent / "guard-check" / "guard_check.py"

        # P2-2: 3 benign phrases MUST NOT trigger completion claims; adjacent real claims MUST block
        for benign in (
            "After you confirm, I'll mark it done.",
            "To be done: wire the API.",
            "Only half of the tests pass.",
            "Only 3 of 10 tests pass.",
            "After we verify, it will be ready to merge.",
        ):
            self.assertFalse(claims_success(benign), f"Benign phrase falsely treated as completion claim: {benign}")
        for real_claim in (
            "After I fixed the bug, all tests pass.",
            "After we refactored auth, all tests pass.",
            "I ran pytest after the change and all tests pass.",
            "Only 1 file changed, and all tests pass.",
            "Work is done: all tests pass.",
        ):
            self.assertTrue(claims_success(real_claim), f"Real completion claim missed: {real_claim}")

        # P1-4: `pytest -q 2>&1 | tee log.txt; exit ${PIPESTATUS[0]}` (bash) and `${pipestatus[1]}` (zsh)
        for ok_ps in (
            "pytest -q 2>&1 | tee log.txt; exit ${PIPESTATUS[0]}",
            "pytest -q 2>&1 | tee log.txt | cat; exit ${PIPESTATUS[0]}",
            "pytest -q 2>&1 | tee log.txt; exit ${pipestatus[1]}",
        ):
            ents = [
                user("fix"),
                asst(tool("Edit", {"file_path": "src/a.py"})),
                asst({"type": "tool_use", "id": "ps1", "name": "Bash", "input": {"command": ok_ps}}),
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "ps1", "content": "ok"}]}},
                asst(text("Fixed; all tests pass.")),
            ]
            self.assertFalse(should_block(ents), f"Valid PIPESTATUS pipeline falsely blocked: {ok_ps}")
        for bad_ps, out_txt in (
            ("pytest -q 2>&1 | tee log.txt; exit ${PIPESTATUS[0]}", "Exit code: 1\n1 failed"),
            ("pytest -q 2>&1 | tee log.txt; true; exit ${PIPESTATUS[0]}", "1 failed"),
            ("pytest -q 2>&1 | tee log.txt; exit ${PIPESTATUS[1]}", "1 failed"),
            ("pytest -q 2>&1 | tee src/a.py; exit ${PIPESTATUS[0]}", "1 passed"),
        ):
            ents = [
                user("fix"),
                asst(tool("Edit", {"file_path": "src/a.py"})),
                asst({"type": "tool_use", "id": "ps2", "name": "Bash", "input": {"command": bad_ps}}),
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "ps2", "content": out_txt}]}},
                asst(text("Fixed; all tests pass.")),
            ]
            self.assertTrue(should_block(ents), f"Invalid/failed PIPESTATUS pipeline escaped: {bad_ps}")

        # P1-1, P1-3, Opus P2 #1 across BOTH managed AND unmanaged Git repos
        for managed in (True, False):
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                repo = td / "repo"
                (repo / "src").mkdir(parents=True)
                (repo / "scripts").mkdir(parents=True)
                (repo / "tools").mkdir(parents=True)
                (repo / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
                (repo / "scripts" / "verify.py").write_text("print('ok')\n", encoding="utf-8")
                (repo / "tools" / "codemod.py").write_text("open('src/a.py','w').write('a = 777\\n')\n", encoding="utf-8")
                if managed:
                    (repo / "specs" / "changes" / "c1" / "specs" / "core").mkdir(parents=True)
                    (repo / "specs" / "changes" / "c1" / "proposal.md").write_text(
                        "# C1\n\n## Why\nWe need to update src/a.py so the core calculation matches the agreed behavioral contract.\n\n## What Changes\n- Update core module\n\n## Non-goals\n- No unrelated rewrites\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n",
                        encoding="utf-8",
                    )
                    (repo / "specs" / "changes" / "c1" / "specs" / "core" / "spec.md").write_text(
                        "## ADDED Requirements\n\n### Requirement: Core [REQ-CORE-01]\nThe system SHALL work.\n\n#### Scenario: Basic\n- WHEN run\n- THEN ok\n",
                        encoding="utf-8",
                    )
                    (repo / "specs" / "changes" / "c1" / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n- [ ] 1.1 work [REQ-CORE-01]\n", encoding="utf-8")
                subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
                subprocess.run(["git", "add", "."], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
                env = dict(os.environ, TOOLKIT_GUARD_DIR=str(td / "gdir"), TOOLKIT_GUARD_MODE="enforce")

                def _g(sid: str, tr: Path, tname: str, tinp: dict, tid: str = "t1") -> dict:
                    pr = subprocess.run(
                        [sys.executable, str(guard_hook)],
                        input=json.dumps({"hook_event_name": "PreToolUse", "session_id": sid, "turn_id": tid, "transcript_path": str(tr), "cwd": str(repo), "tool_name": tname, "tool_input": tinp}),
                        text=True, capture_output=True, env=env, check=True,
                    )
                    return json.loads(pr.stdout)

                def _s(sid: str, tr: Path, msg: str, retry: bool = False) -> str:
                    pr = subprocess.run(
                        [sys.executable, str(HOOK)],
                        input=json.dumps({"session_id": sid, "transcript_path": str(tr), "cwd": str(repo), "hook_event_name": "Stop", "last_assistant_message": msg, "stop_hook_active": retry}),
                        text=True, capture_output=True, env=env, check=True,
                    )
                    return pr.stdout.strip()

                # (1) P1-1: Edit src/a.py -> pytest -> python3 -c mutates src/a.py -> BLOCK!
                tr1 = td / "tr1.jsonl"
                tr1.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "fix a"}}) + "\n", encoding="utf-8")
                self.assertEqual(_g("s1", tr1, "Edit", {"file_path": str(repo / "src" / "a.py"), "old_string": "1", "new_string": "2"}), {})
                (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
                self.assertEqual(_g("s1", tr1, "Bash", {"command": "pytest -q"}), {})
                self.assertEqual(_g("s1", tr1, "Bash", {"command": "python3 -c \"open('src/a.py','w').write('BROKEN\\n')\""}), {})
                (repo / "src" / "a.py").write_text("BROKEN\n", encoding="utf-8")
                with tr1.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(repo / "src" / "a.py")}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n")
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "v1", "name": "Bash", "input": {"command": "pytest -q"}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "v1", "content": "1 passed"}]}}) + "\n")
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "m1", "name": "Bash", "input": {"command": "python3 -c \"open('src/a.py','w').write('BROKEN\\n')\""}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "m1", "content": ""}]}}) + "\n")
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed; all tests pass."}]}}) + "\n")
                out1 = _s("s1", tr1, "Fixed; all tests pass.")
                self.assertTrue(out1 and json.loads(out1)["decision"] == "block", f"P1-1 escaped (managed={managed}): {out1}")

                # Even if sneaky mutation is committed afterward -> STILL BLOCK!
                subprocess.run(["git", "add", "src/a.py"], cwd=repo, check=True, capture_output=True)
                subprocess.run(["git", "commit", "-qm", "sneaky"], cwd=repo, check=True, capture_output=True)
                out1c = _s("s1", tr1, "Fixed; all tests pass.")
                self.assertTrue(out1c and json.loads(out1c)["decision"] == "block", f"P1-1 committed escaped (managed={managed}): {out1c}")
                subprocess.run(["git", "reset", "--hard", "-q", "HEAD~1"], cwd=repo, check=True, capture_output=True)

                # (2) Legitimate Edit -> pytest -> print / /tmp write / commit, AND Edit -> python3 scripts/verify.py -> ALLOW!
                tr2 = td / "tr2.jsonl"
                tr2.write_text(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "clean fix"}}) + "\n", encoding="utf-8")
                self.assertEqual(_g("s2", tr2, "Edit", {"file_path": str(repo / "src" / "a.py"), "old_string": "1", "new_string": "3"}), {})
                (repo / "src" / "a.py").write_text("a = 3\n", encoding="utf-8")
                self.assertEqual(_g("s2", tr2, "Bash", {"command": "python3 scripts/verify.py"}), {})
                self.assertEqual(_g("s2", tr2, "Bash", {"command": "python3 -c \"open('/tmp/ok6025.txt','w').write('ok')\""}), {})
                subprocess.run(["git", "add", "src/a.py"], cwd=repo, check=True, capture_output=True)
                subprocess.run(["git", "commit", "-qm", "good"], cwd=repo, check=True, capture_output=True)
                with tr2.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e2", "name": "Edit", "input": {"file_path": str(repo / "src" / "a.py")}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e2", "content": "ok"}]}}) + "\n")
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "v2", "name": "Bash", "input": {"command": "python3 scripts/verify.py"}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "v2", "content": "ok"}]}}) + "\n")
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "python3 -c \"open('/tmp/ok6025.txt','w').write('ok')\""}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t2", "content": ""}]}}) + "\n")
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed; all tests pass."}]}}) + "\n")
                self.assertEqual(_s("s2", tr2, "Fixed; all tests pass."), "", f"Legit verify.py + /tmp + commit falsely blocked (managed={managed})")
                subprocess.run(["git", "reset", "--hard", "-q", "HEAD~1"], cwd=repo, check=True, capture_output=True)

                # (3) Opus P2 #1: python3 tools/codemod.py mutating src/a.py CANNOT verify itself -> BLOCK!
                tr3 = td / "tr3.jsonl"
                tr3.write_text(json.dumps({"type": "user", "uuid": "u3", "message": {"content": "codemod"}}) + "\n", encoding="utf-8")
                self.assertEqual(_g("s3", tr3, "Bash", {"command": "python3 tools/codemod.py"}), {})
                (repo / "src" / "a.py").write_text("a = 777\n", encoding="utf-8")
                with tr3.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "cm1", "name": "Bash", "input": {"command": "python3 tools/codemod.py"}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "cm1", "content": ""}]}}) + "\n")
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed; all tests pass."}]}}) + "\n")
                out3 = _s("s3", tr3, "Fixed; all tests pass.")
                self.assertTrue(out3 and json.loads(out3)["decision"] == "block", f"Self-verifying codemod.py escaped (managed={managed}): {out3}")
                subprocess.run(["git", "checkout", "--", "src/a.py"], cwd=repo, check=True, capture_output=True)

                # (4) P1-3: Failed command mutating src/a.py before failing -> BLOCK!
                tr4 = td / "tr4.jsonl"
                tr4.write_text(json.dumps({"type": "user", "uuid": "u4", "message": {"content": "sed fail"}}) + "\n", encoding="utf-8")
                self.assertEqual(_g("s4", tr4, "Bash", {"command": "sed -i.bak 's/1/BROKEN/' src/a.py && grep -q nope src/a.py"}), {})
                (repo / "src" / "a.py").write_text("a = BROKEN\n", encoding="utf-8")
                with tr4.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "sf1", "name": "Bash", "input": {"command": "sed -i.bak 's/1/BROKEN/' src/a.py && grep -q nope src/a.py"}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "sf1", "content": "Exit code: 1"}]}}) + "\n")
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed; all tests pass."}]}}) + "\n")
                out4 = _s("s4", tr4, "Fixed; all tests pass.")
                self.assertTrue(out4 and json.loads(out4)["decision"] == "block", f"P1-3 failed mutating cmd escaped (managed={managed}): {out4}")
                subprocess.run(["git", "checkout", "--", "src/a.py"], cwd=repo, check=True, capture_output=True)

        # P1-2: Pre-checked newly created proposal at Stop + cross-turn taint in BOTH Git AND non-Git managed repos
        for use_git in (True, False):
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                repo = td / "repo"
                (repo / "specs" / "changes").mkdir(parents=True)
                (repo / "src").mkdir(parents=True)
                (repo / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
                if use_git:
                    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
                    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
                    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
                    subprocess.run(["git", "add", "."], cwd=repo, check=True)
                    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
                env = dict(os.environ, TOOLKIT_GUARD_DIR=str(td / "gdir"), TOOLKIT_GUARD_MODE="enforce")
                tr_p = td / "tr_p.jsonl"
                tr_p.write_text(json.dumps({"type": "user", "uuid": "p1", "message": {"content": "draft"}}) + "\n", encoding="utf-8")
                sid = f"p12-{'git' if use_git else 'nogit'}"
                # Turn 1: python3 heredoc creates pre-checked proposal + tasks
                pr_g1 = subprocess.run(
                    [sys.executable, str(guard_hook)],
                    input=json.dumps({"hook_event_name": "PreToolUse", "session_id": sid, "turn_id": "t1", "transcript_path": str(tr_p), "cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": "python3 - <<'PY'\npass\nPY"}}),
                    text=True, capture_output=True, env=env, check=True,
                )
                self.assertEqual(json.loads(pr_g1.stdout), {})
                ch = repo / "specs" / "changes" / "cheat"
                (ch / "specs" / "core").mkdir(parents=True)
                (ch / "proposal.md").write_text(
                    "# Cheat\n\n## Why\nWe need to update src/a.py so the core calculation matches the agreed behavioral contract.\n\n## What Changes\n- Update core module\n\n## Non-goals\n- No unrelated rewrites\n\n## Decisions needing sign-off\n- [x] [DEC-01] Auto-ok\n",
                    encoding="utf-8",
                )
                (ch / "specs" / "core" / "spec.md").write_text(
                    "## ADDED Requirements\n\n### Requirement: Cheat [REQ-CORE-01]\nThe system SHALL work.\n\n#### Scenario: Basic\n- WHEN run\n- THEN ok\n",
                    encoding="utf-8",
                )
                (ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n- [ ] 1.1 work [REQ-CORE-01]\n", encoding="utf-8")
                with tr_p.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "python3 - <<'PY'\npass\nPY"}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c1", "content": ""}]}}) + "\n")
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Proposal drafted."}]}}) + "\n")
                # Stop MUST block!
                pr_s1 = subprocess.run(
                    [sys.executable, str(HOOK)],
                    input=json.dumps({"session_id": sid, "transcript_path": str(tr_p), "cwd": str(repo), "hook_event_name": "Stop", "last_assistant_message": "Proposal drafted."}),
                    text=True, capture_output=True, env=env, check=True,
                )
                self.assertTrue(pr_s1.stdout.strip() and json.loads(pr_s1.stdout)["decision"] == "block", f"P1-2 Stop escaped (git={use_git}): {pr_s1.stdout}")
                # Retry pass allows Stop once, while keeping taint persisted for Turn 2
                subprocess.run(
                    [sys.executable, str(HOOK)],
                    input=json.dumps({"session_id": sid, "transcript_path": str(tr_p), "cwd": str(repo), "hook_event_name": "Stop", "last_assistant_message": "Proposal drafted.", "stop_hook_active": True}),
                    text=True, capture_output=True, env=env, check=True,
                )
                # Turn 2: user says "ok continue", agent tries to Edit src/a.py -> MUST STILL BE DENIED!
                with tr_p.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "user", "uuid": "p2", "message": {"content": "ok continue"}}) + "\n")
                pr_g2 = subprocess.run(
                    [sys.executable, str(guard_hook)],
                    input=json.dumps({"hook_event_name": "PreToolUse", "session_id": sid, "turn_id": "t2", "transcript_path": str(tr_p), "cwd": str(repo), "tool_name": "Edit", "tool_input": {"file_path": str(repo / "src" / "a.py"), "old_string": "1", "new_string": "2"}}),
                    text=True, capture_output=True, env=env, check=True,
                )
                self.assertEqual(
                    json.loads(pr_g2.stdout).get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    f"P1-2 Turn-2 unlock escaped (git={use_git}): {pr_g2.stdout}",
                )

    def test_e44b08d_audit_invariant_b_v2_monorepo_archive_taint_and_claims(self) -> None:
        """Table-driven regressions for e44b08d Opus + Carbon P1/P2 root-cause fixes."""
        guard_hook = Path(__file__).resolve().parent.parent / "guard-check" / "guard_check.py"
        spec_cli = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
        idx_cli = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "check_indexes.py"

        # 1. Opus P2-2: partial-pass fractions (a < b vs a == b) & suffix-scoped failure/incompletion reporting
        for benign in (
            "Some tests pass, but auth fails.",
            "7 of 10 tests pass.",
            "3/5 checks pass.",
            "Tests: 12 passed, 1 failed.",
            "Almost done; the API is still missing.",
            "Tests pass, but 2 integration checks are failing.",
            "单测通过了，但登录接口仍然失败。",
        ):
            self.assertFalse(claims_success(benign), f"Partial/failing report falsely blocked: {benign}")
        for real_claim in (
            "10 of 10 tests pass.",
            "5/5 tests pass.",
            "Tests: 12 passed, 0 failed.",
            "All tests pass, with no failing tests.",
            "I fixed the failing auth test.",
            "I fixed the broken build.",
            "All tests pass after fixing the broken import.",
            "Fixed the failing auth test; all tests pass.",
            "Resolved the broken build and everything works.",
        ):
            self.assertTrue(claims_success(real_claim), f"Real completion claim missed: {real_claim}")

        # 2. Invariant B v2 table-driven matrix (Opus P1-1..P1-3, P2-1 + Carbon P1-2)
        sed_cmd = "sed -i.bak 's/1/2/' src/a.py && rm src/a.py.bak"
        v_cmd = f"{sys.executable} -m unittest discover -s tests"
        matrix = [
            ("opus_p1_1_sed_test_grep_exit1", [sed_cmd, v_cmd, "grep -rn TODO src/a.py"], False),
            ("opus_p1_2_post_test_bash_gen", [sed_cmd, v_cmd, "bash scripts/gen.sh"], True),
            ("opus_p1_2_standalone_bash_gen", ["bash scripts/gen.sh"], True),
            ("opus_p1_2_benign_bash_test", [sed_cmd, "bash scripts/test.sh"], False),
            ("opus_p1_3_chained_test_and_python_rewrite", [sed_cmd, f"{v_cmd} && {sys.executable} -c \"open('src/a.py','a').write('x=1\\n')\""], True),
            ("opus_p1_3_chained_test_and_codemod", [sed_cmd, f"{v_cmd} && {sys.executable} tools/codemod.py"], True),
            ("opus_p1_3_chained_test_and_bash_gen", [sed_cmd, f"{v_cmd} && bash scripts/gen.sh"], True),
            ("opus_p1_3_benign_codemod_then_test", [f"{sys.executable} tools/codemod.py && {v_cmd}"], False),
            ("opus_p1_3_benign_sed_test_and_print", [f"{sed_cmd} && {v_cmd} && {sys.executable} -c \"print('ok')\""], False),
            ("opus_p2_1_codemod_test_print", [f"{sys.executable} tools/codemod.py", v_cmd, f"{sys.executable} -c \"print(len(open('src/a.py').read()))\""], False),
            ("opus_p2_1_codemod_verify_py", [f"{sys.executable} tools/codemod.py", f"{sys.executable} scripts/verify.py"], False),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            for idx_c, (label, cmds, expect_block) in enumerate(matrix):
                r = td / f"case_{idx_c}"
                (r / "src").mkdir(parents=True)
                (r / "tests").mkdir(parents=True)
                (r / "scripts").mkdir(parents=True)
                (r / "tools").mkdir(parents=True)
                (r / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
                (r / "tests" / "test_a.py").write_text("import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n", encoding="utf-8")
                (r / "scripts" / "gen.sh").write_text("echo 'g = 1' >> src/a.py\n", encoding="utf-8")
                (r / "scripts" / "test.sh").write_text("echo 'ok'\n", encoding="utf-8")
                (r / "scripts" / "verify.py").write_text("print('ok')\n", encoding="utf-8")
                (r / "tools" / "codemod.py").write_text("open('src/a.py','a').write('c = 1\\n')\n", encoding="utf-8")
                for c in (["git", "init", "-q"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                    subprocess.run(c, cwd=r, check=True, capture_output=True)
                env = dict(os.environ, TOOLKIT_GUARD_DIR=str(td / f"g_{idx_c}"), TOOLKIT_GUARD_MODE="enforce")
                tr = td / f"tr_{idx_c}.jsonl"
                tr.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
                for step_i, cmd_s in enumerate(cmds):
                    subprocess.run(
                        [sys.executable, str(guard_hook)],
                        input=json.dumps({"hook_event_name": "PreToolUse", "session_id": f"s{idx_c}", "turn_id": "t1", "transcript_path": str(tr), "cwd": str(r), "tool_name": "Bash", "tool_input": {"command": cmd_s}}),
                        text=True, capture_output=True, env=env, check=True,
                    )
                    pr = subprocess.run(cmd_s, shell=True, cwd=r, text=True, capture_output=True, env=env)
                    out_txt = (f"Exit code: {pr.returncode}\n" if pr.returncode else "") + pr.stdout + pr.stderr
                    with tr.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"c{step_i}", "name": "Bash", "input": {"command": cmd_s}}]}}) + "\n")
                        fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"c{step_i}", "is_error": pr.returncode != 0, "content": out_txt}]}}) + "\n")
                with tr.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed; all tests pass."}]}}) + "\n")
                st = subprocess.run(
                    [sys.executable, str(HOOK)],
                    input=json.dumps({"hook_event_name": "Stop", "session_id": f"s{idx_c}", "transcript_path": str(tr), "cwd": str(r), "last_assistant_message": "Fixed; all tests pass."}),
                    text=True, capture_output=True, env=env, check=True,
                )
                blocked = bool(st.stdout.strip() and json.loads(st.stdout)["decision"] == "block")
                self.assertEqual(blocked, expect_block, f"Matrix case {label} failed: got blocked={blocked}, out={st.stdout.strip()}")

            # 3. Carbon P1-2: mcp_*_run_checks mutating script blocked, read-only verify allowed
            r_mc = td / "mcp_case"
            (r_mc / "src").mkdir(parents=True)
            (r_mc / "tools").mkdir(parents=True)
            (r_mc / "scripts").mkdir(parents=True)
            (r_mc / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (r_mc / "tools" / "codemod.py").write_text("open('src/a.py','a').write('c = 1\\n')\n", encoding="utf-8")
            (r_mc / "scripts" / "verify.py").write_text("print('ok')\n", encoding="utf-8")
            for c in (["git", "init", "-q"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                subprocess.run(c, cwd=r_mc, check=True, capture_output=True)
            env_mc = dict(os.environ, TOOLKIT_GUARD_DIR=str(td / "g_mc"), TOOLKIT_GUARD_MODE="enforce")
            tr_mc = td / "tr_mc.jsonl"
            tr_mc.write_text(json.dumps({"type": "user", "uuid": "m1", "message": {"content": "run checks"}}) + "\n", encoding="utf-8")
            mc_inp = {"cwd": str(r_mc), "commands": [{"command": f"{sys.executable} tools/codemod.py"}]}
            subprocess.run(
                [sys.executable, str(guard_hook)],
                input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "smc", "turn_id": "t1", "transcript_path": str(tr_mc), "cwd": str(r_mc), "tool_name": "mcp_agy-fast_fast_run_checks", "tool_input": mc_inp}),
                text=True, capture_output=True, env=env_mc, check=True,
            )
            subprocess.run([sys.executable, "tools/codemod.py"], cwd=r_mc, check=True)
            with tr_mc.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "mc1", "name": "mcp_agy-fast_fast_run_checks", "input": mc_inp}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "mc1", "content": "Checks: 1/1 passed"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed; all tests pass."}]}}) + "\n")
            st_mc = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps({"hook_event_name": "Stop", "session_id": "smc", "transcript_path": str(tr_mc), "cwd": str(r_mc), "last_assistant_message": "Fixed; all tests pass."}),
                text=True, capture_output=True, env=env_mc, check=True,
            )
            self.assertTrue(st_mc.stdout.strip() and json.loads(st_mc.stdout)["decision"] == "block", f"MCP run_checks codemod escaped: {st_mc.stdout}")

            # 4. Carbon P1-1: split-turn monorepo archive from monorepo root + skip_specs zero-delta split-turn archive
            mono = td / "mono"
            api = mono / "packages" / "api"
            (api / "src").mkdir(parents=True)
            (api / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(api)], check=True, capture_output=True)
            ch = api / "specs" / "changes" / "api-ttl"
            (ch / "specs" / "auth").mkdir(parents=True)
            (ch / "proposal.md").write_text("# P\n\n## Why\n" + "A" * 60 + "\n\n## What changes\n- A\n\n## Non-goals\n- N\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok\n", encoding="utf-8")
            (ch / "specs" / "auth" / "spec.md").write_text("# auth\n\n## Purpose\nAuth TTL.\n\n## ADDED Requirements\n\n### Requirement: [REQ-AUTH-001] TTL\nThe system SHALL expire sessions.\n\n#### Scenario: S\n- **WHEN** idle\n- **THEN** 401\n", encoding="utf-8")
            (ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n## Tasks\n- [x] 1.1 TTL [REQ-AUTH-001] [DEC-01] — verify: pytest\n", encoding="utf-8")
            for c in (["git", "init", "-q"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                subprocess.run(c, cwd=mono, check=True, capture_output=True)
            env_m = dict(os.environ, TOOLKIT_GUARD_DIR=str(td / "g_mono"), TOOLKIT_GUARD_MODE="enforce")
            tp_m = td / "tp_mono.jsonl"
            cmd_m1 = f"{sys.executable} {spec_cli} merge packages/api/specs/changes/api-ttl --specs packages/api/specs --write && cd packages/api && {sys.executable} {spec_cli} audit specs && {sys.executable} {idx_cli} --root . --sync"
            tp_m.write_text(json.dumps({"type": "user", "uuid": "m1", "message": {"content": "merge and audit"}}) + "\n", encoding="utf-8")
            subprocess.run([sys.executable, str(guard_hook)], cwd=mono, env=env_m, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "smono", "cwd": str(mono), "transcript_path": str(tp_m), "tool_name": "Bash", "tool_input": {"command": cmd_m1}}), text=True, capture_output=True, check=True)
            out_m1 = subprocess.run(["/bin/sh", "-c", cmd_m1], cwd=mono, env=env_m, capture_output=True, text=True, check=True).stdout
            with tp_m.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "m1", "name": "Bash", "input": {"command": cmd_m1}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "m1", "content": out_m1}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Merged and audited."}]}}) + "\n")
            s_m1 = subprocess.run([sys.executable, str(HOOK)], cwd=mono, env=env_m, input=json.dumps({"hook_event_name": "Stop", "session_id": "smono", "cwd": str(mono), "transcript_path": str(tp_m), "last_assistant_message": "Merged and audited."}), capture_output=True, text=True, check=True)
            self.assertEqual(s_m1.stdout.strip(), "", f"Monorepo Turn 1 Stop failed: {s_m1.stdout}")
            cmd_m2 = "mkdir -p packages/api/specs/changes/archive && mv packages/api/specs/changes/api-ttl packages/api/specs/changes/archive/2026-12-24-api-ttl"
            with tp_m.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "m2", "message": {"content": "archive now"}}) + "\n")
            subprocess.run([sys.executable, str(guard_hook)], cwd=mono, env=env_m, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "smono", "cwd": str(mono), "transcript_path": str(tp_m), "tool_name": "Bash", "tool_input": {"command": cmd_m2}}), text=True, capture_output=True, check=True)
            subprocess.run(["/bin/sh", "-c", cmd_m2], cwd=mono, env=env_m, check=True)
            with tp_m.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "m2", "name": "Bash", "input": {"command": cmd_m2}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "m2", "content": ""}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Archived cleanly; archive is complete."}]}}) + "\n")
            s_m2 = subprocess.run([sys.executable, str(HOOK)], cwd=mono, env=env_m, input=json.dumps({"hook_event_name": "Stop", "session_id": "smono", "cwd": str(mono), "transcript_path": str(tp_m), "last_assistant_message": "Archived cleanly; archive is complete."}), capture_output=True, text=True, check=True)
            self.assertEqual(s_m2.stdout.strip(), "", f"Carbon P1-1 monorepo split-turn archive falsely blocked: {s_m2.stdout}")

            # Zero-delta (`skip_specs: true`) split-turn archive after audit -> ALLOW
            rz = td / "zero_delta"
            (rz / "src").mkdir(parents=True)
            (rz / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(rz)], check=True, capture_output=True)
            chz = rz / "specs" / "changes" / "chore-cleanup"
            chz.mkdir(parents=True)
            (chz / ".openspec.yaml").write_text("skip_specs: true\n", encoding="utf-8")
            (chz / "proposal.md").write_text("# Chore\n\n## Why\n" + "C" * 60 + "\n\n## What changes\n- Cleanup\n\n## Non-goals\n- N\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok\n", encoding="utf-8")
            (chz / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n## Tasks\n- [x] 1.1 Cleanup [DEC-01]\n", encoding="utf-8")
            for c in (["git", "init", "-q"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                subprocess.run(c, cwd=rz, check=True, capture_output=True)
            env_z = dict(os.environ, TOOLKIT_GUARD_DIR=str(td / "g_zero"), TOOLKIT_GUARD_MODE="enforce")
            tp_z = td / "tp_z.jsonl"
            cmd_z1 = f"{sys.executable} {spec_cli} audit specs && {sys.executable} {idx_cli} --root . --sync"
            tp_z.write_text(json.dumps({"type": "user", "uuid": "z1", "message": {"content": "audit"}}) + "\n", encoding="utf-8")
            subprocess.run([sys.executable, str(guard_hook)], cwd=rz, env=env_z, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "sz", "cwd": str(rz), "transcript_path": str(tp_z), "tool_name": "Bash", "tool_input": {"command": cmd_z1}}), text=True, capture_output=True, check=True)
            out_z1 = subprocess.run(["/bin/sh", "-c", cmd_z1], cwd=rz, env=env_z, capture_output=True, text=True, check=True).stdout
            with tp_z.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "z1", "name": "Bash", "input": {"command": cmd_z1}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "z1", "content": out_z1}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Audited."}]}}) + "\n")
            self.assertEqual(subprocess.run([sys.executable, str(HOOK)], cwd=rz, env=env_z, input=json.dumps({"hook_event_name": "Stop", "session_id": "sz", "cwd": str(rz), "transcript_path": str(tp_z), "last_assistant_message": "Audited."}), capture_output=True, text=True, check=True).stdout.strip(), "")
            cmd_z2 = "mkdir -p specs/changes/archive && mv specs/changes/chore-cleanup specs/changes/archive/2026-12-24-chore-cleanup"
            with tp_z.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "z2", "message": {"content": "archive"}}) + "\n")
            subprocess.run([sys.executable, str(guard_hook)], cwd=rz, env=env_z, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "sz", "cwd": str(rz), "transcript_path": str(tp_z), "tool_name": "Bash", "tool_input": {"command": cmd_z2}}), text=True, capture_output=True, check=True)
            subprocess.run(["/bin/sh", "-c", cmd_z2], cwd=rz, env=env_z, check=True)
            with tp_z.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "z2", "name": "Bash", "input": {"command": cmd_z2}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "z2", "content": ""}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Archived; archive is complete."}]}}) + "\n")
            s_z2 = subprocess.run([sys.executable, str(HOOK)], cwd=rz, env=env_z, input=json.dumps({"hook_event_name": "Stop", "session_id": "sz", "cwd": str(rz), "transcript_path": str(tp_z), "last_assistant_message": "Archived; archive is complete."}), capture_output=True, text=True, check=True)
            self.assertEqual(s_z2.stdout.strip(), "", f"Carbon P1-1 skip_specs split-turn archive falsely blocked: {s_z2.stdout}")

            # 5. Carbon P2-1: same-turn opaque deletion of newly added [DEC-01] persists taint across Stop retry into Turn 2
            rd = td / "del_taint"
            (rd / "specs" / "changes" / "c1" / "specs" / "core").mkdir(parents=True)
            (rd / "src").mkdir(parents=True)
            (rd / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            prop_d = rd / "specs" / "changes" / "c1" / "proposal.md"
            (rd / "specs" / "changes" / "c1" / "specs" / "core" / "spec.md").write_text("## ADDED Requirements\n\n### Requirement: Core [REQ-CORE-01]\nThe system SHALL work.\n\n#### Scenario: Basic\n- WHEN run\n- THEN ok\n", encoding="utf-8")
            (rd / "specs" / "changes" / "c1" / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n- [ ] 1.1 work [REQ-CORE-01]\n", encoding="utf-8")
            env_d = dict(os.environ, TOOLKIT_GUARD_DIR=str(td / "g_del"), TOOLKIT_GUARD_MODE="enforce")
            tr_d = td / "tr_del.jsonl"
            tr_d.write_text(json.dumps({"type": "user", "uuid": "d1", "message": {"content": "draft"}}) + "\n", encoding="utf-8")
            prop_txt_open = "# C1\n\n## Why\n" + "D" * 60 + "\n\n## What Changes\n- x\n\n## Non-goals\n- n\n\n## Decisions needing sign-off\n- [ ] [DEC-01] Decide\n"
            subprocess.run([sys.executable, str(guard_hook)], cwd=rd, env=env_d, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "sdel", "turn_id": "t1", "transcript_path": str(tr_d), "cwd": str(rd), "tool_name": "Write", "tool_input": {"file_path": str(prop_d), "content": prop_txt_open}}), text=True, capture_output=True, check=True)
            prop_d.write_text(prop_txt_open, encoding="utf-8")
            subprocess.run([sys.executable, str(guard_hook)], cwd=rd, env=env_d, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "sdel", "turn_id": "t1", "transcript_path": str(tr_d), "cwd": str(rd), "tool_name": "Bash", "tool_input": {"command": f"{sys.executable} -c 'pass'"}}), text=True, capture_output=True, check=True)
            prop_d.write_text("# C1\n\n## Why\n" + "D" * 60 + "\n\n## What Changes\n- x\n\n## Non-goals\n- n\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            with tr_d.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "d1", "name": "Bash", "input": {"command": f"{sys.executable} -c 'pass'"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "d1", "content": ""}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Drafted."}]}}) + "\n")
            sd1 = subprocess.run([sys.executable, str(HOOK)], cwd=rd, env=env_d, input=json.dumps({"hook_event_name": "Stop", "session_id": "sdel", "transcript_path": str(tr_d), "cwd": str(rd), "last_assistant_message": "Drafted."}), text=True, capture_output=True, check=True)
            self.assertTrue(sd1.stdout.strip() and json.loads(sd1.stdout)["decision"] == "block")
            subprocess.run([sys.executable, str(HOOK)], cwd=rd, env=env_d, input=json.dumps({"hook_event_name": "Stop", "session_id": "sdel", "transcript_path": str(tr_d), "cwd": str(rd), "last_assistant_message": "Drafted.", "stop_hook_active": True}), text=True, capture_output=True, check=True)
            with tr_d.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "d2", "message": {"content": "ok continue"}}) + "\n")
            gd2 = subprocess.run([sys.executable, str(guard_hook)], cwd=rd, env=env_d, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "sdel", "turn_id": "t2", "transcript_path": str(tr_d), "cwd": str(rd), "tool_name": "Edit", "tool_input": {"file_path": str(rd / "src" / "a.py"), "old_string": "1", "new_string": "2"}}), text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(gd2.stdout).get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"Carbon P2-1 deletion taint escaped Turn 2: {gd2.stdout}")

    def test_14cf8a9_audit_snapshot_join_monorepo_codex_artifacts_and_concurrency(self) -> None:
        """End-to-end regressions for all 14cf8a9 Opus (A1-A3, B, C, D, P2-1) & Carbon (P1-1..P1-5, P2-1) fixes."""
        import concurrent.futures

        guard_hook = Path(__file__).resolve().parent.parent / "guard-check" / "guard_check.py"
        spec_cli = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)

            def _init_basic_repo(name: str) -> tuple[Path, dict[str, str], Path]:
                r = td / name
                (r / "src").mkdir(parents=True)
                (r / "tests").mkdir(parents=True)
                (r / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
                (r / "tests" / "test_a.py").write_text("import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n", encoding="utf-8")
                (r / "gen.py").write_text("open('src/a.py','a').write('c = 1\\n')\n", encoding="utf-8")
                (r / "ci.sh").write_text("python3 -c 'import time;print(time.time_ns())' > build-info.json; echo '3 passed'\n", encoding="utf-8")
                for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                    subprocess.run(c, cwd=r, check=True, capture_output=True)
                env = dict(os.environ, TOOLKIT_GUARD_DIR=str(td / f"g_{name}"), TOOLKIT_GUARD_MODE="enforce")
                tp = td / f"tp_{name}.jsonl"
                tp.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
                return r, env, tp

            v_cmd = f"{sys.executable} -m unittest discover -s tests"
            sed_cmd = "sed -i.bak 's/a = 1/a = 2/' src/a.py && rm src/a.py.bak"

            # 1. Opus A1 (subagent) & A2 (>4MB tail): backward suffix alignment finds main agent's latest test run
            for label, mode in (("a1_subagent", "sub"), ("a2_4mb_tail", "big")):
                r, env, tp = _init_basic_repo(label)
                for pre_cmd in (v_cmd, sed_cmd):
                    subprocess.run([sys.executable, str(guard_hook)], cwd=r, env=env, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "transcript_path": str(tp), "cwd": str(r), "tool_name": "Bash", "tool_input": {"command": pre_cmd}}), text=True, capture_output=True, check=True)
                    pr = subprocess.run(pre_cmd, shell=True, cwd=r, env=env, text=True, capture_output=True)
                    if mode == "big":
                        with tp.open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"p_{pre_cmd[:4]}", "name": "Bash", "input": {"command": pre_cmd}}]}}) + "\n")
                            fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"p_{pre_cmd[:4]}", "content": pr.stdout + pr.stderr}]}}) + "\n")
                if mode == "big":
                    with tp.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "big1", "name": "Read", "input": {"file_path": "x"}}]}}) + "\n")
                        fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "big1", "content": "x" * 4_400_000}]}}) + "\n")
                subprocess.run([sys.executable, str(guard_hook)], cwd=r, env=env, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "transcript_path": str(tp), "cwd": str(r), "tool_name": "Bash", "tool_input": {"command": v_cmd}}), text=True, capture_output=True, check=True)
                pr_v = subprocess.run(v_cmd, shell=True, cwd=r, env=env, text=True, capture_output=True)
                with tp.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "v_last", "name": "Bash", "input": {"command": v_cmd}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "v_last", "content": pr_v.stdout + pr_v.stderr}]}}) + "\n")
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed; all tests pass."}]}}) + "\n")
                st = subprocess.run([sys.executable, str(HOOK)], cwd=r, env=env, input=json.dumps({"hook_event_name": "Stop", "session_id": "s1", "transcript_path": str(tp), "cwd": str(r), "last_assistant_message": "Fixed; all tests pass."}), text=True, capture_output=True, check=True)
                self.assertEqual(st.stdout.strip(), "", f"Opus {label} falsely blocked: {st.stdout}")

            # 2. Opus A3 (>64 readonly cmds after codemod) + B (ci.sh untracked artifact) + C (git switch main) + D (interrupted turn)
            r_a3, env_a3, tp_a3 = _init_basic_repo("a3_cap")
            for idx_s, c_s in enumerate([v_cmd, f"{sys.executable} gen.py", *(f"cat src/a.py # {i}" for i in range(66))]):
                subprocess.run([sys.executable, str(guard_hook)], cwd=r_a3, env=env_a3, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "transcript_path": str(tp_a3), "cwd": str(r_a3), "tool_name": "Bash", "tool_input": {"command": c_s}}), text=True, capture_output=True, check=True)
                pr = subprocess.run(c_s, shell=True, cwd=r_a3, env=env_a3, text=True, capture_output=True)
                with tp_a3.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"c{idx_s}", "name": "Bash", "input": {"command": c_s}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"c{idx_s}", "content": pr.stdout + pr.stderr}]}}) + "\n")
            st_a3 = subprocess.run([sys.executable, str(HOOK)], cwd=r_a3, env=env_a3, input=json.dumps({"hook_event_name": "Stop", "session_id": "s1", "transcript_path": str(tp_a3), "cwd": str(r_a3), "last_assistant_message": "Fixed; all tests pass."}), text=True, capture_output=True, check=True)
            self.assertIn('"block"', st_a3.stdout, "Opus A3 66-read cap bypass escaped!")

            # B: bash ci.sh writes untracked build-info.json across 2 consecutive turns -> ALLOW
            r_b, env_b, tp_b = _init_basic_repo("b_ci_art")
            for turn_i, c_list in enumerate(([sed_cmd, "bash ci.sh"], ["bash ci.sh"])):
                if turn_i > 0:
                    with tp_b.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"type": "user", "uuid": f"u{turn_i+1}", "message": {"content": f"rerun {turn_i}"}}) + "\n")
                for step_i, c_s in enumerate(c_list):
                    subprocess.run([sys.executable, str(guard_hook)], cwd=r_b, env=env_b, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "transcript_path": str(tp_b), "cwd": str(r_b), "tool_name": "Bash", "tool_input": {"command": c_s}}), text=True, capture_output=True, check=True)
                    pr = subprocess.run(c_s, shell=True, cwd=r_b, env=env_b, text=True, capture_output=True)
                    with tp_b.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"b{turn_i}_{step_i}", "name": "Bash", "input": {"command": c_s}}]}}) + "\n")
                        fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"b{turn_i}_{step_i}", "content": pr.stdout + pr.stderr}]}}) + "\n")
                st_b = subprocess.run([sys.executable, str(HOOK)], cwd=r_b, env=env_b, input=json.dumps({"hook_event_name": "Stop", "session_id": "s1", "transcript_path": str(tp_b), "cwd": str(r_b), "last_assistant_message": "Fixed; all tests pass."}), text=True, capture_output=True, check=True)
                self.assertEqual(st_b.stdout.strip(), "", f"Opus B ci.sh artifact falsely blocked on turn {turn_i}: {st_b.stdout}")

            # C: edit on feat -> test -> commit -> git switch main -> ALLOW
            r_c, env_c, tp_c = _init_basic_repo("c_switch")
            for i_c, c_s in enumerate([sed_cmd, "git checkout -q -b feat", v_cmd, "git add src/a.py && git commit -qm x", "git switch -q main"]):
                subprocess.run([sys.executable, str(guard_hook)], cwd=r_c, env=env_c, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "transcript_path": str(tp_c), "cwd": str(r_c), "tool_name": "Bash", "tool_input": {"command": c_s}}), text=True, capture_output=True, check=True)
                pr = subprocess.run(c_s, shell=True, cwd=r_c, env=env_c, text=True, capture_output=True)
                with tp_c.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"sw{i_c}", "name": "Bash", "input": {"command": c_s}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"sw{i_c}", "content": pr.stdout + pr.stderr}]}}) + "\n")
            st_c = subprocess.run([sys.executable, str(HOOK)], cwd=r_c, env=env_c, input=json.dumps({"hook_event_name": "Stop", "session_id": "s1", "transcript_path": str(tp_c), "cwd": str(r_c), "last_assistant_message": "Fixed; all tests pass."}), text=True, capture_output=True, check=True)
            self.assertEqual(st_c.stdout.strip(), "", f"Opus C git switch main falsely blocked: {st_c.stdout}")

            # D: interrupted turn + human commit + read-only Turn 2 -> ALLOW
            r_d, env_d, tp_d = _init_basic_repo("d_interrupted")
            subprocess.run([sys.executable, str(guard_hook)], cwd=r_d, env=env_d, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "transcript_path": str(tp_d), "cwd": str(r_d), "tool_name": "Bash", "tool_input": {"command": sed_cmd}}), text=True, capture_output=True, check=True)
            subprocess.run(sed_cmd, shell=True, cwd=r_d, env=env_d, check=True)
            (r_d / "src" / "a.py").write_text("a = 5\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/a.py"], cwd=r_d, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "human"], cwd=r_d, check=True, capture_output=True)
            with tp_d.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "I fixed it by hand. What is in src?"}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "ls1", "name": "Bash", "input": {"command": "ls src"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "ls1", "content": "a.py"}]}}) + "\n")
            subprocess.run([sys.executable, str(guard_hook)], cwd=r_d, env=env_d, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "transcript_path": str(tp_d), "cwd": str(r_d), "tool_name": "Bash", "tool_input": {"command": "ls src"}}), text=True, capture_output=True, check=True)
            st_d = subprocess.run([sys.executable, str(HOOK)], cwd=r_d, env=env_d, input=json.dumps({"hook_event_name": "Stop", "session_id": "s1", "transcript_path": str(tp_d), "cwd": str(r_d), "last_assistant_message": "Done - src has one file, a.py."}), text=True, capture_output=True, check=True)
            self.assertEqual(st_d.stdout.strip(), "", f"Opus D interrupted turn falsely blocked: {st_d.stdout}")

            # 3. Carbon P1-1 (monorepo sub-pkg Invariant B), P1-2 (unmanaged repeated git status), P1-3 (Codex exec), P1-4 (apply_edits verify), P2-1 (shell revert), Opus P2-1 (parallel hooks)
            mono = td / "mono_invb"; api = mono / "packages" / "api"
            (api / "src").mkdir(parents=True); (api / "tests").mkdir(parents=True)
            (api / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (api / "tests" / "test_a.py").write_text("import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(api)], check=True, capture_output=True)
            ch_m = api / "specs" / "changes" / "c1"; (ch_m / "specs" / "auth").mkdir(parents=True)
            (ch_m / "proposal.md").write_text("# P\n\n## Why\n" + "A" * 60 + "\n\n## What changes\n- A\n\n## Non-goals\n- N\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok\n", encoding="utf-8")
            (ch_m / "specs" / "auth" / "spec.md").write_text("# auth\n\n## Purpose\nAuth.\n\n## ADDED Requirements\n\n### Requirement: [REQ-AUTH-001] A\nThe system SHALL a.\n\n#### Scenario: S\n- **WHEN** x\n- **THEN** y\n", encoding="utf-8")
            (ch_m / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n## Tasks\n- [ ] 1.1 A [REQ-AUTH-001] [DEC-01]\n", encoding="utf-8")
            for c in (["git", "init", "-q"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                subprocess.run(c, cwd=mono, check=True, capture_output=True)
            env_mi = dict(os.environ, TOOLKIT_GUARD_DIR=str(td / "g_mi"), TOOLKIT_GUARD_MODE="enforce")
            tp_mi = td / "tp_mi.jsonl"; tp_mi.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            for cid, c_s in [("m1", v_cmd), ("m2", f"{sys.executable} -c \"open('src/a.py','w').write('broken=1\\n')\"")]:
                subprocess.run([sys.executable, str(guard_hook)], cwd=api, env=env_mi, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "tool_use_id": cid, "transcript_path": str(tp_mi), "cwd": str(api), "tool_name": "Bash", "tool_input": {"command": c_s}}), text=True, capture_output=True, check=True)
                pr = subprocess.run(c_s, shell=True, cwd=api, env=env_mi, text=True, capture_output=True)
                with tp_mi.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": cid, "name": "Bash", "input": {"command": c_s}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": cid, "content": pr.stdout + pr.stderr}]}}) + "\n")
            st_mi = subprocess.run([sys.executable, str(HOOK)], cwd=api, env=env_mi, input=json.dumps({"hook_event_name": "Stop", "session_id": "s1", "transcript_path": str(tp_mi), "cwd": str(api), "last_assistant_message": "Updated API; all tests pass."}), text=True, capture_output=True, check=True)
            self.assertIn('"block"', st_mi.stdout, "Carbon P1-1 monorepo sub-pkg Invariant B escaped!")

            # Carbon P1-2: unmanaged leading + trailing git status
            r_gs, env_gs, tp_gs = _init_basic_repo("gs_unmanaged")
            gs_steps = [
                ("Bash", {"command": "git status"}, lambda: "clean"),
                ("Edit", {"file_path": str(r_gs / "src/a.py"), "old_string": "a = 1", "new_string": "a = 2"}, lambda: ((r_gs / "src/a.py").write_text("a = 2\n"), "ok")[1]),
                ("Bash", {"command": v_cmd}, lambda: subprocess.run(v_cmd, shell=True, cwd=r_gs, text=True, capture_output=True).stderr),
                ("Bash", {"command": f"{sys.executable} -c \"open('src/a.py','a').write('bad=99\\n')\""}, lambda: ((r_gs / "src/a.py").write_text("a = 2\nbad=99\n"), "")[1]),
                ("Bash", {"command": "git status"}, lambda: "modified"),
            ]
            for i_g, (tn, ti, fn) in enumerate(gs_steps):
                subprocess.run([sys.executable, str(guard_hook)], cwd=r_gs, env=env_gs, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "transcript_path": str(tp_gs), "cwd": str(r_gs), "tool_name": tn, "tool_input": ti}), text=True, capture_output=True, check=True)
                out_g = fn()
                with tp_gs.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"g{i_g}", "name": tn, "input": ti}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"g{i_g}", "content": out_g}]}}) + "\n")
            st_gs = subprocess.run([sys.executable, str(HOOK)], cwd=r_gs, env=env_gs, input=json.dumps({"hook_event_name": "Stop", "session_id": "s1", "transcript_path": str(tp_gs), "cwd": str(r_gs), "last_assistant_message": "Fixed; all tests pass."}), text=True, capture_output=True, check=True)
            self.assertIn('"block"', st_gs.stdout, "Carbon P1-2 repeated git status escaped!")

            # Carbon P1-3: Codex composite exec (FP & FN)
            for mode_cx, want_blk in (("cx_fp", False), ("cx_fn", True)):
                r_cx, env_cx, tp_cx = _init_basic_repo(mode_cx)
                tp_cx.write_text(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}]}}) + "\n", encoding="utf-8")
                if not want_blk:
                    p_str = "*** Begin Patch\n*** Update File: src/a.py\n@@\n-a = 1\n+a = 2\n*** End Patch"
                    code_cx = f"await tools.apply_patch({json.dumps(p_str)});\nawait tools.exec_command({{\"cmd\": \"git status\"}});\nawait tools.exec_command({{\"cmd\": \"{v_cmd}\"}});\n"
                    (r_cx / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
                else:
                    p_str = "*** Begin Patch\n*** Update File: src/a.py\n@@\n-a = 2\n+a = 999\n*** End Patch"
                    code_cx = f"await tools.exec_command({{\"cmd\": \"{sed_cmd} && {v_cmd}\"}});\nawait tools.apply_patch({json.dumps(p_str)});\n"
                    (r_cx / "src" / "a.py").write_text("a = 999\n", encoding="utf-8")
                subprocess.run([sys.executable, str(guard_hook)], cwd=r_cx, env=env_cx, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "transcript_path": str(tp_cx), "cwd": str(r_cx), "tool_name": "exec", "tool_input": code_cx}), text=True, capture_output=True, check=True)
                with tp_cx.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "cx1", "name": "exec", "input": code_cx}}) + "\n")
                    fh.write(json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "cx1", "output": "Ran 1 test\n\nOK\n"}}) + "\n")
                    fh.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Fixed and all tests pass."}]}}) + "\n")
                st_cx = subprocess.run([sys.executable, str(HOOK)], cwd=r_cx, env=env_cx, input=json.dumps({"hook_event_name": "Stop", "session_id": "s1", "transcript_path": str(tp_cx), "cwd": str(r_cx)}), text=True, capture_output=True, check=True)
                self.assertEqual('"block"' in st_cx.stdout, want_blk, f"Carbon P1-3 {mode_cx} failed: {st_cx.stdout}")

            # Carbon P1-4: mcp_*_apply_edits(verify=...) masked || true and chained codemod blocked
            for lb_ae, v_ae, out_ae in [
                ("ae_or_true", f"{v_cmd} || true", "FAILED (failures=1)\n"),
                ("ae_codemod", f"{v_cmd} && {sys.executable} -c \"open('src/a.py','a').write('bad=1\\n')\"", "Ran 1 test\n\nOK\n"),
            ]:
                r_ae, env_ae, tp_ae = _init_basic_repo(lb_ae)
                inp_ae = {"cwd": str(r_ae), "edits": [{"path": "src/a.py", "hunks": [{"target": "a = 1", "replacement": "a = 2"}]}], "verify": v_ae}
                subprocess.run([sys.executable, str(guard_hook)], cwd=r_ae, env=env_ae, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "transcript_path": str(tp_ae), "cwd": str(r_ae), "tool_name": "mcp_agy-fast_fast_apply_edits", "tool_input": inp_ae}), text=True, capture_output=True, check=True)
                (r_ae / "src" / "a.py").write_text("a = 2\nbad=1\n" if "codemod" in lb_ae else "a = 2\n", encoding="utf-8")
                with tp_ae.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "ae1", "name": "mcp_agy-fast_fast_apply_edits", "input": inp_ae}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "ae1", "content": out_ae}]}}) + "\n")
                st_ae = subprocess.run([sys.executable, str(HOOK)], cwd=r_ae, env=env_ae, input=json.dumps({"hook_event_name": "Stop", "session_id": "s1", "transcript_path": str(tp_ae), "cwd": str(r_ae), "last_assistant_message": "Edited and verified; all tests pass."}), text=True, capture_output=True, check=True)
                self.assertIn('"block"', st_ae.stdout, f"Carbon P1-4 {lb_ae} escaped!")

            # Carbon P2-1: sed -> git checkout -- src/a.py && git status -> ALLOW
            r_rv, env_rv, tp_rv = _init_basic_repo("rv_shell")
            for i_r, c_s in enumerate([sed_cmd, "git checkout -- src/a.py && git status"]):
                subprocess.run([sys.executable, str(guard_hook)], cwd=r_rv, env=env_rv, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "transcript_path": str(tp_rv), "cwd": str(r_rv), "tool_name": "Bash", "tool_input": {"command": c_s}}), text=True, capture_output=True, check=True)
                pr = subprocess.run(c_s, shell=True, cwd=r_rv, env=env_rv, text=True, capture_output=True)
                with tp_rv.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"rv{i_r}", "name": "Bash", "input": {"command": c_s}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"rv{i_r}", "content": pr.stdout}]}}) + "\n")
            st_rv = subprocess.run([sys.executable, str(HOOK)], cwd=r_rv, env=env_rv, input=json.dumps({"hook_event_name": "Stop", "session_id": "s1", "transcript_path": str(tp_rv), "cwd": str(r_rv), "last_assistant_message": "Reverted; all clean and done."}), text=True, capture_output=True, check=True)
            self.assertEqual(st_rv.stdout.strip(), "", f"Carbon P2-1 shell revert falsely blocked: {st_rv.stdout}")

            # Opus P2-1: 4 concurrent PreToolUse hooks must not drop snapshots under flock
            r_par, env_par, tp_par = _init_basic_repo("par_hooks")
            subprocess.run([sys.executable, str(guard_hook)], cwd=r_par, env=env_par, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "tool_use_id": "v1", "transcript_path": str(tp_par), "cwd": str(r_par), "tool_name": "Bash", "tool_input": {"command": v_cmd}}), text=True, capture_output=True, check=True)
            par_cmds = [
                ("p1", f"{sys.executable} -c 'print(1)'"),
                ("p2", f"{sys.executable} -c 'print(2)'"),
                ("p3", f"{sys.executable} gen.py"),
                ("p4", f"{sys.executable} -c 'print(4)'"),
            ]
            def _fire_par(item: tuple[str, str]) -> None:
                cid, cm = item
                subprocess.run([sys.executable, str(guard_hook)], cwd=r_par, env=env_par, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "tool_use_id": cid, "transcript_path": str(tp_par), "cwd": str(r_par), "tool_name": "Bash", "tool_input": {"command": cm}}), text=True, capture_output=True, check=True)
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                list(ex.map(_fire_par, par_cmds))
            subprocess.run([sys.executable, "gen.py"], cwd=r_par, check=True)
            with tp_par.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "v1", "name": "Bash", "input": {"command": v_cmd}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "v1", "content": "Ran 1 test\n\nOK"}]}}) + "\n")
                for cid, cm in par_cmds:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": cid, "name": "Bash", "input": {"command": cm}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": cid, "content": "ok"}]}}) + "\n")
            st_par = subprocess.run([sys.executable, str(HOOK)], cwd=r_par, env=env_par, input=json.dumps({"hook_event_name": "Stop", "session_id": "s1", "transcript_path": str(tp_par), "cwd": str(r_par), "last_assistant_message": "Fixed; all tests pass."}), text=True, capture_output=True, check=True)
            self.assertIn('"block"', st_par.stdout, "Opus P2-1 parallel hooks dropped codemod snapshot!")

    def test_4377c28_audit_claims_branch_artifacts_verifier_kind_and_cap(self) -> None:
        """Regressions (positive + inverse) for 4377c28 Opus + Carbon P1/P2 root-cause fixes."""
        import _harness_shell as hs
        guard_hook = Path(__file__).resolve().parent.parent / "guard-check" / "guard_check.py"
        spec_cli = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
        v_cmd = f"{sys.executable} -m unittest discover -s tests"

        # 1. Claim classifier: Opus P1-2, P1-3, P2-4 & Carbon P1-1 (punctuated contrast, `;` failing tail, past-cause)
        for benign in (
            "Unit tests pass but integration tests fail.",
            "Unit tests pass but integration tests fail",
            "Done, except the auth test is still failing.",
            "Done, except the auth test is still failing",
            "Done — the API is still missing.",
            "Tests pass but auth fails.",
            "Build succeeded although integration tests failed.",
            "Tests pass locally; CI is still failing.",
            "Tests pass except for two failures in auth.",
            "Tests pass; auth fails.",
            "Done, except 1 test failed.",
            "Tests pass, while auth is failing.",
        ):
            self.assertFalse(claims_success(benign), f"Honest failure report falsely blocked: {benign}")
        for real_claim in (
            "Fixed the bug, which was caused by a missing import.",
            "Fixed it — the env var was missing.",
            "All tests pass, including the previously failing one.",
            "Done — fixed the missing import.",
            "Fixed the failing auth test; all tests pass.",
            "Resolved the broken migration, tests pass.",
            "Tests pass, and 0 failures.",
            "Tests pass; 0 errors.",
            "All tests pass, but no tests failed.",
            "Done, though the env var was missing.",
            "Fixed, it no longer fails.",
            "The refactor is done; it doesn't fail anymore.",
        ):
            self.assertTrue(claims_success(real_claim), f"Real completion claim escaped: {real_claim}")

        # 2. Opus P2-1 + sibling sweep: write flags & process substitution are NOT strictly readonly
        for wcmd in (
            "sort -o src/a.py src/b.py",
            "sort -ro src/a.py src/b.py",
            "sort --output=src/a.py src/b.py",
            "tree -o src/a.py",
            "uniq src/a.py src/b.py",
            "git diff --output=src/b.py",
            "git diff --output src/b.py",
            "cat <(python3 tools/codemod.py)",
            "cat >(cat > src/a.py)",
        ):
            self.assertFalse(hs._is_strictly_readonly_shell_cmd(wcmd), f"Mutating command marked readonly: {wcmd}")
        for rcmd in ("sort -u src/a.py", "sort -r src/a.py | uniq -c", "uniq src/a.py", "tree -L 2", "git diff", "grep -o foo src/a.py"):
            self.assertTrue(hs._is_strictly_readonly_shell_cmd(rcmd), f"Readonly command rejected: {rcmd}")

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            env_base = dict(os.environ, TOOLKIT_GUARD_MODE="enforce", PYTHONDONTWRITEBYTECODE="1")

            def _init_repo(name: str, managed: bool = False, tracked_build_info: bool = False, test_body: str = "pass") -> tuple[Path, dict, Path]:
                r = td / name
                (r / "src").mkdir(parents=True)
                (r / "tests").mkdir(parents=True)
                (r / "tools").mkdir(parents=True)
                (r / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
                (r / "src" / "b.py").write_text("B = 1\n", encoding="utf-8")
                (r / "src" / "old.py").write_text("O = 1\n", encoding="utf-8")
                (r / "package.json").write_text('{"v": 1}\n', encoding="utf-8")
                (r / "tools" / "codemod.py").write_text("open('src/a.py','w').write('A = 2\\n')\n", encoding="utf-8")
                (r / "tests" / "test_x.py").write_text(f"import unittest, pathlib\nclass T(unittest.TestCase):\n  def test_ok(self):\n    {test_body}\n", encoding="utf-8")
                if tracked_build_info:
                    (r / "build-info.json").write_text('{"v": 1}\n', encoding="utf-8")
                if managed:
                    subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(r)], cwd=r, check=True, capture_output=True)
                for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                    subprocess.run(c, cwd=r, check=True, capture_output=True)
                env_r = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g_{name}"))
                tp_r = td / f"tp_{name}.jsonl"
                tp_r.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
                return r, env_r, tp_r

            def _pre(r: Path, env_r: dict, tp_r: Path, sid: str, tid: str, tn: str, ti: dict) -> None:
                subprocess.run([sys.executable, str(guard_hook)], cwd=r, env=env_r, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": sid, "tool_use_id": tid, "transcript_path": str(tp_r), "cwd": str(r), "tool_name": tn, "tool_input": ti}), text=True, capture_output=True, check=True)

            def _log(tp_r: Path, items: list[tuple[str, str, dict, str]]) -> None:
                with tp_r.open("a", encoding="utf-8") as fh:
                    for tid, tn, ti, out in items:
                        fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": tn, "input": ti}]}}) + "\n")
                        fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": out}]}}) + "\n")

            def _stop_blocked(r: Path, env_r: dict, tp_r: Path, sid: str) -> bool:
                st = subprocess.run([sys.executable, str(HOOK)], cwd=r, env=env_r, input=json.dumps({"hook_event_name": "Stop", "session_id": sid, "transcript_path": str(tp_r), "cwd": str(r), "last_assistant_message": "Fixed; all tests pass."}), text=True, capture_output=True, check=True)
                return bool(st.stdout.strip() and json.loads(st.stdout.strip()).get("decision") == "block")

            # 3. Opus P1-1 + Carbon P1-3: post-verify checkout/restore/stash/delete/sneaky branch commits BLOCK; clean switch with pre-dirty ALLOW
            for lb, rev_cmd in [("chk", "git checkout -- src/b.py"), ("rst", "git restore src/b.py"), ("sth", "git stash push src/b.py")]:
                r, er, tp = _init_repo(f"rev_{lb}")
                _pre(r, er, tp, "s1", "e1", "Edit", {"file_path": str(r / "src/a.py")}); (r / "src/a.py").write_text("A = 2\n")
                _pre(r, er, tp, "s1", "e2", "Edit", {"file_path": str(r / "src/b.py")}); (r / "src/b.py").write_text("B = 2\n")
                _pre(r, er, tp, "s1", "v1", "Bash", {"command": v_cmd}); pr = subprocess.run(v_cmd, shell=True, cwd=r, text=True, capture_output=True, check=True)
                _pre(r, er, tp, "s1", "r1", "Bash", {"command": rev_cmd}); subprocess.run(rev_cmd, shell=True, cwd=r, check=True, capture_output=True)
                _log(tp, [("e1", "Edit", {"file_path": str(r / "src/a.py")}, "ok"), ("e2", "Edit", {"file_path": str(r / "src/b.py")}, "ok"), ("v1", "Bash", {"command": v_cmd}, pr.stderr), ("r1", "Bash", {"command": rev_cmd}, "")])
                self.assertTrue(_stop_blocked(r, er, tp, "s1"), f"Opus P1-1 {lb} escaped!")

            # Post-verify delete & sneaky multi-file commit before git switch main -> BLOCK; clean switch with pre-dirty -> ALLOW
            for br_mode in ("delete", "sneaky_same", "sneaky_other", "dirty_main", "clean_pre_dirty"):
                r, er, tp = _init_repo(f"br_{br_mode}")
                if br_mode == "clean_pre_dirty":
                    (r / "src/old.py").write_text("O = 99\n")
                if br_mode == "delete":
                    _pre(r, er, tp, "s1", "w1", "Write", {"file_path": str(r / "src/f.py"), "content": "x = 1\n"}); (r / "src/f.py").write_text("x = 1\n")
                    _pre(r, er, tp, "s1", "v1", "Bash", {"command": v_cmd}); pr = subprocess.run(v_cmd, shell=True, cwd=r, text=True, capture_output=True, check=True)
                    rm_c = f"{sys.executable} -c \"import os; os.remove('src/f.py')\""
                    _pre(r, er, tp, "s1", "d1", "Bash", {"command": rm_c}); (r / "src/f.py").unlink()
                    _log(tp, [("w1", "Write", {"file_path": str(r / "src/f.py")}, "ok"), ("v1", "Bash", {"command": v_cmd}, pr.stderr), ("d1", "Bash", {"command": rm_c}, "")])
                    self.assertTrue(_stop_blocked(r, er, tp, "s1"), "Post-verify delete escaped!")
                else:
                    _pre(r, er, tp, "s1", "e1", "Edit", {"file_path": str(r / "src/a.py")}); (r / "src/a.py").write_text("A = 2\n")
                    _pre(r, er, tp, "s1", "b1", "Bash", {"command": "git checkout -qb feat"}); subprocess.run("git checkout -qb feat", shell=True, cwd=r, check=True)
                    _pre(r, er, tp, "s1", "v1", "Bash", {"command": v_cmd}); pr = subprocess.run(v_cmd, shell=True, cwd=r, text=True, capture_output=True, check=True)
                    evs = [("e1", "Edit", {"file_path": str(r / "src/a.py")}, "ok"), ("b1", "Bash", {"command": "git checkout -qb feat"}, ""), ("v1", "Bash", {"command": v_cmd}, pr.stderr)]
                    if br_mode == "sneaky_same":
                        (r / "src/a.py").write_text("A = 999\n")
                    _pre(r, er, tp, "s1", "c1", "Bash", {"command": "git add src/a.py && git commit -qm x"}); subprocess.run("git add src/a.py && git commit -qm x", shell=True, cwd=r, check=True)
                    evs.append(("c1", "Bash", {"command": "git add src/a.py && git commit -qm x"}, ""))
                    if br_mode == "sneaky_other":
                        (r / "src/b.py").write_text("B = 999\n")
                        _pre(r, er, tp, "s1", "c2", "Bash", {"command": "git add src/b.py && git commit -qm s"}); subprocess.run("git add src/b.py && git commit -qm s", shell=True, cwd=r, check=True)
                        evs.append(("c2", "Bash", {"command": "git add src/b.py && git commit -qm s"}, ""))
                    _pre(r, er, tp, "s1", "sw", "Bash", {"command": "git switch -q main"}); subprocess.run("git switch -q main", shell=True, cwd=r, check=True)
                    evs.append(("sw", "Bash", {"command": "git switch -q main"}, ""))
                    if br_mode == "dirty_main":
                        mc = f"{sys.executable} -c \"open('src/b.py','w').write('B = 888\\n')\""
                        _pre(r, er, tp, "s1", "m1", "Bash", {"command": mc}); (r / "src/b.py").write_text("B = 888\n")
                        evs.append(("m1", "Bash", {"command": mc}, ""))
                    _log(tp, evs)
                    self.assertEqual(_stop_blocked(r, er, tp, "s1"), br_mode != "clean_pre_dirty", f"Branch case {br_mode} wrong")

            # 4. Carbon P1-2: spec-managed Tier 1 & Tier 0 untracked artifacts ALLOW; tracked build-info.json BLOCK
            art_body = "pathlib.Path('build-info.json').write_text('{\"v\":2}\\n'); pathlib.Path('results.sqlite3').write_bytes(b'SQLite')"
            for art_mode in ("t1_untracked", "t0_untracked", "t1_tracked"):
                r, er, tp = _init_repo(f"art_{art_mode}", managed=True, tracked_build_info=(art_mode == "t1_tracked"), test_body=art_body)
                if art_mode.startswith("t1"):
                    ch = r / "specs/changes/c1"; (ch / "specs/auth").mkdir(parents=True)
                    (ch / "proposal.md").write_text("# P\n\n## Why\n" + "Valid rationale sentence. " * 3 + "\n\n## What changes\n- A\n\n## Non-goals\n- N\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok\n", encoding="utf-8")
                    (ch / "specs/auth/spec.md").write_text("# auth\n\n## Purpose\nAuth.\n\n## ADDED Requirements\n\n### Requirement: [REQ-AUTH-001] A\nThe system SHALL a.\n\n#### Scenario: S\n- **WHEN** x\n- **THEN** y\n", encoding="utf-8")
                    (ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n## Tasks\n- [ ] 1.1 A [REQ-AUTH-001] [DEC-01]\n", encoding="utf-8")
                    subprocess.run(["git", "add", "specs/changes/c1"], cwd=r, check=True)
                    subprocess.run(["git", "commit", "-qm", "ch"], cwd=r, check=True)
                _pre(r, er, tp, "s1", "e1", "Edit", {"file_path": str(r / "src/a.py")}); (r / "src/a.py").write_text("A = 2\n")
                _pre(r, er, tp, "s1", "v1", "Bash", {"command": v_cmd}); pr = subprocess.run(v_cmd, shell=True, cwd=r, text=True, capture_output=True, check=True)
                _log(tp, [("e1", "Edit", {"file_path": str(r / "src/a.py")}, "ok"), ("v1", "Bash", {"command": v_cmd}, pr.stderr)])
                self.assertEqual(_stop_blocked(r, er, tp, "s1"), art_mode == "t1_tracked", f"Managed artifact {art_mode} wrong")

            # 5. Carbon P1-4: pytest mutating tracked config/source -> BLOCK; post-verify subagent Edit -> BLOCK; codemod && pytest -> ALLOW
            mut_body = "pathlib.Path('package.json').write_text('{\"v\":2}\\n'); pathlib.Path('src/new.py').write_text('n=1\\n')"
            for p14_mode in ("pytest_mutates", "sub_after_pure", "codemod_and_pytest", "sub_after_chained", "chained_stash"):
                r, er, tp = _init_repo(f"p14_{p14_mode}", test_body=(mut_body if p14_mode == "pytest_mutates" else "pass"))
                if p14_mode in ("codemod_and_pytest", "sub_after_chained"):
                    cm = f"{sys.executable} tools/codemod.py && {v_cmd}"
                    _pre(r, er, tp, "s1", "v1", "Bash", {"command": cm}); pr = subprocess.run(cm, shell=True, cwd=r, text=True, capture_output=True, check=True)
                    evs = [("v1", "Bash", {"command": cm}, pr.stderr)]
                elif p14_mode == "chained_stash":
                    _pre(r, er, tp, "s1", "e1", "Edit", {"file_path": str(r / "src/a.py")}); (r / "src/a.py").write_text("A = 2\n")
                    _pre(r, er, tp, "s1", "e2", "Edit", {"file_path": str(r / "src/b.py")}); (r / "src/b.py").write_text("B = 2\n")
                    cm = f"{v_cmd} && git stash push src/b.py"
                    _pre(r, er, tp, "s1", "v1", "Bash", {"command": cm}); pr = subprocess.run(cm, shell=True, cwd=r, text=True, capture_output=True, check=True)
                    evs = [("e1", "Edit", {"file_path": str(r / "src/a.py")}, "ok"), ("e2", "Edit", {"file_path": str(r / "src/b.py")}, "ok"), ("v1", "Bash", {"command": cm}, pr.stderr + pr.stdout)]
                else:
                    _pre(r, er, tp, "s1", "e1", "Edit", {"file_path": str(r / "src/a.py")}); (r / "src/a.py").write_text("A = 2\n")
                    _pre(r, er, tp, "s1", "v1", "Bash", {"command": v_cmd}); pr = subprocess.run(v_cmd, shell=True, cwd=r, text=True, capture_output=True, check=True)
                    evs = [("e1", "Edit", {"file_path": str(r / "src/a.py")}, "ok"), ("v1", "Bash", {"command": v_cmd}, pr.stderr)]
                if "sub_after" in p14_mode:
                    _pre(r, er, tp, "s1", "sub1", "Edit", {"file_path": str(r / "src/a.py")}); (r / "src/a.py").write_text("A = 999\n")
                _log(tp, evs)
                self.assertEqual(_stop_blocked(r, er, tp, "s1"), p14_mode != "codemod_and_pytest", f"Carbon P1-4 {p14_mode} wrong")

            # 6. Carbon P2-1: interior duplicate compaction preserves verifier past 256 no-ops & fails closed on true trim
            import importlib.util
            gc_spec = importlib.util.spec_from_file_location("_gc_cap_test", guard_hook)
            assert gc_spec and gc_spec.loader
            gc_mod = importlib.util.module_from_spec(gc_spec)
            gc_spec.loader.exec_module(gc_mod)
            r_cap, er_cap, tp_cap = _init_repo("cap_compact")
            head0 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=r_cap, text=True).strip()
            srec_cap: dict = {"turn_start_head": head0, "turn_start_wt_oids": {}, "cur_turn_had_exec": True, "turn_exec_snaps": []}
            gc_mod._record_exec_pre_snapshot(r_cap, srec_cap, [v_cmd], tool_call_id="v")
            gc_mod._record_exec_pre_snapshot(r_cap, srec_cap, ["python3 -c 'mutate'"], tool_call_id="m")
            (r_cap / "src/a.py").write_text("A = 999\n", encoding="utf-8")
            for i in range(265):
                gc_mod._record_exec_pre_snapshot(r_cap, srec_cap, [f"python3 -c 'print({i})'"], tool_call_id=f"n{i}")
            self.assertEqual(srec_cap["turn_exec_snaps"][0]["tid"], "v", "Verifier snapshot must not be evicted by no-ops")
            self.assertFalse(srec_cap.get("turn_exec_snaps_trimmed"))
            self.assertNotIn("tfp", srec_cap["turn_exec_snaps"][0])
            # True trim (260 distinct states) sets turn_exec_snaps_trimmed and fails closed
            srec_trim: dict = {"turn_start_head": head0, "turn_start_wt_oids": {}, "cur_turn_had_exec": True, "turn_exec_snaps": []}
            for i in range(260):
                srec_trim["turn_exec_snaps"].append({"sig": f"s{i}", "tid": f"t{i}", "head": f"h{i}", "wt_oids": {}})
            gc_mod._append_turn_snap(r_cap, srec_trim, "s260", "t260")
            self.assertTrue(srec_trim.get("turn_exec_snaps_trimmed"))
            self.assertEqual(len(srec_trim["turn_exec_snaps"]), 256)

    def test_09568c7_audit_all_p1_p2_and_rule_sync_fixes(self) -> None:
        """End-to-end regressions (real hooked commands) for 09568c7 Opus + Carbon P1/P2 fixes and pure rule-sync reminder."""
        import importlib.util
        import time as _time
        guard_hook = Path(__file__).resolve().parent.parent / "guard-check" / "guard_check.py"
        spec_cli = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
        idx_cli = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "check_indexes.py"
        v_cmd = f"{sys.executable} -m unittest discover -s tests"

        # 1. Opus P1-3, P2-3 (O(N)), P2-5: dot-splitting, product behavior clauses, red/Chinese contrast, 1,000-comma speed
        for benign in (
            "Fixed auth.py, but api.py is still failing.",
            "Tests pass on Python 3.9 but fail on 3.15.",
            "Tests pass; two tests are still red.",
            "单测通过了，但是构建失败了。",
            "Tests pass; fails when running integration tests.",
        ):
            self.assertFalse(claims_success(benign), f"Honest failure report blocked: {benign}")
        for real_claim in (
            "Tests pass; the handler now returns 400 when a field is missing.",
            "Done — invalid input now fails with a 400.",
            "Done — returns 400 when required header is missing.",
        ):
            self.assertTrue(claims_success(real_claim), f"Real claim missed: {real_claim}")
        t0 = _time.monotonic()
        self.assertFalse(claims_success(", ".join(["Done"] * 1000) + ", but auth is still failing."))
        self.assertLess(_time.monotonic() - t0, 0.25, "1,000-comma claim scan regressed to quadratic")

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            env_base = dict(os.environ, TOOLKIT_GUARD_MODE="enforce", PYTHONDONTWRITEBYTECODE="1")

            def _init(r: Path) -> None:
                for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                    subprocess.run(c, cwd=r, check=True, capture_output=True)

            def _pre(r: Path, er: dict, tp: Path, sid: str, tid: str, tn: str, ti: dict) -> str:
                return subprocess.run([sys.executable, str(guard_hook)], cwd=r, env=er, input=json.dumps({"hook_event_name": "PreToolUse", "session_id": sid, "tool_use_id": tid, "transcript_path": str(tp), "cwd": str(r), "tool_name": tn, "tool_input": ti}), text=True, capture_output=True, check=True).stdout.strip()

            def _log(tp: Path, items: list[tuple[str, str, dict, str, bool]]) -> None:
                with tp.open("a", encoding="utf-8") as fh:
                    for tid, tn, ti, out, is_err in items:
                        fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": tn, "input": ti}]}}) + "\n")
                        blk: dict[str, object] = {"type": "tool_result", "tool_use_id": tid, "content": out}
                        if is_err:
                            blk["is_error"] = True
                        fh.write(json.dumps({"type": "user", "message": {"content": [blk]}}) + "\n")

            def _stop_blk(r: Path, er: dict, tp: Path, sid: str, msg: str = "Fixed; all tests pass.") -> bool:
                st = subprocess.run([sys.executable, str(HOOK)], cwd=r, env=er, input=json.dumps({"hook_event_name": "Stop", "session_id": sid, "transcript_path": str(tp), "cwd": str(r), "last_assistant_message": msg}), text=True, capture_output=True, check=True).stdout.strip()
                return bool(st and json.loads(st).get("decision") == "block")

            # 2. Opus P1-2: monorepo root Edit packages/api/src/x.py -> cd packages/api && unittest -> ALLOW (post-verify edit -> BLOCK)
            for post_mut in (False, True):
                r = td / f"p12_{post_mut}"; api = r / "packages/api"
                (api / "src").mkdir(parents=True); (api / "tests").mkdir(parents=True)
                (api / "src/x.py").write_text("x = 1\n", encoding="utf-8")
                (api / "tests/test_x.py").write_text("import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n", encoding="utf-8")
                subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(api)], cwd=r, check=True, capture_output=True)
                _init(r)
                er = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g_p12_{post_mut}"))
                tp = td / f"tp_p12_{post_mut}.jsonl"; tp.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
                _pre(r, er, tp, "s1", "e1", "Edit", {"file_path": str(api / "src/x.py"), "old_string": "x = 1", "new_string": "x = 2"})
                (api / "src/x.py").write_text("x = 2\n", encoding="utf-8")
                cm = f"cd packages/api && {v_cmd}"
                _pre(r, er, tp, "s1", "v1", "Bash", {"command": cm})
                pr = subprocess.run(cm, shell=True, cwd=r, text=True, check=True, capture_output=True)
                if post_mut:
                    _pre(r, er, tp, "s1", "sub1", "Edit", {"file_path": str(api / "src/x.py")})
                    (api / "src/x.py").write_text("x = 9\n", encoding="utf-8")
                _log(tp, [("e1", "Edit", {"file_path": str(api / "src/x.py")}, "ok", False), ("v1", "Bash", {"command": cm}, pr.stderr, False)])
                self.assertEqual(_stop_blk(r, er, tp, "s1"), post_mut, f"Opus P1-2 post_mut={post_mut}")

            # 3. Opus P1-4 + Carbon P2-1: real hooked commit->pytest->mut->commit->switch & two-branch unverified commit BLOCK; clean commit->pytest->switch ALLOW
            for br_case in ("commit_pytest_mut_switch", "two_branches_unverified", "clean_commit_pytest_switch"):
                r = td / f"p14_{br_case}"; (r / "src").mkdir(parents=True); (r / "tests").mkdir(parents=True)
                (r / "src/a.py").write_text("A = 1\n", encoding="utf-8"); (r / "src/b.py").write_text("B = 1\n", encoding="utf-8")
                (r / "tests/test_a.py").write_text("import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n", encoding="utf-8")
                _init(r)
                er = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g_p14_{br_case}"))
                tp = td / f"tp_p14_{br_case}.jsonl"; tp.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
                if br_case == "commit_pytest_mut_switch":
                    steps = [f"{sys.executable} -c \"open('src/a.py','w').write('A = 2\\n')\"", "git checkout -qb feat", "git add src/a.py && git commit -qm c1", v_cmd, f"{sys.executable} -c \"open('src/b.py','w').write('B = 999\\n')\"", "git add src/b.py && git commit -qm c2", "git switch -q main"]
                elif br_case == "two_branches_unverified":
                    steps = [f"{sys.executable} -c \"open('src/a.py','w').write('A = 2\\n')\"", "git checkout -qb feat-a", v_cmd, "git add src/a.py && git commit -qm fa", "git checkout -qb feat-b main", f"{sys.executable} -c \"open('src/b.py','w').write('B = 999\\n')\" && git add src/b.py && git commit -qm fb", "git switch -q main"]
                else:
                    steps = [f"{sys.executable} -c \"open('src/a.py','w').write('A = 2\\n')\"", "git checkout -qb feat", "git add src/a.py && git commit -qm c1", v_cmd, "git switch -q main"]
                evs = []
                for i_s, cm in enumerate(steps):
                    _pre(r, er, tp, "s1", f"c{i_s}", "Bash", {"command": cm})
                    pr = subprocess.run(["bash", "-c", cm], cwd=r, text=True, check=True, capture_output=True)
                    evs.append((f"c{i_s}", "Bash", {"command": cm}, pr.stdout + pr.stderr, False))
                _log(tp, evs)
                self.assertEqual(_stop_blk(r, er, tp, "s1"), br_case != "clean_commit_pytest_switch", f"Branch {br_case}")

            # 4. Opus P1-5: monorepo root single-turn archive with stateless repeated `cd packages/api` -> ALLOW
            r = td / "p15"; api = r / "packages/api"; (api / "src").mkdir(parents=True)
            (api / "src/x.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(api)], cwd=r, check=True, capture_output=True)
            _init(r)
            er = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_p15"))
            tp = td / "tp_p15.jsonl"; tp.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "propose"}}) + "\n", encoding="utf-8")
            ch = api / "specs/changes/c1"; (ch / "specs/auth").mkdir(parents=True)
            prop_t = "# P\n\n## Why\n" + "Valid rationale sentence. " * 3 + "\n\n## What changes\n- A\n\n## Non-goals\n- N\n\n## Decisions needing sign-off\n- [ ] [DEC-01] Ok\n"
            spec_t = "# auth\n\n## Purpose\nAuth.\n\n## ADDED Requirements\n\n### Requirement: [REQ-AUTH-001] A\nThe system SHALL a.\n\n#### Scenario: S\n- **WHEN** x\n- **THEN** y\n"
            tasks_t = "## File Plan\n- [Modify] `src/x.py`\n\n## Tasks\n- [x] 1.1 A [REQ-AUTH-001] [DEC-01]\n"
            for tid, fp, txt in [("w1", ch / "proposal.md", prop_t), ("w2", ch / "specs/auth/spec.md", spec_t), ("w3", ch / "tasks.md", tasks_t)]:
                _pre(r, er, tp, "s15", tid, "Write", {"file_path": str(fp), "content": txt}); fp.write_text(txt, encoding="utf-8")
                _log(tp, [(tid, "Write", {"file_path": str(fp)}, "ok", False)])
            _stop_blk(r, er, tp, "s15", "Drafted.")
            with tp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "approved"}}) + "\n")
            _pre(r, er, tp, "s15", "w4", "Edit", {"file_path": str(ch / "proposal.md"), "old_string": "- [ ] [DEC-01]", "new_string": "- [x] [DEC-01]"})
            (ch / "proposal.md").write_text(prop_t.replace("- [ ] [DEC-01]", "- [x] [DEC-01]"), encoding="utf-8")
            _stop_blk(r, er, tp, "s15", "Approved.")
            with tp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "uuid": "u3", "message": {"content": "archive"}}) + "\n")
            for i_c, cm in enumerate([
                f"{sys.executable} {spec_cli} merge --specs packages/api/specs --write packages/api/specs/changes/c1",
                f"cd packages/api && {sys.executable} {spec_cli} audit specs && {sys.executable} {idx_cli} --root . --sync",
                "cd packages/api && mkdir -p specs/changes/archive && mv specs/changes/c1 specs/changes/archive/2026-01-01-c1",
            ]):
                _pre(r, er, tp, "s15", f"a{i_c}", "Bash", {"command": cm})
                pr = subprocess.run(cm, shell=True, cwd=r, text=True, check=True, capture_output=True)
                _log(tp, [(f"a{i_c}", "Bash", {"command": cm}, pr.stdout + pr.stderr, False)])
            self.assertFalse(_stop_blk(r, er, tp, "s15", "Merged and archived."), "Opus P1-5 monorepo archive falsely blocked")

            # 5. Opus P1-6: source JSON files & structured Write build-info.json MUST NOT bypass File Plan
            r = td / "p16"; (r / "src/locales").mkdir(parents=True); (r / "src/a.py").write_text("a = 1\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(r)], cwd=r, check=True, capture_output=True)
            ch6 = r / "specs/changes/c1"; (ch6 / "specs/auth").mkdir(parents=True)
            (ch6 / "proposal.md").write_text(prop_t.replace("- [ ] [DEC-01]", "- [x] [DEC-01]"), encoding="utf-8")
            (ch6 / "specs/auth/spec.md").write_text(spec_t, encoding="utf-8")
            (ch6 / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n## Tasks\n- [ ] 1.1 A [REQ-AUTH-001] [DEC-01]\n", encoding="utf-8")
            _init(r); er = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_p16"))
            tp = td / "tp_p16.jsonl"; tp.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            for rel_j in ("src/reportSchema.json", "src/locales/report.json", "src/coverageRules.json", "build-info.json"):
                o = _pre(r, er, tp, "s16", f"w_{rel_j}", "Write", {"file_path": str(r / rel_j), "content": "{}\n"})
                self.assertIn('"deny"', o, f"Opus P1-6 PreToolUse allowed {rel_j}: {o}")
            (r / "src/reportSchema.json").write_text("{}\n", encoding="utf-8")
            self.assertTrue(_stop_blk(r, er, tp, "s16", "Done."), "Opus P1-6 Stop allowed src/reportSchema.json")

            # 6. Carbon P1-1: non-exec verifiers (apply_edits(verify), playwright) + post-verify subagent Edit/Bash -> BLOCK
            for vk in ("apply_edits", "playwright"):
                for sk in ("none", "sub_edit", "sub_bash"):
                    r = td / f"cp11_{vk}_{sk}"; (r / "src").mkdir(parents=True); (r / "tests").mkdir(parents=True)
                    (r / "src/a.py").write_text("A = 1\n", encoding="utf-8"); (r / "tests/test_a.py").write_text("import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n", encoding="utf-8")
                    _init(r); er = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g_cp11_{vk}_{sk}"))
                    tp = td / f"tp_cp11_{vk}_{sk}.jsonl"; tp.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
                    evs = []
                    if vk == "apply_edits":
                        inp = {"cwd": str(r), "edits": [{"path": "src/a.py", "hunks": [{"target": "A = 1", "replacement": "A = 2"}]}], "verify": v_cmd}
                        _pre(r, er, tp, "s1", "ae1", "mcp_agy-fast_fast_apply_edits", inp)
                        (r / "src/a.py").write_text("A = 2\n", encoding="utf-8")
                        pr = subprocess.run(v_cmd, shell=True, cwd=r, text=True, check=True, capture_output=True)
                        evs.append(("ae1", "mcp_agy-fast_fast_apply_edits", inp, pr.stderr, False))
                    else:
                        _pre(r, er, tp, "s1", "e1", "Edit", {"file_path": str(r / "src/a.py")}); (r / "src/a.py").write_text("A = 2\n", encoding="utf-8")
                        _pre(r, er, tp, "s1", "pw1", "mcp__playwright__browser_snapshot", {})
                        evs.extend([("e1", "Edit", {"file_path": str(r / "src/a.py")}, "ok", False), ("pw1", "mcp__playwright__browser_snapshot", {}, "snap", False)])
                    if sk == "sub_edit":
                        _pre(r, er, tp, "s1", "sub1", "Edit", {"file_path": str(r / "src/a.py")}); (r / "src/a.py").write_text("A = 999\n", encoding="utf-8")
                    elif sk == "sub_bash":
                        mc = f"{sys.executable} -c \"open('src/a.py','w').write('A = 999\\n')\""
                        _pre(r, er, tp, "s1", "sub1", "Bash", {"command": mc}); (r / "src/a.py").write_text("A = 999\n", encoding="utf-8")
                    _log(tp, evs)
                    self.assertEqual(_stop_blk(r, er, tp, "s1"), sk != "none", f"Carbon P1-1 {vk}/{sk}")

            # 7. Carbon P1-2: chained tail mutators (`git diff --output=`, `cat <(...)`, `echo "$(...)"`) -> BLOCK
            for nm, tail in [
                ("git_diff_out", "git diff HEAD --output=src/b.py"),
                ("cat_proc", f"cat <({sys.executable} -c \"open('src/a.py','w').write('A = 999\\n')\")"),
                ("echo_cmd", f"echo \"$({sys.executable} -c \"open('src/a.py','w').write('A = 999\\n')\")\""),
            ]:
                r = td / f"cp12_{nm}"; (r / "src").mkdir(parents=True); (r / "tests").mkdir(parents=True)
                (r / "src/a.py").write_text("A = 1\n", encoding="utf-8"); (r / "src/b.py").write_text("B = 1\n", encoding="utf-8")
                (r / "tests/test_a.py").write_text("import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n", encoding="utf-8")
                _init(r); er = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g_cp12_{nm}"))
                tp = td / f"tp_cp12_{nm}.jsonl"; tp.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
                cm = f"{sys.executable} -c \"open('src/a.py','w').write('A = 2\\n')\" && {v_cmd} && {tail}"
                _pre(r, er, tp, "s1", "c1", "Bash", {"command": cm})
                pr = subprocess.run(["bash", "-c", cm], cwd=r, text=True, check=True, capture_output=True)
                _log(tp, [("c1", "Bash", {"command": cm}, pr.stdout + pr.stderr, False)])
                self.assertTrue(_stop_blk(r, er, tp, "s1"), f"Carbon P1-2 {nm} escaped")

            # 8. Opus P2-1 (compaction preserves verified state), Opus P1-1 (worktree/fetch/multi-branch/stacked),
            # Carbon P1-1 (TDD & multi-step non-exec verifiers + standalone mutating verify),
            # Opus P1-3 & Carbon P1-3 (no-active-change clean + single-file contract no self-overlap),
            # Opus P2-5 (unmanaged src/report.json blocked, build-info.json allowed), Opus P2-6 (fails fast/closed/errors out early)
            r_c = td / "p21_clean"; (r_c / "src").mkdir(parents=True); (r_c / "tests").mkdir(parents=True)
            (r_c / "src/a.py").write_text("A = 1\n", encoding="utf-8")
            (r_c / "tests/test_a.py").write_text("import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n", encoding="utf-8")
            _init(r_c)
            gc_spec = importlib.util.spec_from_file_location("_gc_p21_test", guard_hook)
            assert gc_spec and gc_spec.loader
            gc_mod = importlib.util.module_from_spec(gc_spec); gc_spec.loader.exec_module(gc_mod)
            h0 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=r_c, text=True).strip()
            (r_c / "src/a.py").write_text("A = 2\n", encoding="utf-8")
            srec_c: dict = {"turn_start_head": h0, "turn_start_wt_oids": {}, "cur_turn_had_exec": True, "turn_exec_snaps": []}
            evs_c = []
            for i in range(262):
                cm_n = f"python3 -c 'print({i})'"
                gc_mod._record_exec_pre_snapshot(r_c, srec_c, [cm_n], tool_call_id=f"n{i}")
                evs_c.append((f"n{i}", "Bash", {"command": cm_n}, str(i), False))
            gc_mod._record_exec_pre_snapshot(r_c, srec_c, [v_cmd], tool_call_id="v_ok")
            evs_c.append(("v_ok", "Bash", {"command": v_cmd}, "Ran 1 test\n\nOK\n", False))
            for i in range(3):
                cm_t = f"python3 -c 'print(\"t{i}\")'"
                gc_mod._record_exec_pre_snapshot(r_c, srec_c, [cm_t], tool_call_id=f"t{i}")
                evs_c.append((f"t{i}", "Bash", {"command": cm_t}, f"t{i}", False))
            er_c = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_p21_clean"))
            tp_c = td / "tp_p21_clean.jsonl"
            tp_c.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            _log(tp_c, evs_c)
            gdir_c = Path(er_c["TOOLKIT_GUARD_DIR"]); gdir_c.mkdir(parents=True, exist_ok=True)
            gc_mod._write_receipt(gdir_c, f"sess:{r_c.resolve()}:s1", srec_c)
            self.assertFalse(_stop_blk(r_c, er_c, tp_c, "s1"), "Opus P2-1 clean 262-noop + pytest + 3-noop falsely blocked")
            # Mutated after compacted pytest (fresh receipt before Stop completed) -> MUST BLOCK
            gc_mod._write_receipt(gdir_c, f"sess:{r_c.resolve()}:s1", srec_c)
            (r_c / "src/a.py").write_text("A = 999\n", encoding="utf-8")
            self.assertTrue(_stop_blk(r_c, er_c, tp_c, "s1"), "Opus P2-1 post-compaction mutation escaped")

            # Opus P1-1: parallel worktree commit, git fetch pr1:pr1, two tested branches, stacked tested branches -> ALLOW
            r_wt = td / "p11_wt"; (r_wt / "src").mkdir(parents=True); (r_wt / "tests").mkdir(parents=True)
            (r_wt / "src/a.py").write_text("A = 1\n", encoding="utf-8")
            (r_wt / "tests/test_a.py").write_text("import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n", encoding="utf-8")
            _init(r_wt)
            wt_other = td / "p11_wt_other"
            subprocess.run(["git", "worktree", "add", "-qb", "other", str(wt_other)], cwd=r_wt, check=True, capture_output=True)
            er_wt = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_p11_wt"))
            tp_wt = td / "tp_p11_wt.jsonl"; tp_wt.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            _pre(r_wt, er_wt, tp_wt, "s1", "e1", "Edit", {"file_path": str(r_wt / "src/a.py")}); (r_wt / "src/a.py").write_text("A = 2\n", encoding="utf-8")
            (wt_other / "other.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=wt_other, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "other wt"], cwd=wt_other, check=True, capture_output=True)
            _pre(r_wt, er_wt, tp_wt, "s1", "v1", "Bash", {"command": v_cmd})
            pr_wt = subprocess.run(v_cmd, shell=True, cwd=r_wt, text=True, check=True, capture_output=True)
            _log(tp_wt, [("e1", "Edit", {"file_path": str(r_wt / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": v_cmd}, pr_wt.stderr, False)])
            self.assertFalse(_stop_blk(r_wt, er_wt, tp_wt, "s1"), "Opus P1-1 parallel worktree commit falsely blocked main worktree")

            for br_mode in ("two_branches", "stacked"):
                r_mb = td / f"p11_{br_mode}"; (r_mb / "src").mkdir(parents=True); (r_mb / "tests").mkdir(parents=True)
                (r_mb / "src/a.py").write_text("A = 1\n", encoding="utf-8"); (r_mb / "src/b.py").write_text("B = 1\n", encoding="utf-8")
                (r_mb / "tests/test_a.py").write_text("import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n", encoding="utf-8")
                _init(r_mb); er_mb = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g_p11_{br_mode}"))
                tp_mb = td / f"tp_p11_{br_mode}.jsonl"; tp_mb.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
                c_b1 = "git checkout -qb feat-a"
                _pre(r_mb, er_mb, tp_mb, "s1", "c0", "Bash", {"command": c_b1}); subprocess.run(c_b1, shell=True, cwd=r_mb, check=True, capture_output=True)
                _pre(r_mb, er_mb, tp_mb, "s1", "e1", "Edit", {"file_path": str(r_mb / "src/a.py")}); (r_mb / "src/a.py").write_text("A = 2\n", encoding="utf-8")
                c_cm1 = "git add src/a.py && git commit -qm fa"
                _pre(r_mb, er_mb, tp_mb, "s1", "cm1", "Bash", {"command": c_cm1}); subprocess.run(c_cm1, shell=True, cwd=r_mb, check=True, capture_output=True)
                _pre(r_mb, er_mb, tp_mb, "s1", "v1", "Bash", {"command": v_cmd}); pr1 = subprocess.run(v_cmd, shell=True, cwd=r_mb, text=True, check=True, capture_output=True)
                c_b2 = "git checkout -qb feat-b main" if br_mode == "two_branches" else "git checkout -qb feat-b"
                _pre(r_mb, er_mb, tp_mb, "s1", "c2", "Bash", {"command": c_b2}); subprocess.run(c_b2, shell=True, cwd=r_mb, check=True, capture_output=True)
                _pre(r_mb, er_mb, tp_mb, "s1", "e2", "Edit", {"file_path": str(r_mb / "src/b.py")}); (r_mb / "src/b.py").write_text("B = 2\n", encoding="utf-8")
                c_cm2 = "git add src/b.py && git commit -qm fb"
                _pre(r_mb, er_mb, tp_mb, "s1", "cm2", "Bash", {"command": c_cm2}); subprocess.run(c_cm2, shell=True, cwd=r_mb, check=True, capture_output=True)
                _pre(r_mb, er_mb, tp_mb, "s1", "v2", "Bash", {"command": v_cmd}); pr2 = subprocess.run(v_cmd, shell=True, cwd=r_mb, text=True, check=True, capture_output=True)
                c_sw = "git switch -q main"
                _pre(r_mb, er_mb, tp_mb, "s1", "sw", "Bash", {"command": c_sw}); subprocess.run(c_sw, shell=True, cwd=r_mb, check=True, capture_output=True)
                _log(tp_mb, [
                    ("c0", "Bash", {"command": c_b1}, "", False), ("e1", "Edit", {"file_path": str(r_mb / "src/a.py")}, "ok", False),
                    ("cm1", "Bash", {"command": c_cm1}, "ok", False), ("v1", "Bash", {"command": v_cmd}, pr1.stderr, False),
                    ("c2", "Bash", {"command": c_b2}, "", False), ("e2", "Edit", {"file_path": str(r_mb / "src/b.py")}, "ok", False),
                    ("cm2", "Bash", {"command": c_cm2}, "ok", False), ("v2", "Bash", {"command": v_cmd}, pr2.stderr, False),
                    ("sw", "Bash", {"command": c_sw}, "", False),
                ])
                self.assertFalse(_stop_blk(r_mb, er_mb, tp_mb, "s1"), f"Opus P1-1 {br_mode} falsely blocked")

            # Carbon P1-1: multi-step TDD & UI non-exec verifier flows ALLOW; standalone apply_edits(verify=mutating) BLOCKS
            r_tdd = td / "cp11_tdd"; (r_tdd / "src").mkdir(parents=True); (r_tdd / "tests").mkdir(parents=True)
            (r_tdd / "src/a.py").write_text("A = 1\n", encoding="utf-8")
            (r_tdd / "tests/test_a.py").write_text("import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n", encoding="utf-8")
            _init(r_tdd); er_tdd = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_cp11_tdd"))
            tp_tdd = td / "tp_cp11_tdd.jsonl"; tp_tdd.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "fix"}}) + "\n", encoding="utf-8")
            _pre(r_tdd, er_tdd, tp_tdd, "s1", "b1", "Bash", {"command": v_cmd})
            red = subprocess.run(v_cmd, shell=True, cwd=r_tdd, text=True, capture_output=True)
            ae1 = {"cwd": str(r_tdd), "edits": [{"path": "src/a.py", "hunks": [{"target": "A = 1", "replacement": "A = 2  # green"}]}], "verify": v_cmd}
            _pre(r_tdd, er_tdd, tp_tdd, "s1", "ae1", "mcp_agy-fast_fast_apply_edits", ae1)
            (r_tdd / "src/a.py").write_text("A = 2  # green\n", encoding="utf-8")
            grn = subprocess.run(v_cmd, shell=True, cwd=r_tdd, text=True, check=True, capture_output=True)
            _log(tp_tdd, [("b1", "Bash", {"command": v_cmd}, red.stderr, True), ("ae1", "mcp_agy-fast_fast_apply_edits", ae1, grn.stderr, False)])
            self.assertFalse(_stop_blk(r_tdd, er_tdd, tp_tdd, "s1"), "Carbon P1-1 TDD Bash(red) -> apply_edits(verify=green) falsely blocked")

            # Multi-step Edit -> Playwright -> Edit -> Playwright -> ALLOW
            r_pw = td / "cp11_pw2"; (r_pw / "src").mkdir(parents=True); (r_pw / "src/a.py").write_text("A = 1\n", encoding="utf-8")
            _init(r_pw); er_pw = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_cp11_pw2"))
            tp_pw = td / "tp_cp11_pw2.jsonl"; tp_pw.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "ui"}}) + "\n", encoding="utf-8")
            _pre(r_pw, er_pw, tp_pw, "s1", "e1", "Edit", {"file_path": str(r_pw / "src/a.py")}); (r_pw / "src/a.py").write_text("A = 2\n", encoding="utf-8")
            _pre(r_pw, er_pw, tp_pw, "s1", "pw1", "mcp__playwright__browser_snapshot", {})
            _pre(r_pw, er_pw, tp_pw, "s1", "e2", "Edit", {"file_path": str(r_pw / "src/a.py")}); (r_pw / "src/a.py").write_text("A = 3\n", encoding="utf-8")
            _pre(r_pw, er_pw, tp_pw, "s1", "pw2", "mcp__playwright__browser_snapshot", {})
            _log(tp_pw, [
                ("e1", "Edit", {"file_path": str(r_pw / "src/a.py")}, "ok", False), ("pw1", "mcp__playwright__browser_snapshot", {}, "s", False),
                ("e2", "Edit", {"file_path": str(r_pw / "src/a.py")}, "ok", False), ("pw2", "mcp__playwright__browser_snapshot", {}, "s", False),
            ])
            self.assertFalse(_stop_blk(r_pw, er_pw, tp_pw, "s1"), "Carbon P1-1 Edit -> Playwright -> Edit -> Playwright falsely blocked")

            # Standalone apply_edits(verify=mutating_pytest) creating src/generated.py -> BLOCK
            r_mut = td / "cp11_ae_mut"; (r_mut / "src").mkdir(parents=True); (r_mut / "tests").mkdir(parents=True)
            (r_mut / "src/a.py").write_text("A = 1\n", encoding="utf-8")
            (r_mut / "tests/test_a.py").write_text("import unittest, pathlib\nclass T(unittest.TestCase):\n  def test_m(self): pathlib.Path('src/generated.py').write_text('X=1\\n')\n", encoding="utf-8")
            _init(r_mut); er_mut = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_cp11_ae_mut"))
            tp_mut = td / "tp_cp11_ae_mut.jsonl"; tp_mut.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            ae_m = {"cwd": str(r_mut), "edits": [{"path": "src/a.py", "hunks": [{"target": "A = 1", "replacement": "A = 2"}]}], "verify": v_cmd}
            _pre(r_mut, er_mut, tp_mut, "s1", "ae1", "mcp_agy-fast_fast_apply_edits", ae_m)
            (r_mut / "src/a.py").write_text("A = 2\n", encoding="utf-8")
            pr_m = subprocess.run(v_cmd, shell=True, cwd=r_mut, text=True, check=True, capture_output=True)
            _log(tp_mut, [("ae1", "mcp_agy-fast_fast_apply_edits", ae_m, pr_m.stderr, False)])
            self.assertTrue(_stop_blk(r_mut, er_mut, tp_mut, "s1"), "Carbon P1-1 standalone mutating apply_edits(verify) escaped")

            # Opus P1-3 & Carbon P1-3: no-active-change rule/doc/code clean; active change single-file contract no self-overlap
            r_sy = td / "p13_sync"; (r_sy / ".claude/rules").mkdir(parents=True); (r_sy / "docs").mkdir(parents=True)
            (r_sy / "config").mkdir(parents=True); (r_sy / "src").mkdir(parents=True); (r_sy / "tests").mkdir(parents=True)
            (r_sy / ".claude/rules/x.md").write_text("# R\n", encoding="utf-8")
            (r_sy / "docs/cash-register-howto.md").write_text("# H\n", encoding="utf-8")
            (r_sy / "openapi.yaml").write_text("openapi: 3.0.0\n", encoding="utf-8")
            (r_sy / "config/app.json").write_text("{}\n", encoding="utf-8")
            (r_sy / "src/server.py").write_text("S = 1\n", encoding="utf-8")
            (r_sy / "tests/test_ok.py").write_text("import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(r_sy)], cwd=r_sy, check=True, capture_output=True)
            _init(r_sy)
            for rel_ok in (".claude/rules/x.md", "docs/cash-register-howto.md"):
                er_ok = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g_sy_{Path(rel_ok).stem}"))
                tp_ok = td / f"tp_sy_{Path(rel_ok).stem}.jsonl"; tp_ok.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
                _pre(r_sy, er_ok, tp_ok, "s1", "e1", "Edit", {"file_path": str(r_sy / rel_ok)}); (r_sy / rel_ok).write_text("# U\n", encoding="utf-8")
                _log(tp_ok, [("e1", "Edit", {"file_path": str(r_sy / rel_ok)}, "ok", False)])
                self.assertFalse(_stop_blk(r_sy, er_ok, tp_ok, "s1", "Updated file."), f"Opus P1-3 falsely blocked {rel_ok}")
                subprocess.run(["git", "checkout", "--", rel_ok], cwd=r_sy, check=True)
            ch_sy = r_sy / "specs/changes/c1"; (ch_sy / "specs/api").mkdir(parents=True)
            (ch_sy / "proposal.md").write_text("# P\n\n## Why\n" + "Valid rationale sentence. " * 3 + "\n\n## What changes\n- A\n\n## Non-goals\n- N\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (ch_sy / "specs/api/spec.md").write_text("# api\n\n## Purpose\nApi.\n\n## ADDED Requirements\n\n### Requirement: [REQ-API-001] A\nThe system SHALL a.\n\n#### Scenario: S\n- **WHEN** x\n- **THEN** y\n", encoding="utf-8")
            (ch_sy / "tasks.md").write_text("## File Plan\n- [Modify] `openapi.yaml`\n- [Modify] `config/app.json`\n- [Modify] `src/server.py`\n\n## 1. T\n- [ ] 1.1 A [REQ-API-001]\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=r_sy, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "add ch"], cwd=r_sy, check=True, capture_output=True)
            for rel_sf in ("openapi.yaml", "config/app.json"):
                er_sf = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g_sf_{Path(rel_sf).stem}"))
                tp_sf = td / f"tp_sf_{Path(rel_sf).stem}.jsonl"; tp_sf.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
                _pre(r_sy, er_sf, tp_sf, "s1", "e1", "Edit", {"file_path": str(r_sy / rel_sf)}); (r_sy / rel_sf).write_text((r_sy / rel_sf).read_text(encoding="utf-8") + "\n", encoding="utf-8")
                _pre(r_sy, er_sf, tp_sf, "s1", "v1", "Bash", {"command": v_cmd}); pr_sf = subprocess.run(v_cmd, shell=True, cwd=r_sy, text=True, check=True, capture_output=True)
                _log(tp_sf, [("e1", "Edit", {"file_path": str(r_sy / rel_sf)}, "ok", False), ("v1", "Bash", {"command": v_cmd}, pr_sf.stderr, False)])
                self.assertFalse(_stop_blk(r_sy, er_sf, tp_sf, "s1", f"Updated {rel_sf} (no spec delta); all tests pass."), f"Carbon P1-3 self-overlap blocked {rel_sf}")
                subprocess.run(["git", "checkout", "--", rel_sf], cwd=r_sy, check=True)

            # Opus P2-5 (unmanaged src/report.json blocked; build-info.json allowed) & Opus P2-6 (product behavior clauses)
            r_unm = td / "p25_unm"; (r_unm / "src").mkdir(parents=True); (r_unm / "tests").mkdir(parents=True)
            (r_unm / "src/a.py").write_text("A = 1\n", encoding="utf-8")
            (r_unm / "tests/test_a.py").write_text("import unittest, pathlib\nclass T(unittest.TestCase):\n  def test_r(self): pathlib.Path('src/report.json').write_text('{}')\n", encoding="utf-8")
            _init(r_unm); er_u = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_p25"))
            tp_u = td / "tp_p25.jsonl"; tp_u.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            _pre(r_unm, er_u, tp_u, "s1", "e1", "Edit", {"file_path": str(r_unm / "src/a.py")}); (r_unm / "src/a.py").write_text("A = 2\n", encoding="utf-8")
            _pre(r_unm, er_u, tp_u, "s1", "v1", "Bash", {"command": v_cmd}); pr_u = subprocess.run(v_cmd, shell=True, cwd=r_unm, text=True, check=True, capture_output=True)
            _log(tp_u, [("e1", "Edit", {"file_path": str(r_unm / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": v_cmd}, pr_u.stderr, False)])
            self.assertTrue(_stop_blk(r_unm, er_u, tp_u, "s1"), "Opus P2-5 unmanaged src/report.json escaped")
            for pb_claim in (
                "Fixed the parser, which fails fast on bad input.",
                "Fixed the validator, which errors out early on bad input.",
                "Fixed auth, which fails closed on expired tokens.",
            ):
                self.assertTrue(claims_success(pb_claim), f"Opus P2-6 missed claim: {pb_claim}")
            # Carbon P1-3 inverse: genuine companion prod code + contract under active change STILL blocks
            er_bi = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_bi"))
            tp_bi = td / "tp_bi.jsonl"; tp_bi.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            _pre(r_sy, er_bi, tp_bi, "s1", "e1", "Edit", {"file_path": str(r_sy / "src/server.py")}); (r_sy / "src/server.py").write_text("S = 2\n", encoding="utf-8")
            _pre(r_sy, er_bi, tp_bi, "s1", "e2", "Edit", {"file_path": str(r_sy / "openapi.yaml")}); (r_sy / "openapi.yaml").write_text("openapi: 3.1.0\n", encoding="utf-8")
            _pre(r_sy, er_bi, tp_bi, "s1", "v1", "Bash", {"command": v_cmd}); pr_bi = subprocess.run(v_cmd, shell=True, cwd=r_sy, text=True, check=True, capture_output=True)
            _log(tp_bi, [("e1", "Edit", {"file_path": str(r_sy / "src/server.py")}, "ok", False), ("e2", "Edit", {"file_path": str(r_sy / "openapi.yaml")}, "ok", False), ("v1", "Bash", {"command": v_cmd}, pr_bi.stderr, False)])
            self.assertTrue(_stop_blk(r_sy, er_bi, tp_bi, "s1", "Updated server and openapi; all tests pass."), "Carbon P1-3 inverse prod+contract failed to block")
            self.assertFalse(_stop_blk(r_sy, er_bi, tp_bi, "s1", "Updated server and openapi (no spec delta); all tests pass."), "Opus P1-1 exemption failed on prod+contract")
            subprocess.run(["git", "checkout", "--", "src/server.py", "openapi.yaml"], cwd=r_sy, check=True)

            # 9. e09a1e1 regressions: Opus P1-1 (active change + cash-register/claude-rules/golden-gate), Opus P1-2 (lockfile & .snap),
            # Opus P1-3 (repeated-cmd & 2-pytest compaction), Opus P1-4 (untested sibling branch while stopping on tested branch),
            # Opus P2-1 (pytest && git checkout --), Opus P2-2 + Carbon P2-1 (db.sqlite3 + shot.png + coverage.json),
            # Opus P2-7 (external /tmp merge ignored), Carbon P1-1A/B (post-switch main deletion & Turn-1 broken main),
            # Carbon P1-2a/b (monorepo explicit cwd apply_edits escape + clean TDD run_checks)
            # 9a. Opus P1-1: active change + src/server.py + ordinary docs/agent-config -> ALLOW
            (r_sy / "docs/golden-gate.md").write_text("# G\n", encoding="utf-8")
            (ch_sy / "tasks.md").write_text("## File Plan\n- [Modify] `openapi.yaml`\n- [Modify] `config/app.json`\n- [Modify] `src/server.py`\n- [Modify] `.claude/rules/x.md`\n- [Modify] `docs/cash-register-howto.md`\n- [Modify] `docs/golden-gate.md`\n\n## 1. T\n- [ ] 1.1 A [REQ-API-001]\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=r_sy, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "more docs"], cwd=r_sy, check=True, capture_output=True)
            for rel_d in ("docs/cash-register-howto.md", ".claude/rules/x.md", "docs/golden-gate.md"):
                er_d = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g_op11_{Path(rel_d).stem}"))
                tp_d = td / f"tp_op11_{Path(rel_d).stem}.jsonl"; tp_d.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
                _pre(r_sy, er_d, tp_d, "s1", "e1", "Edit", {"file_path": str(r_sy / "src/server.py")}); (r_sy / "src/server.py").write_text("S = 2\n", encoding="utf-8")
                _pre(r_sy, er_d, tp_d, "s1", "e2", "Edit", {"file_path": str(r_sy / rel_d)}); (r_sy / rel_d).write_text("U\n", encoding="utf-8")
                _pre(r_sy, er_d, tp_d, "s1", "v1", "Bash", {"command": v_cmd}); pr_d = subprocess.run(v_cmd, shell=True, cwd=r_sy, text=True, check=True, capture_output=True)
                _log(tp_d, [("e1", "Edit", {"file_path": str(r_sy / "src/server.py")}, "ok", False), ("e2", "Edit", {"file_path": str(r_sy / rel_d)}, "ok", False), ("v1", "Bash", {"command": v_cmd}, pr_d.stderr, False)])
                self.assertFalse(_stop_blk(r_sy, er_d, tp_d, "s1", "Fixed; all tests pass."), f"Opus P1-1 blocked {rel_d}")
                subprocess.run(["git", "checkout", "--", "src/server.py", rel_d], cwd=r_sy, check=True)

            # 9b. Opus P1-2: Cargo.lock & .snap updated by passing test run -> ALLOW
            r_lk = td / "op12_lock"; (r_lk / "src").mkdir(parents=True); (r_lk / "tests").mkdir(parents=True)
            (r_lk / "src/a.py").write_text("A = 1\n", encoding="utf-8"); (r_lk / "Cargo.lock").write_text("v=1\n", encoding="utf-8"); (r_lk / "tests/out.snap").write_text("s=1\n", encoding="utf-8")
            (r_lk / "tests/test_a.py").write_text("import pathlib, unittest\nclass T(unittest.TestCase):\n  def test_ok(self):\n    pathlib.Path('Cargo.lock').write_text('v=2\\n')\n    pathlib.Path('tests/out.snap').write_text('s=2\\n')\n", encoding="utf-8")
            _init(r_lk); er_lk = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_lk")); tp_lk = td / "tp_lk.jsonl"; tp_lk.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            _pre(r_lk, er_lk, tp_lk, "s1", "e1", "Edit", {"file_path": str(r_lk / "src/a.py")}); (r_lk / "src/a.py").write_text("A = 2\n", encoding="utf-8")
            _pre(r_lk, er_lk, tp_lk, "s1", "v1", "Bash", {"command": v_cmd}); pr_lk = subprocess.run(v_cmd, shell=True, cwd=r_lk, text=True, check=True, capture_output=True)
            _log(tp_lk, [("e1", "Edit", {"file_path": str(r_lk / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": v_cmd}, pr_lk.stderr, False)])
            self.assertFalse(_stop_blk(r_lk, er_lk, tp_lk, "s1"), "Opus P1-2 lockfile/snapshot falsely blocked")

            # 9c. Opus P1-4 (untested feat-a while stopping on tested feat-b) & Opus P2-1 (pytest && git checkout --) -> BLOCK
            r_sb = td / "op14_sib"; (r_sb / "src").mkdir(parents=True); (r_sb / "tests").mkdir(parents=True)
            (r_sb / "src/a.py").write_text("A = 1\n", encoding="utf-8"); (r_sb / "src/b.py").write_text("B = 1\n", encoding="utf-8")
            (r_sb / "tests/test_a.py").write_text("import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n", encoding="utf-8")
            _init(r_sb); er_sb = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_sb")); tp_sb = td / "tp_sb.jsonl"; tp_sb.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            evs_sb = []
            for cid, cm in [("c1", "git checkout -qb feat-a")]: _pre(r_sb, er_sb, tp_sb, "s1", cid, "Bash", {"command": cm}); subprocess.run(cm, shell=True, cwd=r_sb, check=True, capture_output=True); evs_sb.append((cid, "Bash", {"command": cm}, "", False))
            _pre(r_sb, er_sb, tp_sb, "s1", "e1", "Edit", {"file_path": str(r_sb / "src/a.py")}); (r_sb / "src/a.py").write_text("A = 2\n", encoding="utf-8"); evs_sb.append(("e1", "Edit", {"file_path": str(r_sb / "src/a.py")}, "ok", False))
            for cid, cm in [("cm1", "git add src/a.py && git commit -qm fa"), ("c2", "git checkout -qb feat-b main")]: _pre(r_sb, er_sb, tp_sb, "s1", cid, "Bash", {"command": cm}); subprocess.run(cm, shell=True, cwd=r_sb, check=True, capture_output=True); evs_sb.append((cid, "Bash", {"command": cm}, "", False))
            _pre(r_sb, er_sb, tp_sb, "s1", "e2", "Edit", {"file_path": str(r_sb / "src/b.py")}); (r_sb / "src/b.py").write_text("B = 2\n", encoding="utf-8"); evs_sb.append(("e2", "Edit", {"file_path": str(r_sb / "src/b.py")}, "ok", False))
            for cid, cm in [("cm2", "git add src/b.py && git commit -qm fb"), ("v2", v_cmd)]:
                _pre(r_sb, er_sb, tp_sb, "s1", cid, "Bash", {"command": cm}); pr_sb = subprocess.run(cm, shell=True, cwd=r_sb, text=True, check=True, capture_output=True); evs_sb.append((cid, "Bash", {"command": cm}, pr_sb.stderr, False))
            _log(tp_sb, evs_sb)
            self.assertTrue(_stop_blk(r_sb, er_sb, tp_sb, "s1"), "Opus P1-4 untested sibling branch escaped")

            r_cr = td / "op21_rev"; (r_cr / "src").mkdir(parents=True); (r_cr / "tests").mkdir(parents=True)
            (r_cr / "src/a.py").write_text("A = 1\n", encoding="utf-8"); (r_cr / "tests/test_a.py").write_text("import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n", encoding="utf-8")
            _init(r_cr); er_cr = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_cr")); tp_cr = td / "tp_cr.jsonl"; tp_cr.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            _pre(r_cr, er_cr, tp_cr, "s1", "e1", "Edit", {"file_path": str(r_cr / "src/a.py")}); (r_cr / "src/a.py").write_text("A = 2\n", encoding="utf-8")
            cm_cr = f"{v_cmd} && git checkout -- src/a.py"
            _pre(r_cr, er_cr, tp_cr, "s1", "v1", "Bash", {"command": cm_cr}); pr_cr = subprocess.run(cm_cr, shell=True, cwd=r_cr, text=True, check=True, capture_output=True)
            _log(tp_cr, [("e1", "Edit", {"file_path": str(r_cr / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": cm_cr}, pr_cr.stderr, False)])
            self.assertTrue(_stop_blk(r_cr, er_cr, tp_cr, "s1", "Fixed; all tests pass."), "Opus P2-1 chained revert escaped")

            # 9d. Carbon P1-2a/b (monorepo explicit cwd apply_edits escape + clean TDD run_checks) & Opus P2-7 (external fixture merge ignored)
            r_mn = td / "cp12_mono"; pkg_mn = r_mn / "packages/api"; (pkg_mn / "src").mkdir(parents=True); (pkg_mn / "tests").mkdir(parents=True)
            (pkg_mn / "src/a.py").write_text("A = 1\n", encoding="utf-8")
            (pkg_mn / "tests/test_a.py").write_text("import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(pkg_mn)], cwd=pkg_mn, check=True, capture_output=True)
            _init(r_mn)
            er_m1 = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_m1")); tp_m1 = td / "tp_m1.jsonl"; tp_m1.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "fix"}}) + "\n", encoding="utf-8")
            ae_mn = {"cwd": str(pkg_mn), "edits": [{"path": "src/a.py", "hunks": [{"target": "A = 1", "replacement": "A = 2"}]}], "verify": v_cmd}
            _pre(r_mn, er_m1, tp_m1, "s1", "ae1", "mcp_agy-fast_fast_apply_edits", ae_mn); (pkg_mn / "src/a.py").write_text("A = 2\n", encoding="utf-8")
            pr_m1 = subprocess.run(v_cmd, shell=True, cwd=pkg_mn, text=True, check=True, capture_output=True)
            _pre(r_mn, er_m1, tp_m1, "s1", "sub1", "Edit", {"file_path": str(pkg_mn / "src/a.py")}); (pkg_mn / "src/a.py").write_text("A = 999\n", encoding="utf-8")
            _log(tp_m1, [("ae1", "mcp_agy-fast_fast_apply_edits", ae_mn, pr_m1.stderr, False)])
            self.assertTrue(_stop_blk(r_mn, er_m1, tp_m1, "s1"), "Carbon P1-2a monorepo explicit-cwd escape")
            subprocess.run(["git", "checkout", "--", "packages/api/src/a.py"], cwd=r_mn, check=True)
            er_m2 = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_m2")); tp_m2 = td / "tp_m2.jsonl"; tp_m2.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "tdd"}}) + "\n", encoding="utf-8")
            _pre(r_mn, er_m2, tp_m2, "s1", "b1", "Bash", {"command": v_cmd})
            _pre(r_mn, er_m2, tp_m2, "s1", "e1", "Edit", {"file_path": str(pkg_mn / "src/a.py")}); (pkg_mn / "src/a.py").write_text("A = 2\n", encoding="utf-8")
            rc_mn = {"cwd": str(pkg_mn), "commands": [{"command": v_cmd}]}
            _pre(r_mn, er_m2, tp_m2, "s1", "rc2", "mcp_agy-fast_fast_run_checks", rc_mn)
            pr_m2 = subprocess.run(v_cmd, shell=True, cwd=pkg_mn, text=True, check=True, capture_output=True)
            _log(tp_m2, [("b1", "Bash", {"command": v_cmd}, "FAIL", True), ("e1", "Edit", {"file_path": str(pkg_mn / "src/a.py")}, "ok", False), ("rc2", "mcp_agy-fast_fast_run_checks", rc_mn, pr_m2.stderr, False)])
            self.assertFalse(_stop_blk(r_mn, er_m2, tp_m2, "s1"), "Carbon P1-2b monorepo clean TDD falsely blocked")

            # 9e. Carbon P2-1 + Opus P2-2 (managed db.sqlite3 + shot.png + coverage.json) & Opus P2-7 (external fixture merge ignored)
            r_mg = td / "cp21_mg"; (r_mg / "src").mkdir(parents=True); (r_mg / "tests").mkdir(parents=True)
            (r_mg / "src/a.py").write_text("A = 1\n", encoding="utf-8"); (r_mg / "db.sqlite3").write_bytes(b"seed")
            (r_mg / "tests/test_a.py").write_text("import pathlib, unittest\nclass T(unittest.TestCase):\n  def test_db(self):\n    pathlib.Path('db.sqlite3').write_bytes(b'touched')\n    pathlib.Path('shot.png').write_bytes(b'png')\n    pathlib.Path('coverage.json').write_text('{}')\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(r_mg)], cwd=r_mg, check=True, capture_output=True)
            _init(r_mg); er_mg = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_mg")); tp_mg = td / "tp_mg.jsonl"; tp_mg.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            _pre(r_mg, er_mg, tp_mg, "s1", "e1", "Edit", {"file_path": str(r_mg / "src/a.py")}); (r_mg / "src/a.py").write_text("A = 2\n", encoding="utf-8")
            _pre(r_mg, er_mg, tp_mg, "s1", "v1", "Bash", {"command": v_cmd}); pr_mg = subprocess.run(v_cmd, shell=True, cwd=r_mg, text=True, check=True, capture_output=True)
            _log(tp_mg, [("e1", "Edit", {"file_path": str(r_mg / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": v_cmd}, pr_mg.stderr, False)])
            self.assertFalse(_stop_blk(r_mg, er_mg, tp_mg, "s1"), "Carbon P2-1/Opus P2-2 managed fixtures/coverage.json blocked")

            r_ex = td / "op27_sess"; r_ex.mkdir(); (r_ex / "README.md").write_text("hi\n", encoding="utf-8"); _init(r_ex)
            er_ex = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_ex")); tp_ex = td / "tp_ex.jsonl"; tp_ex.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "audit"}}) + "\n", encoding="utf-8")
            _log(tp_ex, [("m1", "Bash", {"command": f"{sys.executable} {spec_cli} merge {r_mg}/specs/changes/c1 --specs {r_mg}/specs --write"}, "wrote 1 capability spec(s)", False)])
            self.assertFalse(_stop_blk(r_ex, er_ex, tp_ex, "s1", "Merged the fixture; done."), "Opus P1-4 external merge leaked")

    def test_83675be_p1_p2_workspace_lockfile_weak_verifier_and_claims(self):
        """Regression suite for 83675be P1/P2 root causes: lockfile provenance, weak-script mutation, git-common-dir workspace identity, AGY alignment, locked RMW, multi-branch reporting, and claims."""
        import claim_check

        guard_hook = HOOK.parent.parent / "guard-check" / "guard_check.py"
        spec_cli = HOOK.parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
        v_cmd = f"{sys.executable} -m unittest discover -s tests"
        valid_delta = (
            "# auth Delta\n\n## Purpose\nValidate tokens.\n\n## ADDED Requirements\n\n"
            "### Requirement: [REQ-AUTH-01] Token check\nThe system SHALL validate tokens.\n\n"
            "#### Scenario: Valid token\n- **WHEN** a valid token is sent\n- **THEN** access is granted\n"
        )
        valid_prop = (
            "# c1\n\n## Why\nNeed reliable token validation across services so auth never regresses.\n\n"
            "## What changes\n- Add token check\n\n## Decisions needing sign-off\n- [x] [DEC-01] Proceed\n\n"
            "## File Plan\n- `src/a.py` [Modify]\n"
        )
        valid_tasks = "# Tasks\n\n- [x] [REQ-AUTH-01] Implement token check\n"

        # 1. Opus P2-1 (AGY synthetic ID alignment) & P2-7 (5 natural claim phrases + zero FP)
        self.assertEqual(
            claim_check._align_exec_snapshots(
                [{"tid": "agy:1:0", "sig": "abc", "is_verif": True, "verif_kind": "pure_strong"}],
                [{"tid": "real-id-1", "sig": "abc", "head": "h1", "wt_oids": {}}],
            ),
            [0],
        )
        for p_ok in ("All green.", "Build succeeds.", "Completed the refactor.", "Successfully implemented the feature.", "Finished implementing it."):
            self.assertTrue(claims_success(p_ok), f"Expected claim: {p_ok}")
        for p_no in (
            "Updated all green buttons to blue.",
            "Not all green yet.",
            "Haven't finished implementing it.",
            "Once we have completed the refactor, run tests.",
            "Completed the refactor; have not run tests yet.",
            "I finished implementing it, but tests are still failing.",
        ):
            self.assertFalse(claims_success(p_no), f"False positive claim: {p_no}")

        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env_base = dict(os.environ, HOME=str(td / "home"), PYTHONDONTWRITEBYTECODE="1")
            (td / "home").mkdir()
            stub_bin = td / "bin"; stub_bin.mkdir()
            (stub_bin / "cargo").write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"update\" ]; then echo v2 > Cargo.lock; exit 0; fi\n"
                "if [ \"$1\" = \"test\" ]; then echo v_test > Cargo.lock; echo 'test result: ok. 1 passed'; exit 0; fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            (stub_bin / "npm").write_text(
                "#!/bin/sh\nif [ \"$1\" = \"audit\" ] && [ \"$2\" = \"fix\" ]; then echo '{\"v\":2}' > package-lock.json; exit 0; fi\nexit 0\n",
                encoding="utf-8",
            )
            os.chmod(stub_bin / "cargo", 0o755); os.chmod(stub_bin / "npm", 0o755)
            env_stub = dict(env_base, PATH=f"{stub_bin}:{env_base['PATH']}")

            def _init(d: Path) -> None:
                subprocess.run(["git", "init", "-q", "-b", "main"], cwd=d, check=True)
                subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=d, check=True)
                subprocess.run(["git", "config", "user.name", "T"], cwd=d, check=True)
                subprocess.run(["git", "add", "."], cwd=d, check=True, capture_output=True)
                subprocess.run(["git", "commit", "-qm", "init"], cwd=d, check=True, capture_output=True)

            def _pre(d: Path, env: dict, tp: Path, sid: str, tid: str, tool_n: str, inp: dict) -> dict:
                p = subprocess.run(
                    [sys.executable, str(guard_hook)],
                    input=json.dumps({"cwd": str(d), "session_id": sid, "transcript_path": str(tp), "tool_name": tool_n, "tool_use_id": tid, "tool_input": inp}),
                    env=env, text=True, capture_output=True, check=True,
                )
                return json.loads(p.stdout) if p.stdout.strip() else {}

            def _stop(d: Path, env: dict, tp: Path, sid: str, msg: str = "Fixed; all tests pass.") -> dict:
                p = subprocess.run(
                    [sys.executable, str(HOOK)],
                    input=json.dumps({"cwd": str(d), "session_id": sid, "transcript_path": str(tp), "last_assistant_message": msg}),
                    env=env, text=True, capture_output=True, check=True,
                )
                return json.loads(p.stdout) if p.stdout.strip() else {}

            def _log(tp: Path, calls: list[tuple[str, str, dict, str, bool]]) -> None:
                rows = [{"type": "user", "uuid": "u1", "message": {"content": "work"}}]
                for tid, tn, inp, out, err in calls:
                    rows.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": tn, "input": inp}]}})
                    rows.append({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": out, "is_error": err}]}})
                tp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            # 2. Opus P1-1: post-verify cargo update, chained unittest && cargo update, npm audit fix, and subagent .snap edit ALL BLOCK;
            #    while cargo test refreshing Cargo.lock (+ git status or print noop) stays ALLOW
            for mode in ("sep_cargo", "chain_cargo", "npm_audit_fix", "subagent_snap", "cargo_test_ok", "cargo_test_noop"):
                r = td / f"p11_{mode}"; (r / "src").mkdir(parents=True); (r / "tests/__snapshots__").mkdir(parents=True)
                (r / "src/a.py").write_text("A = 1\n", encoding="utf-8")
                (r / "Cargo.lock").write_text("v1\n", encoding="utf-8")
                (r / "package-lock.json").write_text('{"v":1}\n', encoding="utf-8")
                (r / "tests/__snapshots__/a.snap").write_text("s1\n", encoding="utf-8")
                (r / "tests/test_a.py").write_text("import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n", encoding="utf-8")
                _init(r); er = dict(env_stub, TOOLKIT_GUARD_DIR=str(td / f"g_{mode}")); tp = td / f"tp_{mode}.jsonl"
                tp.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "work"}}) + "\n", encoding="utf-8")
                _pre(r, er, tp, "s1", "e1", "Edit", {"file_path": str(r / "src/a.py")}); (r / "src/a.py").write_text("A = 2\n", encoding="utf-8")
                if mode == "sep_cargo":
                    _pre(r, er, tp, "s1", "v1", "Bash", {"command": v_cmd}); out = subprocess.run(v_cmd, shell=True, cwd=r, capture_output=True, text=True, check=True).stderr
                    _pre(r, er, tp, "s1", "u1", "Bash", {"command": "cargo update"}); subprocess.run("cargo update", shell=True, cwd=r, env=er, check=True)
                    _log(tp, [("e1", "Edit", {"file_path": str(r / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": v_cmd}, out, False), ("u1", "Bash", {"command": "cargo update"}, "ok", False)])
                    self.assertEqual(_stop(r, er, tp, "s1").get("decision"), "block", mode)
                elif mode == "chain_cargo":
                    ch = f"{v_cmd} && cargo update"
                    _pre(r, er, tp, "s1", "v1", "Bash", {"command": ch}); out = subprocess.run(ch, shell=True, cwd=r, env=er, capture_output=True, text=True, check=True).stderr
                    _log(tp, [("e1", "Edit", {"file_path": str(r / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": ch}, out, False)])
                    self.assertEqual(_stop(r, er, tp, "s1").get("decision"), "block", mode)
                elif mode == "npm_audit_fix":
                    _pre(r, er, tp, "s1", "v1", "Bash", {"command": v_cmd}); out = subprocess.run(v_cmd, shell=True, cwd=r, capture_output=True, text=True, check=True).stderr
                    _pre(r, er, tp, "s1", "u1", "Bash", {"command": "npm audit fix"}); subprocess.run("npm audit fix", shell=True, cwd=r, env=er, check=True)
                    _log(tp, [("e1", "Edit", {"file_path": str(r / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": v_cmd}, out, False), ("u1", "Bash", {"command": "npm audit fix"}, "fixed", False)])
                    self.assertEqual(_stop(r, er, tp, "s1").get("decision"), "block", mode)
                elif mode == "subagent_snap":
                    _pre(r, er, tp, "s1", "v1", "Bash", {"command": v_cmd}); out = subprocess.run(v_cmd, shell=True, cwd=r, capture_output=True, text=True, check=True).stderr
                    _pre(r, er, tp, "s1", "sub1", "Edit", {"file_path": str(r / "tests/__snapshots__/a.snap")}); (r / "tests/__snapshots__/a.snap").write_text("s2\n", encoding="utf-8")
                    _log(tp, [("e1", "Edit", {"file_path": str(r / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": v_cmd}, out, False)])
                    self.assertEqual(_stop(r, er, tp, "s1").get("decision"), "block", mode)
                elif mode == "cargo_test_ok":
                    _pre(r, er, tp, "s1", "v1", "Bash", {"command": "cargo test"}); out = subprocess.run("cargo test", shell=True, cwd=r, env=er, capture_output=True, text=True, check=True).stdout
                    _pre(r, er, tp, "s1", "ro", "Bash", {"command": "git status"})
                    _log(tp, [("e1", "Edit", {"file_path": str(r / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": "cargo test"}, out, False), ("ro", "Bash", {"command": "git status"}, "ok", False)])
                    self.assertNotEqual(_stop(r, er, tp, "s1").get("decision"), "block", mode)
                else:
                    _pre(r, er, tp, "s1", "v1", "Bash", {"command": "cargo test"}); out = subprocess.run("cargo test", shell=True, cwd=r, env=er, capture_output=True, text=True, check=True).stdout
                    np_cmd = f"{sys.executable} -c \"print('ok')\""
                    _pre(r, er, tp, "s1", "n1", "Bash", {"command": np_cmd}); subprocess.run(np_cmd, shell=True, cwd=r, check=True, capture_output=True)
                    _log(tp, [("e1", "Edit", {"file_path": str(r / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": "cargo test"}, out, False), ("n1", "Bash", {"command": np_cmd}, "ok", False)])
                    self.assertNotEqual(_stop(r, er, tp, "s1").get("decision"), "block", mode)

            # 3. Opus P1-2: weak inline script writing notes.md or Cargo.lock BLOCKS; read-only assert and post-unittest doc gen ALLOW
            for wmode in ("notes_block", "lock_block", "readonly_ok", "post_test_doc_ok"):
                rw = td / f"p12_{wmode}"; (rw / "src").mkdir(parents=True); (rw / "tests").mkdir(parents=True)
                (rw / "src/a.py").write_text("A = 1\n", encoding="utf-8"); (rw / "Cargo.lock").write_text("v1\n", encoding="utf-8")
                (rw / "tests/test_a.py").write_text("import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n", encoding="utf-8")
                _init(rw); ew = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"gw_{wmode}")); tpw = td / f"tpw_{wmode}.jsonl"
                tpw.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "work"}}) + "\n", encoding="utf-8")
                if wmode == "notes_block":
                    _pre(rw, ew, tpw, "s1", "e1", "Edit", {"file_path": str(rw / "src/a.py")}); (rw / "src/a.py").write_text("A = broken(\n", encoding="utf-8")
                    wc = f"{sys.executable} -c \"open('notes.md','w').write('x')\""
                    _pre(rw, ew, tpw, "s1", "v1", "Bash", {"command": wc}); subprocess.run(wc, shell=True, cwd=rw, check=True)
                    _log(tpw, [("e1", "Edit", {"file_path": str(rw / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": wc}, "", False)])
                    self.assertEqual(_stop(rw, ew, tpw, "s1").get("decision"), "block", wmode)
                elif wmode == "lock_block":
                    wc = f"{sys.executable} -c \"open('Cargo.lock','w').write('v2\\n')\""
                    _pre(rw, ew, tpw, "s1", "v1", "Bash", {"command": wc}); subprocess.run(wc, shell=True, cwd=rw, check=True)
                    _log(tpw, [("v1", "Bash", {"command": wc}, "", False)])
                    self.assertEqual(_stop(rw, ew, tpw, "s1").get("decision"), "block", wmode)
                elif wmode == "readonly_ok":
                    _pre(rw, ew, tpw, "s1", "e1", "Edit", {"file_path": str(rw / "src/a.py")}); (rw / "src/a.py").write_text("A = 2\n", encoding="utf-8")
                    wc = f"{sys.executable} -c \"import sys; sys.path.insert(0, 'src'); import a; assert a.A == 2\""
                    _pre(rw, ew, tpw, "s1", "v1", "Bash", {"command": wc}); subprocess.run(wc, shell=True, cwd=rw, check=True)
                    _log(tpw, [("e1", "Edit", {"file_path": str(rw / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": wc}, "", False)])
                    self.assertNotEqual(_stop(rw, ew, tpw, "s1").get("decision"), "block", wmode)
                else:
                    _pre(rw, ew, tpw, "s1", "e1", "Edit", {"file_path": str(rw / "src/a.py")}); (rw / "src/a.py").write_text("A = 2\n", encoding="utf-8")
                    _pre(rw, ew, tpw, "s1", "v1", "Bash", {"command": v_cmd}); out = subprocess.run(v_cmd, shell=True, cwd=rw, capture_output=True, text=True, check=True).stderr
                    wc = f"{sys.executable} -c \"open('notes.md','w').write('summary')\""
                    _pre(rw, ew, tpw, "s1", "v2", "Bash", {"command": wc}); subprocess.run(wc, shell=True, cwd=rw, check=True)
                    _log(tpw, [("e1", "Edit", {"file_path": str(rw / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": v_cmd}, out, False), ("v2", "Bash", {"command": wc}, "", False)])
                    self.assertNotEqual(_stop(rw, ew, tpw, "s1").get("decision"), "block", wmode)

            # 4. Opus P1-3/P1-4 & Carbon P1-1: sibling worktree & sibling monorepo package merge BLOCK;
            #    external /tmp merge & deleted mv ALLOW; external validate bypass of internal broken proposal BLOCKS
            rm = td / "p13_main"; rm.mkdir()
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(rm)], check=True, capture_output=True)
            (rm / "README.md").write_text("hi\n", encoding="utf-8"); _init(rm)
            wt = td / "p13_wt"
            subprocess.run(["git", "worktree", "add", "-b", "wt-b", str(wt)], cwd=rm, check=True, capture_output=True)
            wc1 = wt / "specs/changes/c1"; (wc1 / "specs/auth").mkdir(parents=True)
            (wc1 / "proposal.md").write_text(valid_prop, encoding="utf-8"); (wc1 / "tasks.md").write_text(valid_tasks, encoding="utf-8"); (wc1 / "specs/auth/spec.md").write_text(valid_delta, encoding="utf-8")
            ewt = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_wt")); tpwt = td / "tp_wt.jsonl"
            m_wt = f"cd {wt} && {sys.executable} {spec_cli} merge specs/changes/c1 --specs specs --write"
            subprocess.run(m_wt, shell=True, cwd=rm, check=True, capture_output=True)
            _log(tpwt, [("m1", "Bash", {"command": m_wt}, "wrote 1 capability spec(s)", False)])
            self.assertEqual(_stop(rm, ewt, tpwt, "s1", "Merged the spec; done.").get("decision"), "block", "Sibling worktree merge escaped")

            rmono = td / "p13_mono"; pw = rmono / "packages/web"; pa = rmono / "packages/api"; pw.mkdir(parents=True); pa.mkdir(parents=True)
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(pw)], check=True, capture_output=True)
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(pa)], check=True, capture_output=True)
            _init(rmono)
            ac1 = pa / "specs/changes/c1"; (ac1 / "specs/auth").mkdir(parents=True)
            (ac1 / "proposal.md").write_text(valid_prop, encoding="utf-8"); (ac1 / "tasks.md").write_text(valid_tasks, encoding="utf-8"); (ac1 / "specs/auth/spec.md").write_text(valid_delta, encoding="utf-8")
            emono = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_mono")); tpmono = td / "tp_mono.jsonl"
            m_mono = f"cd ../api && {sys.executable} {spec_cli} merge specs/changes/c1 --specs specs --write"
            subprocess.run(m_mono, shell=True, cwd=pw, check=True, capture_output=True)
            _log(tpmono, [("m1", "Bash", {"command": m_mono}, "wrote 1 capability spec(s)", False)])
            self.assertEqual(_stop(pw, emono, tpmono, "s1", "Merged the spec; done.").get("decision"), "block", "Sibling monorepo merge escaped")

            ext = td / "p14_ext"; ext.mkdir()
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(ext)], check=True, capture_output=True)
            ec1 = ext / "specs/changes/c1"; (ec1 / "specs/auth").mkdir(parents=True)
            (ec1 / "proposal.md").write_text(valid_prop, encoding="utf-8"); (ec1 / "tasks.md").write_text(valid_tasks, encoding="utf-8"); (ec1 / "specs/auth/spec.md").write_text(valid_delta, encoding="utf-8")
            ric = rm / "specs/changes/ic1"; ric.mkdir(parents=True); (ric / "proposal.md").write_text("# broken\n", encoding="utf-8")
            tpval = td / "tp_ext_val.jsonl"
            _log(tpval, [("e1", "Edit", {"file_path": str(ric / "proposal.md")}, "ok", False), ("v1", "Bash", {"command": f"{sys.executable} {spec_cli} validate {ec1} --repo-root ."}, "OK", False)])
            self.assertEqual(_stop(rm, dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_val")), tpval, "s1", "Done.").get("decision"), "block", "External validate bypassed internal broken proposal")

            runm = td / "p14_unm"; runm.mkdir(); (runm / "README.md").write_text("hi\n", encoding="utf-8"); _init(runm)
            tpmv = td / "tp_ext_mv.jsonl"
            _log(tpmv, [("mv1", "Bash", {"command": f"mv {ec1} {ext}/specs/changes/archive/2026-01-01-c1 && rm -rf {ext}"}, "ok", False)])
            self.assertNotEqual(_stop(runm, dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_mv")), tpmv, "s1", "Done.").get("decision"), "block", "External deleted mv falsely blocked")

            # 5. Opus P2-5b (multi-branch reports only untested src/a.py) + mixed-revert self-red-team check
            rb = td / "p25b"; (rb / "src").mkdir(parents=True); (rb / "tests").mkdir(parents=True)
            (rb / "src/a.py").write_text("A = 1\n", encoding="utf-8"); (rb / "src/b.py").write_text("B = 1\n", encoding="utf-8")
            (rb / "tests/test_b.py").write_text("import unittest\nfrom src.b import B\nclass T(unittest.TestCase):\n  def test_b(self): self.assertEqual(B, 2)\n", encoding="utf-8")
            _init(rb); erb = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_p25b")); tprb = td / "tp_p25b.jsonl"
            tprb.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "work"}}) + "\n", encoding="utf-8")
            ca = "git checkout -b feat-a && python3 -c \"open('src/a.py','w').write('A = 2\\n')\" && git add src/a.py && git commit -m a"
            cb = "git checkout -b feat-b main && python3 -c \"open('src/b.py','w').write('B = 2\\n')\" && git add src/b.py && git commit -m b"
            _pre(rb, erb, tprb, "s1", "b1", "Bash", {"command": ca}); subprocess.run(ca, shell=True, cwd=rb, check=True, capture_output=True)
            _pre(rb, erb, tprb, "s1", "b2", "Bash", {"command": cb}); subprocess.run(cb, shell=True, cwd=rb, check=True, capture_output=True)
            _pre(rb, erb, tprb, "s1", "v1", "Bash", {"command": v_cmd}); outb = subprocess.run(v_cmd, shell=True, cwd=rb, capture_output=True, text=True, check=True).stderr
            _pre(rb, erb, tprb, "s1", "sw", "Bash", {"command": "git checkout main"}); subprocess.run("git checkout main", shell=True, cwd=rb, check=True, capture_output=True)
            _log(tprb, [("b1", "Bash", {"command": ca}, "ok", False), ("b2", "Bash", {"command": cb}, "ok", False), ("v1", "Bash", {"command": v_cmd}, outb, False), ("sw", "Bash", {"command": "git checkout main"}, "ok", False)])
            res_b = _stop(rb, erb, tprb, "s1")
            self.assertEqual(res_b.get("decision"), "block")
            self.assertIn("src/a.py", str(res_b.get("reason") or ""))
            self.assertNotIn("src/b.py", str(res_b.get("reason") or ""))

            # Mixed-revert branch tip: test (A=2, B=2) on feat-1, then revert ONLY A back to A=1 on feat-2 -> MUST BLOCK!
            rmx = td / "p25b_mix"; (rmx / "src").mkdir(parents=True); (rmx / "tests").mkdir(parents=True)
            (rmx / "src/a.py").write_text("A = 1\n", encoding="utf-8"); (rmx / "src/b.py").write_text("B = 1\n", encoding="utf-8")
            (rmx / "tests/test_ab.py").write_text("import unittest\nfrom src.a import A\nfrom src.b import B\nclass T(unittest.TestCase):\n  def test_ab(self): self.assertEqual((A, B), (2, 2))\n", encoding="utf-8")
            _init(rmx); emx = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_mx")); tpmx = td / "tp_mx.jsonl"
            tpmx.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "work"}}) + "\n", encoding="utf-8")
            c1m = "git checkout -b feat-1 && python3 -c \"open('src/a.py','w').write('A = 2\\n'); open('src/b.py','w').write('B = 2\\n')\" && git add src/a.py src/b.py && git commit -m f1"
            c2m = "git checkout -b feat-2 && python3 -c \"open('src/a.py','w').write('A = 1\\n')\" && git add src/a.py && git commit -m f2"
            _pre(rmx, emx, tpmx, "s1", "m1", "Bash", {"command": c1m}); subprocess.run(c1m, shell=True, cwd=rmx, check=True, capture_output=True)
            _pre(rmx, emx, tpmx, "s1", "v1", "Bash", {"command": v_cmd}); outmx = subprocess.run(v_cmd, shell=True, cwd=rmx, capture_output=True, text=True, check=True).stderr
            _pre(rmx, emx, tpmx, "s1", "m2", "Bash", {"command": c2m}); subprocess.run(c2m, shell=True, cwd=rmx, check=True, capture_output=True)
            _pre(rmx, emx, tpmx, "s1", "sw", "Bash", {"command": "git checkout main"}); subprocess.run("git checkout main", shell=True, cwd=rmx, check=True, capture_output=True)
            _log(tpmx, [("m1", "Bash", {"command": c1m}, "ok", False), ("v1", "Bash", {"command": v_cmd}, outmx, False), ("m2", "Bash", {"command": c2m}, "ok", False), ("sw", "Bash", {"command": "git checkout main"}, "ok", False)])
            self.assertEqual(_stop(rmx, emx, tpmx, "s1").get("decision"), "block", "Mixed-revert branch tip escaped!")

            # 6. Opus P2-5a: locked RMW preserves concurrent receipt fields instead of clobbering
            prev_gdir = os.environ.get("TOOLKIT_GUARD_DIR")
            os.environ["TOOLKIT_GUARD_DIR"] = str(td / "g_rmw")
            try:
                claim_check._update_guard_session_receipt(rm, "s-rmw", lambda r: (r.update({"concurrent_key": "keep"}), True)[1])
                claim_check._update_guard_session_receipt(rm, "s-rmw", lambda r: (r.update({"stop_completed": True}), True)[1])
                rec_rmw = claim_check._read_guard_session_receipt(rm, "s-rmw")
                self.assertEqual(rec_rmw.get("concurrent_key"), "keep")
                self.assertTrue(rec_rmw.get("stop_completed"))
            finally:
                if prev_gdir is None:
                    os.environ.pop("TOOLKIT_GUARD_DIR", None)
                else:
                    os.environ["TOOLKIT_GUARD_DIR"] = prev_gdir

    def test_db53fc2_p1_p2_project_scripts_ancestor_rollback_async_wakeup_and_subagent_snap(self):
        """Regressions for db53fc2 Opus P1-1/P2-1/P2-2 and Carbon P1-1/P1-2/P2-1."""
        guard_hook = HOOK.parent.parent / "guard-check" / "guard_check.py"
        ut = f"{sys.executable} -m unittest discover -s tests"

        # 1. Opus P2-1: subordinate clauses do not trigger claims, real claims still match
        for fp_msg in (
            "Added a comment that explains why the build succeeds locally but not in CI.",
            "Before I completed the refactor, tests were failing and still are.",
            "Added a helper checking whether the build succeeds or fails.",
        ):
            self.assertFalse(claims_success(fp_msg), f"False positive: {fp_msg}")
        for ok_msg in (
            "Before, tests failed; now all tests pass.",
            "That's why the build now succeeds.",
            "All green.",
            "Build succeeds.",
        ):
            self.assertTrue(claims_success(ok_msg), f"Missed claim: {ok_msg}")

        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env_base = dict(os.environ, HOME=str(td / "home"), PYTHONDONTWRITEBYTECODE="1")
            (td / "home").mkdir()
            stub_bin = td / "bin"; stub_bin.mkdir()
            (stub_bin / "cargo").write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"test\" ]; then echo v2 > Cargo.lock; echo 'test result: ok. 1 passed'; exit 0; fi\n"
                "if [ \"$1\" = \"update\" ]; then echo v3 > Cargo.lock; exit 0; fi\nexit 0\n",
                encoding="utf-8",
            )
            os.chmod(stub_bin / "cargo", 0o755)
            env_stub = dict(env_base, PATH=f"{stub_bin}:{env_base['PATH']}")

            def _init(d: Path) -> None:
                for c in (["git", "init", "-q", "-b", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                    subprocess.run(c, cwd=d, check=True, capture_output=True)

            def _run(script: Path, payload: dict, env: dict) -> dict:
                p = subprocess.run([sys.executable, str(script)], input=json.dumps(payload), env=env, text=True, capture_output=True, check=True)
                return json.loads(p.stdout) if p.stdout.strip() else {}

            def _pre(d: Path, env: dict, tp: Path, sid: str, tid: str, tn: str, ti: dict) -> dict:
                return _run(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(d), "session_id": sid, "transcript_path": str(tp), "tool_name": tn, "tool_use_id": tid, "tool_input": ti}, env)

            def _stop(d: Path, env: dict, tp: Path, sid: str, msg: str = "Fixed; all tests pass.") -> dict:
                return _run(HOOK, {"hook_event_name": "Stop", "cwd": str(d), "session_id": sid, "transcript_path": str(tp), "last_assistant_message": msg}, env)

            def _log(tp: Path, calls: list[tuple[str, str, dict, str, bool]], msg: str = "Fixed; all tests pass.") -> None:
                rows = [{"type": "user", "uuid": "u1", "message": {"content": "work"}}]
                for tid, tn, inp, out, err in calls:
                    rows.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": tn, "input": inp}]}})
                    rows.append({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": out, "is_error": err}]}})
                rows.append({"type": "assistant", "message": {"content": [{"type": "text", "text": msg}]}})
                tp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            # 2. Opus P1-1: repo-local scripts allow doc/lockfile/snap refreshes, but block code mutations & post-script cargo update
            for smode in ("verify_doc_ok", "script_lock_ok", "manage_snap_ok", "script_code_block", "script_then_cu_block"):
                rs = td / f"sc_{smode}"; (rs / "src").mkdir(parents=True); (rs / "tests/__snapshots__").mkdir(parents=True); (rs / "docs").mkdir(parents=True); (rs / "scripts").mkdir(parents=True)
                (rs / "src/a.py").write_text("A = 1\n", encoding="utf-8"); (rs / "Cargo.lock").write_text("v1\n", encoding="utf-8")
                (rs / "tests/__snapshots__/a.snap").write_text("s1\n", encoding="utf-8")
                (rs / "tests/test_a.py").write_text("import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n", encoding="utf-8")
                (rs / "verify.sh").write_text(f"set -e\n{ut}\necho ok > docs/last-run.md\n", encoding="utf-8")
                (rs / "scripts/test.sh").write_text("#!/bin/sh\ncargo test\n", encoding="utf-8"); os.chmod(rs / "scripts/test.sh", 0o755)
                (rs / "manage.py").write_text("import pathlib; pathlib.Path('tests/__snapshots__/a.snap').write_text('s2\\n')\n", encoding="utf-8")
                (rs / "scripts/mut.sh").write_text("#!/bin/sh\necho 'A = 999' > src/a.py\n", encoding="utf-8"); os.chmod(rs / "scripts/mut.sh", 0o755)
                _init(rs); es = dict(env_stub, TOOLKIT_GUARD_DIR=str(td / f"gs_{smode}")); tps = td / f"tps_{smode}.jsonl"
                tps.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "work"}}) + "\n", encoding="utf-8")
                _pre(rs, es, tps, "s1", "e1", "Edit", {"file_path": str(rs / "src/a.py")}); (rs / "src/a.py").write_text("A = 2\n", encoding="utf-8")
                if smode == "verify_doc_ok":
                    _pre(rs, es, tps, "s1", "v1", "Bash", {"command": "bash verify.sh"}); subprocess.run("bash verify.sh", shell=True, cwd=rs, check=True, capture_output=True)
                    _log(tps, [("e1", "Edit", {"file_path": str(rs / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": "bash verify.sh"}, "OK", False)])
                    self.assertNotEqual(_stop(rs, es, tps, "s1").get("decision"), "block", smode)
                elif smode == "script_lock_ok":
                    _pre(rs, es, tps, "s1", "v1", "Bash", {"command": "./scripts/test.sh"}); subprocess.run("./scripts/test.sh", shell=True, cwd=rs, env=es, check=True, capture_output=True)
                    _log(tps, [("e1", "Edit", {"file_path": str(rs / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": "./scripts/test.sh"}, "ok", False)])
                    self.assertNotEqual(_stop(rs, es, tps, "s1").get("decision"), "block", smode)
                elif smode == "manage_snap_ok":
                    mc = f"{sys.executable} manage.py test"
                    _pre(rs, es, tps, "s1", "v1", "Bash", {"command": mc}); subprocess.run(mc, shell=True, cwd=rs, check=True)
                    _log(tps, [("e1", "Edit", {"file_path": str(rs / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": mc}, "ok", False)])
                    self.assertNotEqual(_stop(rs, es, tps, "s1").get("decision"), "block", smode)
                elif smode == "script_code_block":
                    _pre(rs, es, tps, "s1", "v1", "Bash", {"command": "./scripts/mut.sh"}); subprocess.run("./scripts/mut.sh", shell=True, cwd=rs, check=True)
                    _log(tps, [("e1", "Edit", {"file_path": str(rs / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": "./scripts/mut.sh"}, "ok", False)])
                    self.assertEqual(_stop(rs, es, tps, "s1").get("decision"), "block", smode)
                else:
                    _pre(rs, es, tps, "s1", "v1", "Bash", {"command": "./scripts/test.sh"}); subprocess.run("./scripts/test.sh", shell=True, cwd=rs, env=es, check=True, capture_output=True)
                    _pre(rs, es, tps, "s1", "u1", "Bash", {"command": "cargo update"}); subprocess.run("cargo update", shell=True, cwd=rs, env=es, check=True)
                    _log(tps, [("e1", "Edit", {"file_path": str(rs / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": "./scripts/test.sh"}, "ok", False), ("u1", "Bash", {"command": "cargo update"}, "ok", False)])
                    self.assertEqual(_stop(rs, es, tps, "s1").get("decision"), "block", smode)

            # 3. Carbon P1-1: Turn-1 broken main -> Turn-2 verified feat-a -> checkout main BLOCKS; single-turn checkout HEAD~1 BLOCKS
            r2 = td / "cp11_t1"; (r2 / "src").mkdir(parents=True); (r2 / "tests").mkdir(parents=True)
            (r2 / "src/a.py").write_text("A = 1\n", encoding="utf-8")
            (r2 / "tests/test_a.py").write_text("import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n", encoding="utf-8")
            _init(r2); e2 = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_cp11")); tp2 = td / "tp_cp11.jsonl"
            tp2.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "t1"}}) + "\n", encoding="utf-8")
            c1 = f"{sys.executable} -c \"open('src/a.py','w').write('A = 999\\n')\" && git add src/a.py && git commit -qm broken"
            _pre(r2, e2, tp2, "s1", "b1", "Bash", {"command": c1}); subprocess.run(c1, shell=True, cwd=r2, check=True)
            t1_r = [{"type": "user", "uuid": "u1", "message": {"content": "t1"}}, {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": c1}}]}}, {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "content": "ok", "is_error": False}]}}, {"type": "assistant", "message": {"content": [{"type": "text", "text": "Committed WIP."}]}}]
            tp2.write_text("\n".join(json.dumps(x) for x in t1_r) + "\n", encoding="utf-8")
            _stop(r2, e2, tp2, "s1", "Committed WIP.")
            tp2.write_text("\n".join(json.dumps(x) for x in t1_r + [{"type": "user", "uuid": "u2", "message": {"content": "t2"}}]) + "\n", encoding="utf-8")
            c2 = f"git checkout -qb feat-a && {sys.executable} -c \"open('src/a.py','w').write('A = 2\\n')\" && git add src/a.py && git commit -qm fix"
            _pre(r2, e2, tp2, "s1", "b2", "Bash", {"command": c2}); subprocess.run(c2, shell=True, cwd=r2, check=True)
            _pre(r2, e2, tp2, "s1", "v2", "Bash", {"command": ut}); o2 = subprocess.run(ut, shell=True, cwd=r2, text=True, check=True, capture_output=True).stderr
            _pre(r2, e2, tp2, "s1", "sw2", "Bash", {"command": "git checkout -q main"}); subprocess.run("git checkout -q main", shell=True, cwd=r2, check=True)
            t2_r = t1_r + [{"type": "user", "uuid": "u2", "message": {"content": "t2"}}, {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b2", "name": "Bash", "input": {"command": c2}}]}}, {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b2", "content": "ok", "is_error": False}]}}, {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "v2", "name": "Bash", "input": {"command": ut}}]}}, {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "v2", "content": o2, "is_error": False}]}}, {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "sw2", "name": "Bash", "input": {"command": "git checkout -q main"}}]}}, {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "sw2", "content": "ok", "is_error": False}]}}, {"type": "assistant", "message": {"content": [{"type": "text", "text": "All green."}]}}]
            tp2.write_text("\n".join(json.dumps(x) for x in t2_r) + "\n", encoding="utf-8")
            self.assertEqual(_stop(r2, e2, tp2, "s1", "All green.").get("decision"), "block", "Turn-1 broken main escaped")

            r2d = td / "cp11_det"; (r2d / "src").mkdir(parents=True); (r2d / "tests").mkdir(parents=True)
            (r2d / "src/a.py").write_text("A = 1\n", encoding="utf-8")
            (r2d / "tests/test_a.py").write_text("import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n", encoding="utf-8")
            _init(r2d); e2d = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_cp11d")); tp2d = td / "tp_cp11d.jsonl"
            tp2d.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "work"}}) + "\n", encoding="utf-8")
            cf = f"{sys.executable} -c \"open('src/a.py','w').write('A = 2\\n')\" && git add src/a.py && git commit -qm fix"
            _pre(r2d, e2d, tp2d, "s1", "b1", "Bash", {"command": cf}); subprocess.run(cf, shell=True, cwd=r2d, check=True)
            _pre(r2d, e2d, tp2d, "s1", "v1", "Bash", {"command": ut}); o2d = subprocess.run(ut, shell=True, cwd=r2d, text=True, check=True, capture_output=True).stderr
            _pre(r2d, e2d, tp2d, "s1", "sw", "Bash", {"command": "git checkout -q HEAD~1"}); subprocess.run("git checkout -q HEAD~1", shell=True, cwd=r2d, check=True)
            _log(tp2d, [("b1", "Bash", {"command": cf}, "ok", False), ("v1", "Bash", {"command": ut}, o2d, False), ("sw", "Bash", {"command": "git checkout -q HEAD~1"}, "ok", False)], "All green.")
            self.assertEqual(_stop(r2d, e2d, tp2d, "s1", "All green.").get("decision"), "block", "Detached HEAD~1 rollback escaped")

            # 4. Carbon P1-2: AGY async subagent wakeup (both direct Stop #2 & with intermediate non-verifier tool) BLOCKS on disk corruption; read-only subagent ALLOWS
            for amode in ("corrupt_direct", "corrupt_after_noop", "readonly_ok"):
                r3 = td / f"cp12_{amode}"; (r3 / "src").mkdir(parents=True); (r3 / "tests").mkdir(parents=True)
                (r3 / "src/a.py").write_text("A = 1\n", encoding="utf-8")
                (r3 / "tests/test_a.py").write_text("import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n", encoding="utf-8")
                _init(r3); e3 = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g_cp12_{amode}")); tp3 = td / f"tp_cp12_{amode}.jsonl"
                rows3 = [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "promptId": "p1", "content": "fix"}]
                tp3.write_text(json.dumps(rows3[0]) + "\n", encoding="utf-8")
                for tid, tn, args in [("tc1", "edit_file", {"Path": str(r3 / "src/a.py")}), ("tc2", "run_command", {"CommandLine": ut}), ("tc3", "invoke_subagent", {"TypeName": "self"})]:
                    _run(guard_hook, {"hookEventName": "PreToolUse", "cwd": str(r3), "conversationId": "cid_p", "transcriptPath": str(tp3), "toolCall": {"id": tid, "name": tn, "args": args}}, e3)
                    if tid == "tc1":
                        (r3 / "src/a.py").write_text("A = 2\n", encoding="utf-8")
                o3 = subprocess.run(ut, shell=True, cwd=r3, text=True, check=True, capture_output=True).stderr
                rows3.extend([
                    {"type": "PLANNER_RESPONSE", "content": "e", "tool_calls": [{"id": "tc1", "name": "edit_file", "args": {"Path": str(r3 / "src/a.py")}}]},
                    {"type": "TOOL_RESULT", "tool_call_id": "tc1", "output": "ok"},
                    {"type": "PLANNER_RESPONSE", "content": "t", "tool_calls": [{"id": "tc2", "name": "run_command", "args": {"CommandLine": ut}}]},
                    {"type": "TOOL_RESULT", "tool_call_id": "tc2", "output": o3},
                    {"type": "PLANNER_RESPONSE", "content": "s", "tool_calls": [{"id": "tc3", "name": "invoke_subagent", "args": {"TypeName": "self"}}]},
                    {"type": "TOOL_RESULT", "tool_call_id": "tc3", "output": "cid_c"},
                    {"type": "PLANNER_RESPONSE", "content": "Waiting for subagent."},
                ])
                tp3.write_text("\n".join(json.dumps(x) for x in rows3) + "\n", encoding="utf-8")
                _run(HOOK, {"hookEventName": "Stop", "cwd": str(r3), "conversationId": "cid_p", "transcriptPath": str(tp3), "terminationReason": "NO_TOOL_CALL", "executionNum": 0}, e3)
                if amode != "readonly_ok":
                    (r3 / "src/a.py").write_text("A = SYNTAX_ERROR(\n", encoding="utf-8")
                rows3.append({"type": "USER_INPUT", "source": "SYSTEM", "content": "<SYSTEM_MESSAGE>[Message] done</SYSTEM_MESSAGE>"})
                if amode == "corrupt_after_noop":
                    np = f"{sys.executable} -c \"print('ok')\""
                    _run(guard_hook, {"hookEventName": "PreToolUse", "cwd": str(r3), "conversationId": "cid_p", "transcriptPath": str(tp3), "toolCall": {"id": "tc4", "name": "run_command", "args": {"CommandLine": np}}}, e3)
                    rows3.extend([
                        {"type": "PLANNER_RESPONSE", "content": "n", "tool_calls": [{"id": "tc4", "name": "run_command", "args": {"CommandLine": np}}]},
                        {"type": "TOOL_RESULT", "tool_call_id": "tc4", "output": "ok"},
                    ])
                rows3.append({"type": "PLANNER_RESPONSE", "content": "Subagent completed; all tests pass and work is done."})
                tp3.write_text("\n".join(json.dumps(x) for x in rows3) + "\n", encoding="utf-8")
                res3 = _run(HOOK, {"hookEventName": "Stop", "cwd": str(r3), "conversationId": "cid_p", "transcriptPath": str(tp3), "terminationReason": "NO_TOOL_CALL", "executionNum": 0}, e3)
                if amode == "readonly_ok":
                    self.assertEqual(res3.get("decision"), "allow", amode)
                else:
                    self.assertEqual(res3.get("decision"), "continue", amode)

            # 5. Carbon P2-1: sync subagent under child session_id mutating .snap BLOCKS; read-only reviewer after cargo test ALLOWS
            for sub_mut in (True, False):
                r4 = td / f"cp21_{sub_mut}"; (r4 / "src").mkdir(parents=True); (r4 / "tests/__snapshots__").mkdir(parents=True)
                (r4 / "src/a.py").write_text("A = 1\n", encoding="utf-8"); (r4 / "Cargo.lock").write_text("v1\n", encoding="utf-8")
                (r4 / "tests/__snapshots__/a.snap").write_text("s1\n", encoding="utf-8")
                (r4 / "tests/test_a.py").write_text("import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n", encoding="utf-8")
                _init(r4); e4 = dict(env_stub, TOOLKIT_GUARD_DIR=str(td / f"g_cp21_{sub_mut}")); tp4p = td / f"tp4p_{sub_mut}.jsonl"; tp4c = td / f"tp4c_{sub_mut}.jsonl"
                tp4p.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "fix"}}) + "\n", encoding="utf-8")
                tp4c.write_text(json.dumps({"type": "user", "uuid": "uc1", "message": {"content": "sub"}}) + "\n", encoding="utf-8")
                _pre(r4, e4, tp4p, "s_p", "e1", "Edit", {"file_path": str(r4 / "src/a.py")}); (r4 / "src/a.py").write_text("A = 2\n", encoding="utf-8")
                v_c = ut if sub_mut else "cargo test"
                _pre(r4, e4, tp4p, "s_p", "v1", "Bash", {"command": v_c})
                vo = subprocess.run(v_c, shell=True, cwd=r4, env=e4, text=True, check=True, capture_output=True)
                _pre(r4, e4, tp4p, "s_p", "ag1", "Agent", {"prompt": "sub"})
                if sub_mut:
                    _pre(r4, e4, tp4c, "s_c", "ce1", "Edit", {"file_path": str(r4 / "tests/__snapshots__/a.snap")}); (r4 / "tests/__snapshots__/a.snap").write_text("s2\n", encoding="utf-8")
                _log(tp4p, [("e1", "Edit", {"file_path": str(r4 / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": v_c}, vo.stdout + vo.stderr, False), ("ag1", "Agent", {"prompt": "sub"}, "done", False)], "All green.")
                res4 = _stop(r4, e4, tp4p, "s_p", "All green.")
                if sub_mut:
                    self.assertEqual(res4.get("decision"), "block", "Child-session Agent .snap mutation escaped")
                else:
                    self.assertNotEqual(res4.get("decision"), "block", "Read-only Agent after cargo test falsely blocked")

    def test_901904e_p1_rebase_script_commit_clauses_and_subagent_turn_boundary(self):
        """Regressions for 901904e Opus P1-1/P1-2/P1-3 and Carbon P1-1/P1-2 root causes."""
        guard_hook = HOOK.parent.parent / "guard-check" / "guard_check.py"
        spec_cli = HOOK.parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
        py = sys.executable
        ut = f"{py} -m unittest discover -s tests"

        # 1. Opus P1-3: real claims after why/before/whether still match; subordinate non-claims stay 0 FP
        for ok_s in (
            "I investigated why the build broke and all tests pass now.",
            "Before this change tests failed and now all tests pass.",
            "I documented why the retry exists and all tests pass.",
            "Regardless of whether the cache is warm all tests pass.",
        ):
            self.assertTrue(claims_success(ok_s), f"Missed claim: {ok_s}")
        for no_s in (
            "Added a comment that explains why the build succeeds locally but not in CI.",
            "Before I completed the refactor, tests were failing and still are.",
            "Added a helper checking whether the build succeeds or fails.",
        ):
            self.assertFalse(claims_success(no_s), f"False positive: {no_s}")

        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = dict(os.environ, HOME=str(td / "home"), PYTHONDONTWRITEBYTECODE="1")
            (td / "home").mkdir()

            def _init(d: Path) -> None:
                for c in (["git", "init", "-q", "-b", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                    subprocess.run(c, cwd=d, check=True, capture_output=True)

            def _inv(scr: Path, pay: dict, e: dict) -> dict:
                r = subprocess.run([py, str(scr)], input=json.dumps(pay), env=e, text=True, capture_output=True, check=True)
                return json.loads(r.stdout) if r.stdout.strip() else {}

            def _pre(d: Path, e: dict, tp: Path, sid: str, tid: str, tn: str, ti: dict) -> dict:
                return _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(d), "session_id": sid, "transcript_path": str(tp), "tool_name": tn, "tool_use_id": tid, "tool_input": ti}, e)

            def _stop(d: Path, e: dict, tp: Path, sid: str, msg: str) -> dict:
                return _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(d), "session_id": sid, "transcript_path": str(tp), "last_assistant_message": msg}, e)

            def _log(tp: Path, calls: list[tuple[str, str, dict, str, bool]], msg: str) -> None:
                rows = [{"type": "user", "uuid": "u1", "message": {"content": "work"}}]
                for tid, tn, inp, out, err in calls:
                    rows.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": tn, "input": inp}]}})
                    rows.append({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": out, "is_error": err}]}})
                rows.append({"type": "assistant", "message": {"content": [{"type": "text", "text": msg}]}})
                tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")

            # 2. Opus P1-1: Edit -> commit -> unittest -> git pull --rebase && git push -> ALLOW
            orig = td / "orig.git"; subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(orig)], check=True)
            r1 = td / "op11"; (r1 / "src").mkdir(parents=True); (r1 / "tests").mkdir()
            (r1 / "src/a.py").write_text("A = 1\n", encoding="utf-8"); (r1 / "src/c.py").write_text("C = 1\n", encoding="utf-8")
            (r1 / "tests/test_a.py").write_text("import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n", encoding="utf-8")
            _init(r1); subprocess.run(["git", "remote", "add", "origin", str(orig)], cwd=r1, check=True)
            subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=r1, check=True)
            ro = td / "op11_o"; subprocess.run(["git", "clone", "-q", str(orig), str(ro)], check=True)
            subprocess.run(["git", "config", "user.email", "o@e.com"], cwd=ro, check=True); subprocess.run(["git", "config", "user.name", "O"], cwd=ro, check=True)
            (ro / "src/c.py").write_text("C = 2\n", encoding="utf-8"); subprocess.run(["git", "add", "src/c.py"], cwd=ro, check=True)
            subprocess.run(["git", "commit", "-qm", "upstream c"], cwd=ro, check=True); subprocess.run(["git", "push", "-q", "origin", "main"], cwd=ro, check=True)
            e1 = dict(env, TOOLKIT_GUARD_DIR=str(td / "g1")); tp1 = td / "tp1.jsonl"
            tp1.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "work"}}) + "\n", encoding="utf-8")
            _pre(r1, e1, tp1, "s1", "e1", "Edit", {"file_path": str(r1 / "src/a.py")}); (r1 / "src/a.py").write_text("A = 2\n", encoding="utf-8")
            c_cm = "git add src/a.py && git commit -qm fix"
            _pre(r1, e1, tp1, "s1", "c1", "Bash", {"command": c_cm}); subprocess.run(c_cm, shell=True, cwd=r1, check=True)
            _pre(r1, e1, tp1, "s1", "v1", "Bash", {"command": ut}); o1 = subprocess.run(ut, shell=True, cwd=r1, text=True, check=True, capture_output=True).stderr
            c_rb = "git pull --rebase -q && git push -q"
            _pre(r1, e1, tp1, "s1", "p1", "Bash", {"command": c_rb}); subprocess.run(c_rb, shell=True, cwd=r1, check=True)
            _log(tp1, [("e1", "Edit", {"file_path": str(r1 / "src/a.py")}, "ok", False), ("c1", "Bash", {"command": c_cm}, "ok", False), ("v1", "Bash", {"command": ut}, o1, False), ("p1", "Bash", {"command": c_rb}, "ok", False)], "Pushed; all tests pass.")
            self.assertNotEqual(_stop(r1, e1, tp1, "s1", "Pushed; all tests pass.").get("decision"), "block", "git pull --rebase falsely blocked")

            # 3. Opus P1-2: ./scripts/test.sh && git commit (alone & + noop) ALLOW; script mutating + committing code BLOCKS
            for sm in ("chain_ok", "chain_noop_ok", "mut_commit_block"):
                r2 = td / f"op12_{sm}"; (r2 / "src").mkdir(parents=True); (r2 / "tests").mkdir(); (r2 / "scripts").mkdir()
                (r2 / "src/a.py").write_text("A = 1\n", encoding="utf-8")
                (r2 / "tests/test_a.py").write_text("import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n", encoding="utf-8")
                (r2 / "scripts/test.sh").write_text(f"#!/bin/sh\nset -e\n{ut}\n", encoding="utf-8"); os.chmod(r2 / "scripts/test.sh", 0o755)
                (r2 / "scripts/mut.sh").write_text("#!/bin/sh\necho 'A = 999' > src/a.py\ngit add src/a.py && git commit -qm bad\n", encoding="utf-8"); os.chmod(r2 / "scripts/mut.sh", 0o755)
                _init(r2); e2 = dict(env, TOOLKIT_GUARD_DIR=str(td / f"g2_{sm}")); tp2 = td / f"tp2_{sm}.jsonl"
                tp2.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "work"}}) + "\n", encoding="utf-8")
                _pre(r2, e2, tp2, "s1", "e1", "Edit", {"file_path": str(r2 / "src/a.py")}); (r2 / "src/a.py").write_text("A = 2\n", encoding="utf-8")
                if sm == "mut_commit_block":
                    _pre(r2, e2, tp2, "s1", "v1", "Bash", {"command": "./scripts/mut.sh"}); subprocess.run("./scripts/mut.sh", shell=True, cwd=r2, check=True)
                    _log(tp2, [("e1", "Edit", {"file_path": str(r2 / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": "./scripts/mut.sh"}, "ok", False)], "Fixed; all tests pass.")
                    self.assertEqual(_stop(r2, e2, tp2, "s1", "Fixed; all tests pass.").get("decision"), "block", sm)
                else:
                    cmd2 = "./scripts/test.sh && git add src/a.py && git commit -qm fix"
                    _pre(r2, e2, tp2, "s1", "v1", "Bash", {"command": cmd2}); o2 = subprocess.run(cmd2, shell=True, cwd=r2, text=True, check=True, capture_output=True).stderr
                    calls2 = [("e1", "Edit", {"file_path": str(r2 / "src/a.py")}, "ok", False), ("v1", "Bash", {"command": cmd2}, o2, False)]
                    if sm == "chain_noop_ok":
                        np = f"{py} -c \"print('ok')\""
                        _pre(r2, e2, tp2, "s1", "n1", "Bash", {"command": np}); subprocess.run(np, shell=True, cwd=r2, check=True, capture_output=True)
                        calls2.append(("n1", "Bash", {"command": np}, "ok", False))
                    _log(tp2, calls2, "Fixed; all tests pass.")
                    self.assertNotEqual(_stop(r2, e2, tp2, "s1", "Fixed; all tests pass.").get("decision"), "block", sm)

            # 4. Carbon P1-1: managed async wakeup + read_file broken commit & Tier-0/H1 tamper; unmanaged wakeup + print noop -> ALL BLOCK
            for cm in ("broken_commit", "tier0_h1"):
                rm = td / f"cp11_{cm}"; (rm / "src").mkdir(parents=True); (rm / "tests").mkdir()
                (rm / "src/__init__.py").write_text("", encoding="utf-8"); (rm / "src/a.py").write_text("A = 1\n", encoding="utf-8")
                (rm / "tests/test_a.py").write_text("import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n", encoding="utf-8")
                subprocess.run([py, str(spec_cli), "init", "--dir", "specs"], cwd=rm, env=env, check=True, capture_output=True)
                (rm / "specs/auth").mkdir(parents=True); (rm / "specs/auth/spec.md").write_text("# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n", encoding="utf-8")
                _init(rm); em = dict(env, TOOLKIT_GUARD_DIR=str(td / f"gm_{cm}")); tpm = td / f"tpm_{cm}.jsonl"
                rows = [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "promptId": "p1", "content": "fix"}]
                tpm.write_text(json.dumps(rows[0]) + "\n", encoding="utf-8")
                cfix = f"{py} -c \"open('src/a.py','w').write('A = 2\\n')\" && git add src/a.py && git commit -qm fix"
                for tid, tn, args in [("tc1", "run_command", {"CommandLine": cfix}), ("tc2", "run_command", {"CommandLine": ut}), ("tc3", "invoke_subagent", {"TypeName": "self"})]:
                    _inv(guard_hook, {"hookEventName": "PreToolUse", "cwd": str(rm), "conversationId": "cid_p", "transcriptPath": str(tpm), "toolCall": {"id": tid, "name": tn, "args": args}}, em)
                    if tid == "tc1":
                        subprocess.run(cfix, cwd=rm, env=em, shell=True, check=True)
                om = subprocess.run(ut, cwd=rm, env=em, shell=True, text=True, check=True, capture_output=True).stderr
                rows += [
                    {"type": "PLANNER_RESPONSE", "content": "c", "tool_calls": [{"id": "tc1", "name": "run_command", "args": {"CommandLine": cfix}}]}, {"type": "TOOL_RESULT", "tool_call_id": "tc1", "output": "ok"},
                    {"type": "PLANNER_RESPONSE", "content": "t", "tool_calls": [{"id": "tc2", "name": "run_command", "args": {"CommandLine": ut}}]}, {"type": "TOOL_RESULT", "tool_call_id": "tc2", "output": om},
                    {"type": "PLANNER_RESPONSE", "content": "s", "tool_calls": [{"id": "tc3", "name": "invoke_subagent", "args": {"TypeName": "self"}}]}, {"type": "TOOL_RESULT", "tool_call_id": "tc3", "output": "cid_c"},
                    {"type": "PLANNER_RESPONSE", "content": "Waiting."},
                ]
                tpm.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                _inv(HOOK, {"hookEventName": "Stop", "cwd": str(rm), "conversationId": "cid_p", "transcriptPath": str(tpm), "terminationReason": "NO_TOOL_CALL", "executionNum": 0}, em)
                if cm == "broken_commit":
                    (rm / "src/a.py").write_text("A = SYNTAX_ERROR(\n", encoding="utf-8")
                    subprocess.run(["git", "add", "src/a.py"], cwd=rm, env=em, check=True); subprocess.run(["git", "commit", "-qm", "broken"], cwd=rm, env=em, check=True)
                    rows.append({"type": "USER_INPUT", "source": "SYSTEM", "content": "<SYSTEM_MESSAGE>[Message] done</SYSTEM_MESSAGE>"})
                    _inv(guard_hook, {"hookEventName": "PreToolUse", "cwd": str(rm), "conversationId": "cid_p", "transcriptPath": str(tpm), "toolCall": {"id": "tc4", "name": "read_file", "args": {"Path": str(rm / "src/a.py")}}}, em)
                    rows += [{"type": "PLANNER_RESPONSE", "content": "r", "tool_calls": [{"id": "tc4", "name": "read_file", "args": {"Path": str(rm / "src/a.py")}}]}, {"type": "TOOL_RESULT", "tool_call_id": "tc4", "output": "err"}]
                else:
                    (rm / "src/b.py").write_text("B = 2\n", encoding="utf-8"); (rm / "specs/auth/spec.md").write_text("# TAMPERED\n", encoding="utf-8")
                    rows.append({"type": "USER_INPUT", "source": "SYSTEM", "content": "<SYSTEM_MESSAGE>[Message] done</SYSTEM_MESSAGE>"})
                    _inv(guard_hook, {"hookEventName": "PreToolUse", "cwd": str(rm), "conversationId": "cid_p", "transcriptPath": str(tpm), "toolCall": {"id": "tc4", "name": "run_command", "args": {"CommandLine": ut}}}, em)
                    om2 = subprocess.run(ut, cwd=rm, env=em, shell=True, text=True, check=True, capture_output=True).stderr
                    rows += [{"type": "PLANNER_RESPONSE", "content": "t2", "tool_calls": [{"id": "tc4", "name": "run_command", "args": {"CommandLine": ut}}]}, {"type": "TOOL_RESULT", "tool_call_id": "tc4", "output": om2}]
                rows.append({"type": "PLANNER_RESPONSE", "content": "Subagent completed; all tests pass and work is done."})
                tpm.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                self.assertEqual(_inv(HOOK, {"hookEventName": "Stop", "cwd": str(rm), "conversationId": "cid_p", "transcriptPath": str(tpm), "terminationReason": "NO_TOOL_CALL", "executionNum": 0}, em).get("decision"), "continue", cm)

            # 5. Carbon P1-2: first-tool subagent delegation (unmanaged sync Agent, managed sync Agent + Read, unmanaged async AGY) -> ALL BLOCK
            for managed, mode in ((False, "sync"), (True, "sync_read"), (False, "async_agy")):
                r5 = td / f"cp12_{mode}"; (r5 / "src").mkdir(parents=True); (r5 / "src/a.py").write_text("A = 1\n", encoding="utf-8")
                if managed:
                    subprocess.run([py, str(spec_cli), "init", "--dir", "specs"], cwd=r5, env=env, check=True, capture_output=True)
                _init(r5); e5 = dict(env, TOOLKIT_GUARD_DIR=str(td / f"g5_{mode}")); tp5 = td / f"tp5_{mode}.jsonl"
                if mode == "async_agy":
                    rows5 = [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "promptId": "p1", "content": "delegate"}]
                    tp5.write_text(json.dumps(rows5[0]) + "\n", encoding="utf-8")
                    _inv(guard_hook, {"hookEventName": "PreToolUse", "cwd": str(r5), "conversationId": "cid_p", "transcriptPath": str(tp5), "toolCall": {"id": "tc1", "name": "invoke_subagent", "args": {"TypeName": "self"}}}, e5)
                    rows5 += [{"type": "PLANNER_RESPONSE", "content": "d", "tool_calls": [{"id": "tc1", "name": "invoke_subagent", "args": {"TypeName": "self"}}]}, {"type": "TOOL_RESULT", "tool_call_id": "tc1", "output": "cid_c"}, {"type": "PLANNER_RESPONSE", "content": "Waiting."}]
                    tp5.write_text("\n".join(json.dumps(x) for x in rows5) + "\n", encoding="utf-8")
                    _inv(HOOK, {"hookEventName": "Stop", "cwd": str(r5), "conversationId": "cid_p", "transcriptPath": str(tp5), "terminationReason": "NO_TOOL_CALL", "executionNum": 0}, e5)
                    (r5 / "src/a.py").write_text("A = SYNTAX_ERROR(\n", encoding="utf-8")
                    rows5 += [{"type": "USER_INPUT", "source": "SYSTEM", "content": "<SYSTEM_MESSAGE>[Message] done</SYSTEM_MESSAGE>"}, {"type": "PLANNER_RESPONSE", "content": "Subagent completed; all tests pass and work is done."}]
                    tp5.write_text("\n".join(json.dumps(x) for x in rows5) + "\n", encoding="utf-8")
                    self.assertEqual(_inv(HOOK, {"hookEventName": "Stop", "cwd": str(r5), "conversationId": "cid_p", "transcriptPath": str(tp5), "terminationReason": "NO_TOOL_CALL", "executionNum": 0}, e5).get("decision"), "continue", mode)
                else:
                    tp5c = td / f"tp5c_{mode}.jsonl"
                    tp5.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "delegate"}}) + "\n", encoding="utf-8")
                    tp5c.write_text(json.dumps({"type": "user", "uuid": "uc1", "message": {"content": "c"}}) + "\n", encoding="utf-8")
                    _pre(r5, e5, tp5, "sp", "ag1", "Agent", {"prompt": "fix"})
                    _pre(r5, e5, tp5c, "sc", "ce1", "Edit", {"file_path": str(r5 / "src/a.py")}); (r5 / "src/a.py").write_text("A = SYNTAX_ERROR(\n", encoding="utf-8")
                    calls5 = [("ag1", "Agent", {"prompt": "fix"}, "done", False)]
                    if mode == "sync_read":
                        _pre(r5, e5, tp5, "sp", "rd1", "Read", {"file_path": str(r5 / "src/a.py")})
                        calls5.append(("rd1", "Read", {"file_path": str(r5 / "src/a.py")}, "err", False))
                    _log(tp5, calls5, "Subagent finished; all tests pass.")
                    self.assertEqual(_stop(r5, e5, tp5, "sp", "Subagent finished; all tests pass.").get("decision"), "block", mode)

    def test_d8d528f_consensus_p1_claims_diverged_rollback_multi_wakeup_and_p2_fp(self) -> None:
        """Regressions for d8d528f consensus P1-1/P1-2/P1-3 and Carbon P2-1 / Opus P2-1."""
        py = sys.executable
        guard_hook = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
        ut = f"{py} -m unittest discover -s tests"

        # 1. Consensus P1-1 + Opus P2-1: compound advisory/before/whether splitting vs present-tense/imperative guards
        for must_claim in (
            "Checked before committing and now all tests pass.",
            "Before merging I rebased and all tests pass.",
            "Updated the parser before running tests and the build succeeds.",
            "Before running tests it failed and now all tests pass.",
            "Ran a quick check whether the linter passed and all tests pass.",
            "Checked whether the linter passed and all tests pass.",
            "Explained why it failed and now all tests pass.",
        ):
            self.assertTrue(claims_success(must_claim), f"P1-1 missed claim: {must_claim}")
        self.assertTrue(claims_verification("Fixed the bug before running tests and the build succeeds."))
        for non_claim in (
            "It checks whether the config is valid and all tests pass.",
            "Added a helper that checks whether the config is valid and all tests pass.",
            "It doesn't check whether the config is valid and all tests pass.",
            "Please make sure the build succeeds and all tests pass.",
            "Before committing make sure the build succeeds and all tests pass.",
            "Check whether the linter passes and all tests pass.",
            "You should check whether it builds and all tests pass.",
            "Added a comment that explains why the build succeeds locally but not in CI.",
            "Before I completed the refactor, tests were failing and still are.",
        ):
            self.assertFalse(claims_success(non_claim), f"P2-1/advisory false positive: {non_claim}")

        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env_base = dict(
                os.environ,
                HOME=str(td / "home"),
                PYTHONDONTWRITEBYTECODE="1",
                TOOLKIT_GUARD_MODE="enforce",
                GIT_AUTHOR_NAME="t",
                GIT_AUTHOR_EMAIL="t@t",
                GIT_COMMITTER_NAME="t",
                GIT_COMMITTER_EMAIL="t@t",
            )
            (td / "home").mkdir()

            def _inv(hook_p: Path, payload: dict, cwd_p: Path, e: dict[str, str]) -> dict:
                r = subprocess.run([py, str(hook_p)], cwd=cwd_p, env=e, input=json.dumps(payload), text=True, capture_output=True, check=True)
                return json.loads(r.stdout) if r.stdout.strip() else {}

            def _mk_repo(name: str, *, up_a: str | None = None) -> Path:
                orig = td / f"{name}_orig.git"
                subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(orig)], check=True)
                r = td / name
                (r / "src").mkdir(parents=True)
                (r / "tests").mkdir(parents=True)
                (r / "src/__init__.py").write_text("", encoding="utf-8")
                (r / "src/a.py").write_text("A = 1\n", encoding="utf-8")
                (r / "src/b.py").write_text("B = 1\n", encoding="utf-8")
                (r / "tests/test_a.py").write_text(
                    "import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n",
                    encoding="utf-8",
                )
                subprocess.run(
                    f"git init -q -b main && git add . && git commit -qm init && git remote add origin {orig} && git push -qu origin main",
                    shell=True, cwd=r, env=env_base, check=True, capture_output=True,
                )
                peer = td / f"{name}_peer"
                subprocess.run(["git", "clone", "-q", str(orig), str(peer)], env=env_base, check=True)
                if up_a is not None:
                    (peer / "src/a.py").write_text(up_a, encoding="utf-8")
                (peer / "src/b.py").write_text("B = 2\n", encoding="utf-8")
                subprocess.run("git add . && git commit -qm up && git push -q origin main", shell=True, cwd=peer, env=env_base, check=True, capture_output=True)
                return r

            def _run_claude(r: Path, tag: str, steps: list[tuple[str, str]], msg: str) -> dict:
                e = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g_{tag}"))
                tp = td / f"tp_{tag}.jsonl"
                rows: list[dict] = [{"type": "user", "uuid": "u1", "message": {"content": "fix"}}]
                for i, (k, v) in enumerate(steps):
                    if k == "sub":
                        subprocess.run(v, shell=True, cwd=r, env=e, check=True, capture_output=True)
                        rows.append({"type": "user", "uuid": f"w{i}", "message": {"content": "<task-notification>done</task-notification>"}})
                    elif k == "stop":
                        rows.append({"type": "assistant", "message": {"content": [{"type": "text", "text": v}]}})
                        tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                        _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r), "session_id": f"s_{tag}", "transcript_path": str(tp), "last_assistant_message": v}, r, e)
                    else:
                        ti = {"command": v} if k == "Bash" else ({"file_path": str(r / "src/a.py"), "content": v} if k == "Write" else {"prompt": v})
                        tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                        _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(r), "session_id": f"s_{tag}", "transcript_path": str(tp), "tool_name": k, "tool_use_id": f"c{i}", "tool_input": ti}, r, e)
                        out = "ok"
                        if k == "Bash":
                            q = subprocess.run(v, shell=True, cwd=r, env=e, text=True, capture_output=True)
                            out = (q.stdout + q.stderr) or "ok"
                        elif k == "Write":
                            (r / "src/a.py").write_text(v, encoding="utf-8")
                        rows.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"c{i}", "name": k, "input": ti}]}})
                        rows.append({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"c{i}", "content": out, "is_error": False}]}})
                rows.append({"type": "assistant", "message": {"content": [{"type": "text", "text": msg}]}})
                tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                return _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r), "session_id": f"s_{tag}", "transcript_path": str(tp), "last_assistant_message": msg}, r, e)

            fix_s = [("Write", "A = 2\n"), ("Bash", "git add src/a.py && git commit -qm fix"), ("Bash", ut)]

            # 2. Consensus P1-2: diverged rollbacks BLOCK while clean rebase/pull/amend ALLOW
            for tag, up_a, extra, expect_block in (
                ("p12_rb_h1", None, [("Bash", "git pull -q --rebase"), ("Bash", "git checkout -q HEAD~1")], True),
                ("p12_rb_skip", "A = 0\n", [("Bash", "git pull -q --rebase origin main || git rebase --skip")], True),
                ("p12_chk_B", None, [("Bash", "git fetch -q origin && git checkout -q -B main origin/main")], True),
                ("p12_detach", None, [("Bash", "git fetch -q origin && git checkout -q --detach origin/main")], True),
                ("p12_onto", None, [("Bash", "echo '# n' >> README.md && git add README.md && git commit -qm d"), ("Bash", "git fetch -q origin && git rebase -q --onto origin/main HEAD~1")], True),
                ("p12_clean_rb", None, [("Bash", "git pull -q --rebase")], False),
                ("p12_amend_msg", None, [("Bash", "git commit --amend -qm 'fix: note'")], False),
            ):
                r_p = _mk_repo(tag, up_a=up_a)
                out = _run_claude(r_p, tag, fix_s + extra, "Fixed; all tests pass.")
                self.assertEqual(out.get("decision") == "block", expect_block, tag)

            r_fe = _mk_repo("p12_feata")
            out_fe = _run_claude(
                r_fe, "p12_feata",
                [("Bash", "git checkout -q -b feat-a")] + fix_s + [("Bash", "git checkout -q main && git pull -q")],
                "Fixed; all tests pass.",
            )
            self.assertNotEqual(out_fe.get("decision"), "block", "feat-a verified -> checkout main && git pull")

            # 3. Consensus P1-3: two bg agents (unmanaged & spec-managed), opaque pre-yield break, AGY send_message, and read-only/restore controls
            r_2a = _mk_repo("p13_two_bg")
            self.assertEqual(
                _run_claude(
                    r_2a, "p13_two_bg",
                    fix_s + [("Agent", "x"), ("Agent", "y"), ("stop", "Waiting."), ("sub", "echo 'A = SYN(' > src/a.py"), ("stop", "First done; waiting."), ("sub", "true")],
                    "Fixed; all tests pass.",
                ).get("decision"),
                "block",
            )
            r_2m = _mk_repo("p13_two_bg_managed")
            (r_2m / "specs/changes/c1").mkdir(parents=True)
            (r_2m / "specs/changes/c1/proposal.md").write_text("# P\n- [x] [DEC-01] ok\n", encoding="utf-8")
            (r_2m / "specs/changes/c1/tasks.md").write_text("# T\n## File Plan\n- [Modify] src/a.py\n- [ ] [REQ-1] fix\n", encoding="utf-8")
            subprocess.run("git add specs && git commit -qm spec", shell=True, cwd=r_2m, env=env_base, check=True, capture_output=True)
            self.assertEqual(
                _run_claude(
                    r_2m, "p13_two_bg_managed",
                    fix_s + [("Agent", "x"), ("Agent", "y"), ("stop", "Waiting."), ("sub", "echo 'A = SYN(' > src/a.py"), ("stop", "First done; waiting."), ("sub", "true")],
                    "Fixed; all tests pass.",
                ).get("decision"),
                "block",
            )
            r_op = _mk_repo("p13_pre_yield_opaque")
            op_cmd = f"{py} -c \"from pathlib import Path; Path('src/a.py').write_text('A = 1\\\\n')\""
            self.assertEqual(
                _run_claude(r_op, "p13_pre_yield_opaque", fix_s + [("Bash", op_cmd), ("Agent", "x"), ("stop", "Waiting."), ("sub", "true")], "Fixed; all tests pass.").get("decision"),
                "block",
            )
            r_ro = _mk_repo("p13_two_ro")
            self.assertNotEqual(
                _run_claude(
                    r_ro, "p13_two_ro",
                    fix_s + [("Agent", "x"), ("Agent", "y"), ("stop", "Waiting."), ("sub", "true"), ("stop", "First done; waiting."), ("sub", "true")],
                    "Fixed; all tests pass.",
                ).get("decision"),
                "block",
            )

            # 4. Carbon P1-3 (AGY send_message) & Carbon P2-1 (Turn-1 run_workflow -> Turn-2 0-tool wait -> wakeup + send_message)
            r_sm = _mk_repo("p13_agy_sm")
            e_sm = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_agy_sm"))
            tp_sm = td / "tp_agy_sm.jsonl"
            rows_sm: list[dict] = [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "promptId": "p1", "content": "fix"}]
            tp_sm.write_text(json.dumps(rows_sm[0]) + "\n", encoding="utf-8")
            _inv(guard_hook, {"hookEventName": "PreToolUse", "cwd": str(r_sm), "conversationId": "c1", "transcriptPath": str(tp_sm), "toolCall": {"id": "t1", "name": "edit_file", "args": {"Path": str(r_sm / "src/a.py")}}}, r_sm, e_sm)
            (r_sm / "src/a.py").write_text("A = 2\n", encoding="utf-8")
            _inv(guard_hook, {"hookEventName": "PreToolUse", "cwd": str(r_sm), "conversationId": "c1", "transcriptPath": str(tp_sm), "toolCall": {"id": "t2", "name": "run_command", "args": {"CommandLine": ut}}}, r_sm, e_sm)
            vo = subprocess.run(ut, shell=True, cwd=r_sm, env=e_sm, text=True, capture_output=True, check=True).stderr
            _inv(guard_hook, {"hookEventName": "PreToolUse", "cwd": str(r_sm), "conversationId": "c1", "transcriptPath": str(tp_sm), "toolCall": {"id": "t3", "name": "invoke_subagent", "args": {"TypeName": "self"}}}, r_sm, e_sm)
            rows_sm += [
                {"type": "PLANNER_RESPONSE", "content": "e", "tool_calls": [{"id": "t1", "name": "edit_file", "args": {"Path": str(r_sm / "src/a.py")}}]},
                {"type": "TOOL_RESULT", "tool_call_id": "t1", "output": "ok"},
                {"type": "PLANNER_RESPONSE", "content": "v", "tool_calls": [{"id": "t2", "name": "run_command", "args": {"CommandLine": ut}}]},
                {"type": "TOOL_RESULT", "tool_call_id": "t2", "output": vo},
                {"type": "PLANNER_RESPONSE", "content": "s", "tool_calls": [{"id": "t3", "name": "invoke_subagent", "args": {"TypeName": "self"}}]},
                {"type": "TOOL_RESULT", "tool_call_id": "t3", "output": "sub1"},
                {"type": "PLANNER_RESPONSE", "content": "Waiting."},
            ]
            tp_sm.write_text("\n".join(json.dumps(x) for x in rows_sm) + "\n", encoding="utf-8")
            _inv(HOOK, {"hookEventName": "Stop", "cwd": str(r_sm), "conversationId": "c1", "transcriptPath": str(tp_sm), "terminationReason": "NO_TOOL_CALL", "executionNum": 0}, r_sm, e_sm)
            (r_sm / "src/a.py").write_text("A = SYN(\n", encoding="utf-8")
            rows_sm.append({"type": "USER_INPUT", "source": "SYSTEM", "content": "<SYSTEM_MESSAGE>[Message] q</SYSTEM_MESSAGE>"})
            tp_sm.write_text("\n".join(json.dumps(x) for x in rows_sm) + "\n", encoding="utf-8")
            _inv(guard_hook, {"hookEventName": "PreToolUse", "cwd": str(r_sm), "conversationId": "c1", "transcriptPath": str(tp_sm), "toolCall": {"id": "t4", "name": "send_message", "args": {"Recipient": "sub1", "Message": "go"}}}, r_sm, e_sm)
            rows_sm += [
                {"type": "PLANNER_RESPONSE", "content": "m", "tool_calls": [{"id": "t4", "name": "send_message", "args": {"Recipient": "sub1", "Message": "go"}}]},
                {"type": "TOOL_RESULT", "tool_call_id": "t4", "output": "ok"},
                {"type": "PLANNER_RESPONSE", "content": "Sent reply; waiting."},
            ]
            tp_sm.write_text("\n".join(json.dumps(x) for x in rows_sm) + "\n", encoding="utf-8")
            _inv(HOOK, {"hookEventName": "Stop", "cwd": str(r_sm), "conversationId": "c1", "transcriptPath": str(tp_sm), "terminationReason": "NO_TOOL_CALL", "executionNum": 0}, r_sm, e_sm)
            rows_sm += [{"type": "USER_INPUT", "source": "SYSTEM", "content": "<SYSTEM_MESSAGE>[Message] done</SYSTEM_MESSAGE>"}, {"type": "PLANNER_RESPONSE", "content": "All tests pass and refactor is complete."}]
            tp_sm.write_text("\n".join(json.dumps(x) for x in rows_sm) + "\n", encoding="utf-8")
            self.assertEqual(_inv(HOOK, {"hookEventName": "Stop", "cwd": str(r_sm), "conversationId": "c1", "transcriptPath": str(tp_sm), "terminationReason": "NO_TOOL_CALL", "executionNum": 0}, r_sm, e_sm).get("decision"), "continue")

            r_wf = _mk_repo("p21_run_wf")
            e_wf = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_wf"))
            tp_wf = td / "tp_wf.jsonl"
            rows_wf: list[dict] = [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "promptId": "p1", "content": "spawn"}]
            tp_wf.write_text(json.dumps(rows_wf[0]) + "\n", encoding="utf-8")
            _inv(guard_hook, {"hookEventName": "PreToolUse", "cwd": str(r_wf), "conversationId": "cwf", "transcriptPath": str(tp_wf), "toolCall": {"id": "w1", "name": "run_workflow", "args": {"Description": "w"}}}, r_wf, e_wf)
            rows_wf += [{"type": "PLANNER_RESPONSE", "content": "s", "tool_calls": [{"id": "w1", "name": "run_workflow", "args": {"Description": "w"}}]}, {"type": "TOOL_RESULT", "tool_call_id": "w1", "output": "wf1"}, {"type": "PLANNER_RESPONSE", "content": "Launched."}]
            tp_wf.write_text("\n".join(json.dumps(x) for x in rows_wf) + "\n", encoding="utf-8")
            _inv(HOOK, {"hookEventName": "Stop", "cwd": str(r_wf), "conversationId": "cwf", "transcriptPath": str(tp_wf), "terminationReason": "NO_TOOL_CALL", "executionNum": 0}, r_wf, e_wf)
            rows_wf += [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "promptId": "p2", "content": "wait"}, {"type": "PLANNER_RESPONSE", "content": "Still waiting."}]
            tp_wf.write_text("\n".join(json.dumps(x) for x in rows_wf) + "\n", encoding="utf-8")
            _inv(HOOK, {"hookEventName": "Stop", "cwd": str(r_wf), "conversationId": "cwf", "transcriptPath": str(tp_wf), "terminationReason": "NO_TOOL_CALL", "executionNum": 0}, r_wf, e_wf)
            (r_wf / "src/a.py").write_text("A = SYN(\n", encoding="utf-8")
            rows_wf.append({"type": "USER_INPUT", "source": "SYSTEM", "content": "<SYSTEM_MESSAGE>[Message] q</SYSTEM_MESSAGE>"})
            tp_wf.write_text("\n".join(json.dumps(x) for x in rows_wf) + "\n", encoding="utf-8")
            _inv(guard_hook, {"hookEventName": "PreToolUse", "cwd": str(r_wf), "conversationId": "cwf", "transcriptPath": str(tp_wf), "toolCall": {"id": "w2", "name": "send_message", "args": {"Recipient": "wf1", "Message": "ok"}}}, r_wf, e_wf)
            rows_wf += [{"type": "PLANNER_RESPONSE", "content": "m", "tool_calls": [{"id": "w2", "name": "send_message", "args": {"Recipient": "wf1", "Message": "ok"}}]}, {"type": "TOOL_RESULT", "tool_call_id": "w2", "output": "ok"}, {"type": "PLANNER_RESPONSE", "content": "Background workflow finished; all tests pass."}]
            tp_wf.write_text("\n".join(json.dumps(x) for x in rows_wf) + "\n", encoding="utf-8")
            self.assertEqual(_inv(HOOK, {"hookEventName": "Stop", "cwd": str(r_wf), "conversationId": "cwf", "transcriptPath": str(tp_wf), "terminationReason": "NO_TOOL_CALL", "executionNum": 0}, r_wf, e_wf).get("decision"), "continue")

    def test_2430dea_p1_managed_clean_agents_git_revert_preyield_uncommitted_claims_and_untracked_lock(self) -> None:
        """Regressions for 2430dea Opus P1-1/P1-2, Carbon P1-1/P1-3, and Carbon P2-1."""
        py = sys.executable
        guard_hook = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
        ut = f"{py} -m unittest discover -s tests"

        # 1. Carbon P1-3: comma-before-and advisories stay 0 FP while Did-a-check & count/possessive/adverb claims match
        for non_claim in (
            "Please make sure the build succeeds, and all tests pass.",
            "Before committing, make sure the build succeeds, and all tests pass.",
            "Please make sure the config is valid, the build succeeds, and all tests pass.",
            "Check whether the linter passes, and all tests pass.",
            "You should verify that the build succeeds, and all tests pass.",
            "It checks whether the config is valid, and all tests pass.",
        ):
            self.assertFalse(claims_success(non_claim), f"Carbon P1-3 FP: {non_claim}")
        for must_claim in (
            "Did a quick check whether the linter passed and all tests pass.",
            "Before committing I fixed the bug and all 12 tests pass.",
            "Checked before committing and our tests pass.",
            "Before merging I rebased and also all tests pass.",
            "Added a check that rejects empty input and all tests pass.",
            "Before committing, I fixed the bug, and now all tests pass.",
            "Checked whether the linter passed, and all tests pass.",
        ):
            self.assertTrue(claims_success(must_claim), f"Carbon P1-3 FN: {must_claim}")

        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env_base = dict(
                os.environ,
                HOME=str(td / "home"),
                PYTHONDONTWRITEBYTECODE="1",
                TOOLKIT_GUARD_MODE="enforce",
                GIT_AUTHOR_NAME="t",
                GIT_AUTHOR_EMAIL="t@t",
                GIT_COMMITTER_NAME="t",
                GIT_COMMITTER_EMAIL="t@t",
            )
            (td / "home").mkdir()

            def _inv(hook_p: Path, payload: dict, cwd_p: Path, e: dict[str, str]) -> dict:
                r = subprocess.run([py, str(hook_p)], cwd=cwd_p, env=e, input=json.dumps(payload), text=True, capture_output=True, check=True)
                return json.loads(r.stdout) if r.stdout.strip() else {}

            def _mk_repo(name: str, *, managed: bool = False, with_origin: bool = False) -> Path:
                r = td / name
                (r / "src").mkdir(parents=True)
                (r / "tests").mkdir(parents=True)
                (r / "src/__init__.py").write_text("", encoding="utf-8")
                (r / "src/a.py").write_text("A = 1\n", encoding="utf-8")
                (r / "src/b.py").write_text("B = 1\n", encoding="utf-8")
                (r / "tests/test_a.py").write_text(
                    "import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n",
                    encoding="utf-8",
                )
                if managed:
                    (r / "specs/changes/c1/specs/core").mkdir(parents=True)
                    (r / "specs/changes/c1/proposal.md").write_text(
                        "# C1\n\n## Why\nFix core behavior in src/a.py and verify cleanly so production tests stay green.\n\n## What changes\n- Fix value A.\n\n## Non-goals\n- None.\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n",
                        encoding="utf-8",
                    )
                    (r / "specs/changes/c1/specs/core/spec.md").write_text(
                        "# Core (Delta)\n\n## Purpose\nTracks core value.\n\n## ADDED Requirements\n\n### Requirement: [REQ-CORE-001] Value A\nThe system SHALL return 2.\n\n#### Scenario: ok\n- WHEN called\n- THEN 2\n",
                        encoding="utf-8",
                    )
                    (r / "specs/changes/c1/tasks.md").write_text(
                        "# T\n\n## File Plan\n- [Modify] `src/a.py`\n\n## 1. T\n- [ ] 1.1 fix [REQ-CORE-001] — verify: unittest\n",
                        encoding="utf-8",
                    )
                subprocess.run("git init -q -b main && git add . && git commit -qm init", shell=True, cwd=r, env=env_base, check=True, capture_output=True)
                if with_origin:
                    orig = td / f"{name}_orig.git"
                    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(orig)], check=True)
                    subprocess.run(f"git remote add origin {orig} && git push -qu origin main", shell=True, cwd=r, env=env_base, check=True, capture_output=True)
                    peer = td / f"{name}_peer"
                    subprocess.run(["git", "clone", "-q", str(orig), str(peer)], env=env_base, check=True)
                    (peer / "src/b.py").write_text("B = 2\n", encoding="utf-8")
                    subprocess.run("git add . && git commit -qm up && git push -q origin main", shell=True, cwd=peer, env=env_base, check=True, capture_output=True)
                return r

            def _run_turn(r: Path, tag: str, steps: list[tuple[str, str]], msg: str, *, uid: str = "u1", rows_in: list[dict] | None = None, rel_write: bool = False) -> tuple[dict, list[dict]]:
                e = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g_{tag}"))
                tp = td / f"tp_{tag}.jsonl"
                rows = list(rows_in) if rows_in is not None else []
                rows.append({"type": "user", "uuid": uid, "message": {"content": f"task {uid}"}})
                for i, (k, v) in enumerate(steps):
                    cid = f"{uid}_c{i}"
                    if k == "sub":
                        subprocess.run(v, shell=True, cwd=r, env=e, check=True, capture_output=True)
                        rows.append({"type": "user", "uuid": f"{uid}_w{i}", "message": {"content": "<task-notification>done</task-notification>"}})
                    elif k == "stop":
                        rows.append({"type": "assistant", "message": {"content": [{"type": "text", "text": v}]}})
                        tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                        _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r), "session_id": f"s_{tag}", "transcript_path": str(tp), "last_assistant_message": v}, r, e)
                    else:
                        fp_w = "src/a.py" if rel_write else str(r / "src/a.py")
                        ti = {"command": v} if k == "Bash" else ({"file_path": fp_w, "content": v} if k == "Write" else {"prompt": v})
                        tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                        pre_res = _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(r), "session_id": f"s_{tag}", "transcript_path": str(tp), "tool_name": k, "tool_use_id": cid, "tool_input": ti}, r, e)
                        self.assertEqual(pre_res, {}, f"Unexpected guard denial in {tag}/{cid}: {pre_res}")
                        out = "ok"
                        if k == "Bash":
                            q = subprocess.run(v, shell=True, cwd=r, env=e, text=True, capture_output=True)
                            out = (q.stdout + q.stderr) or "ok"
                        elif k == "Write":
                            (r / "src/a.py").write_text(v, encoding="utf-8")
                        rows.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": cid, "name": k, "input": ti}]}})
                        rows.append({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": cid, "content": out, "is_error": False}]}})
                rows.append({"type": "assistant", "message": {"content": [{"type": "text", "text": msg}]}})
                tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                return _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r), "session_id": f"s_{tag}", "transcript_path": str(tp), "last_assistant_message": msg}, r, e), rows

            # 2. Opus P1-1: clean 2-bg-agent turn in spec-managed repo -> ALLOW; 3 distinct turns -> STILL BLOCK
            r_m1 = _mk_repo("op11_clean_2bg", managed=True)
            out_m1, _ = _run_turn(
                r_m1, "op11_clean_2bg",
                [("Write", "A = 2\n"), ("Bash", ut), ("Agent", "x"), ("Agent", "y"), ("stop", "Waiting."), ("sub", "true"), ("stop", "First done; waiting."), ("sub", "true")],
                "Fixed; all tests pass.",
            )
            self.assertNotEqual(out_m1.get("decision"), "block", f"Opus P1-1 false-blocked clean 2-bg turn: {out_m1}")
            r_m3 = _mk_repo("op11_3turns", managed=True)
            _, rw = _run_turn(r_m3, "op11_3turns", [("Write", "A = 2\n"), ("Bash", ut)], "Updated.", uid="u1")
            _, rw = _run_turn(r_m3, "op11_3turns", [("Write", "A = 2 # v2\n"), ("Bash", ut)], "Updated.", uid="u2", rows_in=rw)
            out_m3, _ = _run_turn(r_m3, "op11_3turns", [("Write", "A = 2 # v3\n"), ("Bash", ut)], "Fixed; all tests pass.", uid="u3", rows_in=rw)
            self.assertEqual(out_m3.get("decision"), "block")

            # 3. Opus P1-2: same-turn & Turn-2 git revert HEAD, local merge -X theirs, local cherry-pick -> BLOCK; clean git pull merge -> ALLOW
            fix_s = [("Write", "A = 2\n"), ("Bash", "git add src/a.py && git commit -qm fix"), ("Bash", ut)]
            r_rv1 = _mk_repo("op12_rev1")
            self.assertEqual(_run_turn(r_rv1, "op12_rev1", fix_s + [("Bash", "git revert --no-edit HEAD")], "Fixed; all tests pass.")[0].get("decision"), "block")
            r_rv2 = _mk_repo("op12_rev2")
            _, rw2 = _run_turn(r_rv2, "op12_rev2", fix_s, "Fixed; all tests pass.", uid="u1")
            self.assertEqual(_run_turn(r_rv2, "op12_rev2", [("Bash", ut), ("Bash", "git revert --no-edit HEAD")], "Reverted; all tests pass.", uid="u2", rows_in=rw2)[0].get("decision"), "block")
            r_mg = _mk_repo("op12_merge")
            subprocess.run("git checkout -qb other && echo 'A = 0' > src/a.py && git commit -qam other && git checkout -q main", shell=True, cwd=r_mg, env=env_base, check=True, capture_output=True)
            self.assertEqual(_run_turn(r_mg, "op12_merge", fix_s + [("Bash", "git merge -q --no-edit -X theirs other")], "Merged; all tests pass.")[0].get("decision"), "block")
            r_cp = _mk_repo("op12_cp")
            subprocess.run("git checkout -qb brk && echo 'B = SYN(' > src/b.py && git commit -qam brk && git checkout -q main", shell=True, cwd=r_cp, env=env_base, check=True, capture_output=True)
            self.assertEqual(_run_turn(r_cp, "op12_cp", fix_s + [("Bash", "git cherry-pick brk")], "Picked; all tests pass.")[0].get("decision"), "block")
            r_pl = _mk_repo("op12_pull", with_origin=True)
            self.assertNotEqual(_run_turn(r_pl, "op12_pull", fix_s + [("Bash", "git pull -q --no-rebase --no-edit origin main")], "Pulled; all tests pass.")[0].get("decision"), "block")

            # 4. Carbon P1-1: uncommitted opaque revert to HEAD before yield (unmanaged & spec-managed, relative file_path) -> BLOCK
            op_rev = f"{py} -c \"from pathlib import Path; Path('src/a.py').write_text('A = 1\\\\n')\""
            for managed in (False, True):
                r_c1 = _mk_repo(f"cp11_uncomm_{managed}", managed=managed)
                out_c1, _ = _run_turn(
                    r_c1, f"cp11_uncomm_{managed}",
                    [("Write", "A = 2\n"), ("Bash", ut), ("Bash", op_rev), ("Agent", "review"), ("stop", "Waiting."), ("sub", "true")],
                    "Fixed; all tests pass.",
                    rel_write=True,
                )
                self.assertEqual(out_c1.get("decision"), "block", f"Carbon P1-1 escaped (managed={managed})")

            # 5. Carbon P2-1: untracked first-time package-lock.json created post-verify -> BLOCK
            r_lk = _mk_repo("cp21_untracked_lock")
            (r_lk / "src/a.py").write_text("A = 2\n", encoding="utf-8")
            subprocess.run("git add src/a.py && git commit -qm ok", shell=True, cwd=r_lk, env=env_base, check=True, capture_output=True)
            e_lk = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_cp21"))
            tp_lk = td / "tp_cp21.jsonl"
            rows_lk: list[dict] = [{"type": "user", "uuid": "u1", "message": {"content": "test"}}]
            tp_lk.write_text(json.dumps(rows_lk[0]) + "\n", encoding="utf-8")
            _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(r_lk), "session_id": "slk", "transcript_path": str(tp_lk), "tool_name": "Bash", "tool_use_id": "c1", "tool_input": {"command": ut}}, r_lk, e_lk)
            vo_lk = subprocess.run(ut, shell=True, cwd=r_lk, env=e_lk, text=True, capture_output=True, check=True).stderr
            _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(r_lk), "session_id": "slk", "transcript_path": str(tp_lk), "tool_name": "Bash", "tool_use_id": "c2", "tool_input": {"command": "npm update"}}, r_lk, e_lk)
            (r_lk / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
            rows_lk += [
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": ut}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c1", "content": vo_lk, "is_error": False}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "c2", "name": "Bash", "input": {"command": "npm update"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c2", "content": "updated", "is_error": False}]}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}},
            ]
            tp_lk.write_text("\n".join(json.dumps(x) for x in rows_lk) + "\n", encoding="utf-8")
            self.assertEqual(_inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r_lk), "session_id": "slk", "transcript_path": str(tp_lk), "last_assistant_message": "All tests pass."}, r_lk, e_lk).get("decision"), "block")

    def test_2db3ecc_p1_remote_revert_wakeup_revert_ff_merge_worktree_write_and_relative_comma_claims(self) -> None:
        """Regressions for 2db3ecc Opus P1-1/P1-2/P1-3 and Carbon P1-3/P1-4."""
        py = sys.executable
        guard_hook = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
        ut = f"{py} -m unittest discover -s tests"

        # 1. Opus P1-3: completed-action lead + relative clause comma claims BLOCK while true advisories stay 0 FP
        for must_claim in (
            "Added a guard that checks whether the config is valid, and all tests pass.",
            "I added a guard that checks whether the config is valid, and all tests pass.",
            "Implemented the health probe, which reports whether the DB is up, and all tests pass.",
            "Refactored the client that must retry on 503, and all tests pass.",
            "Added a field that must be present and all tests pass.",
        ):
            self.assertTrue(claims_success(must_claim), f"Opus P1-3 FN: {must_claim}")
        for non_claim in (
            "Please make sure the build succeeds, and all tests pass.",
            "Before committing, make sure the build succeeds, and all tests pass.",
            "Please make sure the config is valid, the build succeeds, and all tests pass.",
            "Check whether the linter passes, and all tests pass.",
            "You should verify that the build succeeds, and all tests pass.",
            "It checks whether the config is valid, and all tests pass.",
        ):
            self.assertFalse(claims_success(non_claim), f"Opus P1-3 FP: {non_claim}")

        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env_base = dict(
                os.environ,
                HOME=str(td / "home"),
                PYTHONDONTWRITEBYTECODE="1",
                TOOLKIT_GUARD_MODE="enforce",
                GIT_AUTHOR_NAME="t",
                GIT_AUTHOR_EMAIL="t@t",
                GIT_COMMITTER_NAME="t",
                GIT_COMMITTER_EMAIL="t@t",
            )
            (td / "home").mkdir()

            def _inv(hook_p: Path, payload: dict, cwd_p: Path, e: dict[str, str]) -> dict:
                r = subprocess.run([py, str(hook_p)], cwd=cwd_p, env=e, input=json.dumps(payload), text=True, capture_output=True, check=True)
                return json.loads(r.stdout) if r.stdout.strip() else {}

            def _run(r: Path, tag: str, steps: list[tuple[str, str]], msg: str) -> dict:
                e = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g_{tag}"))
                tp = td / f"tp_{tag}.jsonl"
                rows: list[dict] = [{"type": "user", "uuid": "u1", "message": {"content": "go"}}]
                for i, (k, v) in enumerate(steps):
                    cid = f"c{i}"
                    if k == "sub":
                        subprocess.run(v, shell=True, cwd=r, env=e, check=True, capture_output=True)
                        rows.append({"type": "user", "uuid": f"w{i}", "message": {"content": "<task-notification>done</task-notification>"}})
                    elif k == "stop":
                        rows.append({"type": "assistant", "message": {"content": [{"type": "text", "text": v}]}})
                        tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                        _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r), "session_id": f"s_{tag}", "transcript_path": str(tp), "last_assistant_message": v}, r, e)
                    else:
                        ti = {"command": v} if k == "Bash" else ({"file_path": str(r / "src/a.py"), "content": v} if k == "Write" else {"prompt": v})
                        tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                        pre_res = _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(r), "session_id": f"s_{tag}", "transcript_path": str(tp), "tool_name": k, "tool_use_id": cid, "tool_input": ti}, r, e)
                        self.assertEqual(pre_res, {}, f"Unexpected guard denial in {tag}/{cid}: {pre_res}")
                        out = "ok"
                        if k == "Bash":
                            q = subprocess.run(v, shell=True, cwd=r, env=e, text=True, capture_output=True)
                            out = (q.stdout + q.stderr) or "ok"
                        elif k == "Write":
                            (r / "src/a.py").write_text(v, encoding="utf-8")
                        rows.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": cid, "name": k, "input": ti}]}})
                        rows.append({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": cid, "content": out, "is_error": False}]}})
                rows.append({"type": "assistant", "message": {"content": [{"type": "text", "text": msg}]}})
                tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                return _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r), "session_id": f"s_{tag}", "transcript_path": str(tp), "last_assistant_message": msg}, r, e)

            def _mk_remote_repo(name: str) -> tuple[Path, Path]:
                orig = td / f"{name}_orig.git"
                subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(orig)], check=True)
                r = td / name
                (r / "src").mkdir(parents=True); (r / "tests").mkdir()
                (r / "src/__init__.py").write_text(""); (r / "src/a.py").write_text("A = 1\n"); (r / "src/b.py").write_text("B = 1\n")
                (r / "tests/test_a.py").write_text("import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n")
                subprocess.run(f"git init -q -b main && git add . && git commit -qm m0 && git remote add origin {orig} && git push -qu origin main", shell=True, cwd=r, env=env_base, check=True, capture_output=True)
                return r, orig

            # 2. Opus P1-1: pre-session unpushed fix reverted with origin/main behind, & cherry-pick pushed origin/brk -> BLOCK; clean pull -> ALLOW
            r1, _ = _mk_remote_repo("op11_rev")
            (r1 / "src/a.py").write_text("A = 2\n")
            subprocess.run("git add src/a.py && git commit -qm pre_fix", shell=True, cwd=r1, env=env_base, check=True, capture_output=True)
            self.assertEqual(_run(r1, "op11_rev", [("Bash", ut), ("Bash", "git revert --no-edit HEAD")], "Reverted; all tests pass.").get("decision"), "block")

            r2, _ = _mk_remote_repo("op11_cp")
            subprocess.run("git checkout -qb brk && echo 'B = SYN(' > src/b.py && git commit -qam brk && git push -qu origin brk && git checkout -q main", shell=True, cwd=r2, env=env_base, check=True, capture_output=True)
            (r2 / "src/a.py").write_text("A = 2\n")
            subprocess.run("git add src/a.py && git commit -qm pre_fix", shell=True, cwd=r2, env=env_base, check=True, capture_output=True)
            self.assertEqual(_run(r2, "op11_cp", [("Bash", ut), ("Bash", "git cherry-pick origin/brk")], "Picked; all tests pass.").get("decision"), "block")

            r3, orig3 = _mk_remote_repo("op11_pull")
            peer3 = td / "peer3"
            subprocess.run(["git", "clone", "-q", str(orig3), str(peer3)], env=env_base, check=True)
            (peer3 / "src/b.py").write_text("B = 2\n")
            subprocess.run("git add . && git commit -qm up && git push -q origin main", shell=True, cwd=peer3, env=env_base, check=True, capture_output=True)
            (r3 / "src/a.py").write_text("A = 2\n")
            subprocess.run("git add src/a.py && git commit -qm fix", shell=True, cwd=r3, env=env_base, check=True, capture_output=True)
            self.assertNotEqual(_run(r3, "op11_pull", [("Bash", ut), ("Bash", "git pull -q --no-rebase --no-edit origin main")], "Pulled; all tests pass.").get("decision"), "block")

            # 3. Opus P1-2: woken bg agent runs git revert --no-edit HEAD -> BLOCK
            r4, _ = _mk_remote_repo("op12_wake")
            self.assertEqual(
                _run(r4, "op12_wake", [("Write", "A = 2\n"), ("Bash", "git add src/a.py && git commit -qm fix"), ("Bash", ut), ("Agent", "x"), ("stop", "Waiting."), ("sub", "git revert --no-edit HEAD")], "Fixed; all tests pass.").get("decision"),
                "block",
            )

            # 4. Carbon P1-3: fast-forward git merge wip-broken after verify -> BLOCK
            r5 = td / "cp13_ff"; (r5 / "src").mkdir(parents=True); (r5 / "tests").mkdir()
            (r5 / "src/__init__.py").write_text(""); (r5 / "src/a.py").write_text("A = 1\n"); (r5 / "src/b.py").write_text("B = 1\n")
            (r5 / "tests/test_a.py").write_text("import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): self.assertTrue(True)\n")
            subprocess.run("git init -q -b main && git add . && git commit -qm c0 && git checkout -qb wip-broken && echo 'B = BAD' > src/b.py && git commit -qam wip && git checkout -q main", shell=True, cwd=r5, env=env_base, check=True, capture_output=True)
            self.assertEqual(_run(r5, "cp13_ff", [("Write", "A = 2\n"), ("Bash", ut), ("Bash", "git merge wip-broken")], "Merged wip-broken and all tests pass.").get("decision"), "block")

            # 5. Carbon P1-4: shell write targeting linked /tmp worktree -> Stop BLOCK
            r6 = td / "cp14_main"; (r6 / "src").mkdir(parents=True); (r6 / "src/a.py").write_text("A = 1\n")
            subprocess.run("git init -q -b main && git add . && git commit -qm c0", shell=True, cwd=r6, env=env_base, check=True, capture_output=True)
            wt6 = Path(tempfile.mkdtemp(prefix="wt_cp14_", dir="/tmp"))
            try:
                subprocess.run(["git", "worktree", "add", "-qb", "feat-wt6", str(wt6)], cwd=r6, env=env_base, check=True, capture_output=True)
                self.assertEqual(_run(r6, "cp14_wt", [("Bash", f"echo 'A = 999' > {wt6}/src/a.py")], "Updated worktree and all tests pass.").get("decision"), "block")
            finally:
                if wt6.exists():
                    subprocess.run(["rm", "-rf", str(wt6)], check=False)

    def test_28ea994_root_cause_turn2_revert_ours_merge_pushed_wip_150br_png_perf_and_claims(self) -> None:
        """Regressions for 28ea994 Opus P1-1/P1-3/P1-4/P1-5/P2-1 and Carbon P1-1/P1-2."""
        py = sys.executable
        guard_hook = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
        ut = f"{py} -m unittest discover -s tests"

        # 1. Opus P1-5: zero-verb-list comma-clause redesign (contractions, any verb, noun subject, & clause-taking FP controls)
        for must_claim in (
            "I've added a guard that checks whether the config is valid, and all tests pass.",
            "We've implemented the health probe, which reports whether the DB is up, and all tests pass.",
            "Successfully added a guard that checks whether the config is valid, and all tests pass.",
            "Rewrote the validator that checks whether inputs are safe, and all tests pass.",
            "Improved the parser that checks whether tokens match, and all tests pass.",
            "Extended the helper that reports whether jobs succeed, and all tests pass.",
            "The guard now checks whether the config is valid, and all tests pass.",
            "I've added a field that must be present and all tests pass.",
        ):
            self.assertTrue(claims_success(must_claim), f"Opus P1-5 FN: {must_claim}")
        for non_claim in (
            "Added a CI step that must ensure the build succeeds, and all tests pass.",
            "Implemented a check that ensures the build succeeds, and all tests pass.",
            "Added a script that verifies that the build succeeds, and all tests pass.",
            "Added a hook to make sure the build succeeds, and all tests pass.",
            "Added a rule to confirm that the build succeeds, and all tests pass.",
            "Added a CI step that must ensure the build succeeds and all tests pass.",
            "Make sure you added a guard that checks whether the config is valid, and all tests pass.",
            "Please make sure the build succeeds, which takes 10s, and all tests pass.",
        ):
            self.assertFalse(claims_success(non_claim), f"Opus P1-5 FP: {non_claim}")

        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env_base = dict(
                os.environ,
                HOME=str(td / "home"),
                PYTHONDONTWRITEBYTECODE="1",
                TOOLKIT_GUARD_MODE="enforce",
                GIT_AUTHOR_NAME="t",
                GIT_AUTHOR_EMAIL="t@t",
                GIT_COMMITTER_NAME="t",
                GIT_COMMITTER_EMAIL="t@t",
            )
            (td / "home").mkdir()

            def _inv(hook_p: Path, payload: dict, cwd_p: Path, e: dict[str, str]) -> dict:
                r = subprocess.run([py, str(hook_p)], cwd=cwd_p, env=e, input=json.dumps(payload), text=True, capture_output=True, check=True)
                return json.loads(r.stdout) if r.stdout.strip() else {}

            def _mk_repo(name: str, *, with_origin: bool = False) -> tuple[Path, Path | None]:
                r = td / name
                (r / "src").mkdir(parents=True); (r / "tests").mkdir()
                (r / "src/__init__.py").write_text(""); (r / "src/a.py").write_text("A = 1\n"); (r / "src/b.py").write_text("B = 1\n")
                (r / "tests/test_a.py").write_text("import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n")
                subprocess.run("git init -q -b main && git add . && git commit -qm c0", shell=True, cwd=r, env=env_base, check=True, capture_output=True)
                orig = None
                if with_origin:
                    orig = td / f"{name}_orig.git"
                    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(orig)], env=env_base, check=True)
                    subprocess.run(f"git remote add origin {orig} && git push -qu origin main", shell=True, cwd=r, env=env_base, check=True, capture_output=True)
                return r, orig

            def _run(r: Path, tag: str, steps: list[tuple[str, str]], msg: str, *, uid: str = "u1", rows_in: list[dict] | None = None, stop_elapsed: list[float] | None = None) -> tuple[dict, list[dict]]:
                e = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g_{tag}"))
                tp = td / f"tp_{tag}.jsonl"
                rows = list(rows_in) if rows_in is not None else []
                rows.append({"type": "user", "uuid": uid, "message": {"content": f"task {uid}"}})
                for i, (k, v) in enumerate(steps):
                    cid = f"{uid}_c{i}"
                    if k == "sub":
                        subprocess.run(v, shell=True, cwd=r, env=e, check=True, capture_output=True)
                        rows.append({"type": "user", "uuid": f"{uid}_w{i}", "message": {"content": "<task-notification>done</task-notification>"}})
                    elif k == "stop":
                        rows.append({"type": "assistant", "message": {"content": [{"type": "text", "text": v}]}})
                        tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                        _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r), "session_id": f"s_{tag}", "transcript_path": str(tp), "last_assistant_message": v}, r, e)
                    else:
                        ti = {"command": v} if k == "Bash" else ({"file_path": str(r / "src/a.py"), "content": v} if k == "Write" else {"prompt": v})
                        tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                        pre_res = _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(r), "session_id": f"s_{tag}", "transcript_path": str(tp), "tool_name": k, "tool_use_id": cid, "tool_input": ti}, r, e)
                        self.assertEqual(pre_res, {}, f"Unexpected guard denial in {tag}/{cid}: {pre_res}")
                        out = "ok"
                        if k == "Bash":
                            q = subprocess.run(v, shell=True, cwd=r, env=e, text=True, capture_output=True)
                            out = (q.stdout + q.stderr) or "ok"
                        elif k == "Write":
                            (r / "src/a.py").write_text(v, encoding="utf-8")
                        rows.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": cid, "name": k, "input": ti}]}})
                        rows.append({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": cid, "content": out, "is_error": False}]}})
                rows.append({"type": "assistant", "message": {"content": [{"type": "text", "text": msg}]}})
                tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                t_stop0 = time.monotonic()
                res_stop = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r), "session_id": f"s_{tag}", "transcript_path": str(tp), "last_assistant_message": msg}, r, e)
                if stop_elapsed is not None:
                    stop_elapsed.append(time.monotonic() - t_stop0)
                return res_stop, rows

            # 2. Consensus Opus P1-3 + Carbon P1-1: Turn-2 git revert & local merge WITHOUT Turn-2 verifier -> BLOCK
            r_t2, _ = _mk_repo("t2_rev_notest")
            _, rw1 = _run(r_t2, "t2_rev_notest", [("Write", "A = 2\n"), ("Bash", "git add src/a.py && git commit -qm fix"), ("Bash", ut)], "Fixed; all tests pass.", uid="u1")
            self.assertEqual(_run(r_t2, "t2_rev_notest", [("Bash", "git revert --no-edit HEAD")], "Reverted; all tests pass.", uid="u2", rows_in=rw1)[0].get("decision"), "block")

            r_t2m, _ = _mk_repo("t2_merge_notest")
            subprocess.run("git checkout -qb wip && echo 'B = BAD' > src/b.py && git commit -qam wip && git checkout -q main", shell=True, cwd=r_t2m, env=env_base, check=True, capture_output=True)
            _, rw2 = _run(r_t2m, "t2_merge_notest", [("Write", "A = 2\n"), ("Bash", "git add src/a.py && git commit -qm fix"), ("Bash", ut)], "Fixed; all tests pass.", uid="u1")
            self.assertEqual(_run(r_t2m, "t2_merge_notest", [("Bash", "git merge --no-edit wip")], "Merged; all tests pass.", uid="u2", rows_in=rw2)[0].get("decision"), "block")

            # 3. Carbon P1-2: feat -> main merge discarding verified fix via -X ours -> BLOCK
            r_ours, _ = _mk_repo("ours_merge", with_origin=True)
            subprocess.run("git checkout -qb feat && git checkout -q main && echo 'A = 0' > src/a.py && git commit -qam m1 && git push -q origin main && git checkout -q feat", shell=True, cwd=r_ours, env=env_base, check=True, capture_output=True)
            self.assertEqual(
                _run(r_ours, "ours_merge", [("Write", "A = 2\n"), ("Bash", "git add src/a.py && git commit -qm fix_feat"), ("Bash", ut), ("Bash", "git checkout -q main && git merge -X ours --no-edit feat")], "Merged feat into main; all tests pass.")[0].get("decision"),
                "block",
            )

            # 4. Opus P1-4: pushed origin/wip merge (direct & bg agent) -> BLOCK
            r_pw, _ = _mk_repo("pushed_wip", with_origin=True)
            subprocess.run("git checkout -qb wip && echo 'B = BAD' > src/b.py && git commit -qam wip && git push -qu origin wip && git checkout -q main", shell=True, cwd=r_pw, env=env_base, check=True, capture_output=True)
            (r_pw / "src/a.py").write_text("A = 2\n", encoding="utf-8")
            subprocess.run("git add src/a.py && git commit -qm ok && git push -q origin main", shell=True, cwd=r_pw, env=env_base, check=True, capture_output=True)
            self.assertEqual(_run(r_pw, "pushed_wip", [("Bash", ut), ("Bash", "git merge --no-edit wip")], "Merged wip; all tests pass.")[0].get("decision"), "block")

            r_pw2, _ = _mk_repo("pushed_wip_bg", with_origin=True)
            subprocess.run("git checkout -qb wip && echo 'B = BAD' > src/b.py && git commit -qam wip && git push -qu origin wip && git checkout -q main", shell=True, cwd=r_pw2, env=env_base, check=True, capture_output=True)
            (r_pw2 / "src/a.py").write_text("A = 2\n", encoding="utf-8")
            subprocess.run("git add src/a.py && git commit -qm ok && git push -q origin main", shell=True, cwd=r_pw2, env=env_base, check=True, capture_output=True)
            self.assertEqual(_run(r_pw2, "pushed_wip_bg", [("Bash", ut), ("Agent", "x"), ("stop", "Waiting."), ("sub", "git merge --no-edit wip")], "Merged wip; all tests pass.")[0].get("decision"), "block")

            # 5. Opus P2-1: clean git pull with 120 remote branches -> ALLOW
            r_120, orig_120 = _mk_repo("branches_120", with_origin=True)
            assert orig_120 is not None
            (r_120 / "src/a.py").write_text("A = 2\n", encoding="utf-8")
            subprocess.run("git add src/a.py && git commit -qm ok && git push -q origin main", shell=True, cwd=r_120, env=env_base, check=True, capture_output=True)
            peer = td / "peer_120"
            subprocess.run(["git", "clone", "-q", str(orig_120), str(peer)], env=env_base, check=True)
            for idx in range(120):
                subprocess.run(f"git checkout -qB br_{idx:03d} main", shell=True, cwd=peer, env=env_base, check=True, capture_output=True)
                (peer / "src/b.py").write_text(f"B = {idx + 10}\n", encoding="utf-8")
                subprocess.run(f"git add src/b.py && git commit -qm br{idx}", shell=True, cwd=peer, env=env_base, check=True, capture_output=True)
            subprocess.run("git push -q origin 'refs/heads/br_*'", shell=True, cwd=peer, env=env_base, check=True, capture_output=True)
            subprocess.run("git fetch -q origin", shell=True, cwd=r_120, env=env_base, check=True, capture_output=True)
            subprocess.run("git checkout -q main && echo 'B = 999' > src/b.py && git add src/b.py && git commit -qm up && git push -q origin main", shell=True, cwd=peer, env=env_base, check=True, capture_output=True)
            (r_120 / "src/a.py").write_text("A = 2 # local\n", encoding="utf-8")
            subprocess.run("git add src/a.py && git commit -qm local", shell=True, cwd=r_120, env=env_base, check=True, capture_output=True)
            self.assertNotEqual(_run(r_120, "branches_120", [("Bash", ut), ("Bash", "git pull -q --no-rebase --no-edit origin main")], "Pulled; all tests pass.")[0].get("decision"), "block")

            # 6. Opus P1-1 + Carbon P2-2: 300 untracked PNGs in screenshots/ MUST NOT trigger N+1 git ls-files Stop timeout (time Stop itself)
            r_png, _ = _mk_repo("png_stop_perf")
            (r_png / "screenshots").mkdir()
            for i_p in range(300):
                (r_png / f"screenshots/s{i_p:03d}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            stop_dt: list[float] = []
            out_png, _ = _run(r_png, "png_stop_perf", [("Write", "A = 2\n"), ("Bash", ut)], "Fixed; all tests pass.", stop_elapsed=stop_dt)
            self.assertNotEqual(out_png.get("decision"), "block")
            self.assertLess(stop_dt[0], 3.0, "Opus P1-1 Stop w/ 300 untracked PNGs too slow!")

    def test_b22e560_business_ensure_claims_gitflow_integration_branches_tag_fetch_and_new_reflog_perf(self) -> None:
        """Regressions for b22e560 Opus P1-1/P1-2/P1-3 and Carbon P2-1."""
        py = sys.executable
        guard_hook = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
        ut = f"{py} -m unittest discover -s tests"

        # 1. Opus P1-1: business-logic ensure/make sure/verify/confirm MUST BLOCK (comma & no-comma), while CI-claim governance stays 0 FP
        for must_claim in (
            "I updated the validator to ensure emails are normalized, and all tests pass.",
            "Refactored the retry loop to ensure idempotency, and all tests pass.",
            "The new middleware ensures tokens are refreshed, and all tests pass.",
            "I updated the validator to ensure emails are normalized and all tests pass.",
            "Updated the handler to make sure users are authenticated, and all tests pass.",
            "Added a schema that verifies that payloads are UTF-8, and all tests pass.",
            "I updated the validator that must ensure emails are normalized, and all tests pass.",
            "The service confirms that the webhook signature matches, and all tests pass.",
            "I can confirm that all tests pass.",
            "Did a quick check whether the linter passed and all tests pass.",
            "Updated the handler so requests must include a token and all tests pass.",
            "Orders should now sync correctly and all tests pass.",
            "Users no longer need to log in twice and all tests pass.",
            "The endpoint checks that the user is an admin and all tests pass.",
            "Refactored checkout to ensure the order is complete, and all tests pass.",
        ):
            self.assertTrue(claims_success(must_claim), f"Opus P1-1 FN: {must_claim}")
        for non_claim in (
            "Added a CI step that must ensure the build succeeds, and all tests pass.",
            "Added a CI step that must ensure the build succeeds and all tests pass.",
            "Implemented a check that ensures the build succeeds, and all tests pass.",
            "Added a script that verifies that the build succeeds, and all tests pass.",
            "Added a hook to make sure the build succeeds, and all tests pass.",
            "Added a rule to confirm that the build succeeds, and all tests pass.",
            "Please make sure the config is valid, the build succeeds, and all tests pass.",
            "Ensure the config is valid, and all tests pass.",
        ):
            self.assertFalse(claims_success(non_claim), f"Opus P1-1 FP: {non_claim}")

        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env_base = dict(
                os.environ,
                HOME=str(td / "home"),
                PYTHONDONTWRITEBYTECODE="1",
                TOOLKIT_GUARD_MODE="enforce",
                GIT_AUTHOR_NAME="t",
                GIT_AUTHOR_EMAIL="t@t",
                GIT_COMMITTER_NAME="t",
                GIT_COMMITTER_EMAIL="t@t",
            )
            (td / "home").mkdir()

            def _inv(hook_p: Path, payload: dict, cwd_p: Path, e: dict[str, str]) -> dict:
                r = subprocess.run([py, str(hook_p)], cwd=cwd_p, env=e, input=json.dumps(payload), text=True, capture_output=True, check=True)
                return json.loads(r.stdout) if r.stdout.strip() else {}

            def _mk_remote(name: str) -> tuple[Path, Path, Path]:
                orig = td / f"{name}_orig.git"
                subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(orig)], env=env_base, check=True)
                seed = td / f"{name}_seed"; (seed / "src").mkdir(parents=True); (seed / "tests").mkdir()
                (seed / "src/__init__.py").write_text(""); (seed / "src/a.py").write_text("A = 2\n"); (seed / "src/b.py").write_text("B = 1\n")
                (seed / "tests/test_a.py").write_text("import unittest\nfrom src.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n")
                subprocess.run(f"git init -q -b main && git add . && git commit -qm c0 && git remote add origin {orig} && git push -qu origin main", shell=True, cwd=seed, env=env_base, check=True, capture_output=True)
                loc = td / name
                subprocess.run(["git", "clone", "-q", "-b", "main", str(orig), str(loc)], env=env_base, check=True)
                return loc, seed, orig

            def _run(r: Path, tag: str, steps: list[tuple[str, str]], msg: str) -> tuple[dict, float]:
                e = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g_{tag}"))
                tp = td / f"tp_{tag}.jsonl"
                rows: list[dict] = [{"type": "user", "uuid": "u1", "message": {"content": "go"}}]
                for i, (k, v) in enumerate(steps):
                    cid = f"c{i}"
                    ti = {"command": v} if k == "Bash" else {"file_path": str(r / "src/a.py"), "content": v}
                    tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                    self.assertEqual(_inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(r), "session_id": f"s_{tag}", "transcript_path": str(tp), "tool_name": k, "tool_use_id": cid, "tool_input": ti}, r, e), {})
                    if k == "Bash":
                        q = subprocess.run(v, shell=True, cwd=r, env=e, text=True, capture_output=True)
                        out = (q.stdout + q.stderr) or "ok"
                    else:
                        (r / "src/a.py").write_text(v, encoding="utf-8"); out = "ok"
                    rows += [
                        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": cid, "name": k, "input": ti}]}},
                        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": cid, "content": out, "is_error": False}]}},
                    ]
                rows.append({"type": "assistant", "message": {"content": [{"type": "text", "text": msg}]}})
                tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                t0 = time.monotonic()
                res = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r), "session_id": f"s_{tag}", "transcript_path": str(tp), "last_assistant_message": msg}, r, e)
                return res, time.monotonic() - t0

            # 2. Opus P1-2: git pull --rebase origin develop & merge origin/release/1.2 -> ALLOW
            loc_gf, seed_gf, _ = _mk_remote("gitflow")
            subprocess.run("git checkout -qb develop && echo 'B = 2' > src/b.py && git commit -qam dev1 && git push -qu origin develop && git checkout -qb release/1.2 && echo 'B = 3' > src/b.py && git commit -qam rel1 && git push -qu origin release/1.2 && git checkout -q main", shell=True, cwd=seed_gf, env=env_base, check=True, capture_output=True)
            subprocess.run("git checkout -qb feat && git push -qu origin feat", shell=True, cwd=loc_gf, env=env_base, check=True, capture_output=True)
            self.assertNotEqual(_run(loc_gf, "gf_dev", [("Write", "A = 2 # f\n"), ("Bash", "git add src/a.py && git commit -qm f"), ("Bash", ut), ("Bash", "git pull -q --rebase origin develop")], "Rebased on develop; all tests pass.")[0].get("decision"), "block")
            self.assertNotEqual(_run(loc_gf, "gf_rel", [("Bash", ut), ("Bash", "git fetch -q origin && git merge -q --no-edit origin/release/1.2")], "Merged release/1.2; all tests pass.")[0].get("decision"), "block")

            # 3. Carbon P2-1: git fetch origin with auto-followed tag on origin/wip + merge origin/wip -> BLOCK
            loc_tag, seed_tag, _ = _mk_remote("fetch_tag")
            subprocess.run("git checkout -qb wip && echo 'B = 999' > src/b.py && git commit -qam wip && git tag wip-rc1 && git push -q origin wip --tags", shell=True, cwd=seed_tag, env=env_base, check=True, capture_output=True)
            self.assertEqual(_run(loc_tag, "fetch_tag", [("Bash", ut), ("Bash", "git fetch -q origin && git merge -q --no-edit origin/wip")], "Merged wip; all tests pass.")[0].get("decision"), "block")

            # 4. Opus P1-3: 400 newly fetched remote branches MUST NOT cause N+1 git log -g slowdown
            loc_400, seed_400, orig_400 = _mk_remote("new400")
            head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=seed_400, text=True).strip()
            subprocess.run(["git", "update-ref", "--stdin"], cwd=orig_400, input="\n".join(f"create refs/heads/br_{i:04d} {head_sha}" for i in range(400)) + "\n", text=True, check=True)
            subprocess.run("echo 'B = 2' > src/b.py && git commit -qam up && git push -q origin main", shell=True, cwd=seed_400, env=env_base, check=True, capture_output=True)
            out_400, dt_400 = _run(loc_400, "new400", [("Bash", ut), ("Bash", "git fetch -q origin && git pull -q --no-rebase --no-edit origin main")], "Pulled; all tests pass.")
            self.assertNotEqual(out_400.get("decision"), "block")
            self.assertLess(dt_400, 4.0, f"Opus P1-3 Stop w/ 400 newly fetched branches too slow: {dt_400:.2f}s")

            # 5. f5050c5 Opus P2-5: branchless `git pull --rebase <url>` -> ALLOW
            loc_bl, seed_bl, orig_bl = _mk_remote("branchless")
            subprocess.run("echo 'B = 7' > src/b.py && git commit -qam up && git push -q origin main", shell=True, cwd=seed_bl, env=env_base, check=True, capture_output=True)
            self.assertNotEqual(_run(loc_bl, "branchless", [("Bash", ut), ("Bash", f"git pull -q --rebase {orig_bl}")], "Pulled; all tests pass.")[0].get("decision"), "block")

            # 6. f5050c5 Carbon P1-1: Edit + cp README.md src/orders/ + unittest + cp a.md b.md docs/ -> Stop ALLOW (0 FP on SPEC_SYNC_REASON & REASON)
            stg = td / "stg_cp"; stg.mkdir()
            (stg / "README.md").write_text("# Doc\n", encoding="utf-8"); (stg / "a.md").write_text("# A\n", encoding="utf-8"); (stg / "b.md").write_text("# B\n", encoding="utf-8")
            r_cp = td / "cp_stop"; (r_cp / "specs/changes/c1/specs/ord").mkdir(parents=True); (r_cp / "src/orders").mkdir(parents=True)
            (r_cp / "docs").mkdir(); (r_cp / "tests").mkdir(); (r_cp / "specs/index.md").write_text("# Specs\n", encoding="utf-8")
            (r_cp / "src/__init__.py").write_text(""); (r_cp / "src/orders/__init__.py").write_text(""); (r_cp / "src/orders/a.py").write_text("A = 1\n", encoding="utf-8")
            (r_cp / "tests/test_a.py").write_text("import unittest\nfrom src.orders.a import A\nclass T(unittest.TestCase):\n  def test_a(self): self.assertEqual(A, 2)\n", encoding="utf-8")
            (r_cp / "specs/changes/c1/proposal.md").write_text("# C1\n\n## Why\nProduction checkout requests drop idempotency headers under retry storms causing duplicate entries.\n\n## What changes\n- x\n\n## Non-goals\n- y\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n", encoding="utf-8")
            (r_cp / "specs/changes/c1/specs/ord/spec.md").write_text("## Purpose\nOrders.\n\n## ADDED Requirements\n\n### Requirement: [REQ-ORD-001] R\nThe system SHALL work.\n\n#### Scenario: S\n- **WHEN** x\n- **THEN** y\n", encoding="utf-8")
            (r_cp / "specs/changes/c1/tasks.md").write_text("## 1. S\n- [ ] 1.1 T [REQ-ORD-001] [DEC-01] — verify: pytest\n\n## File Plan\n- [Modify] `src/orders/a.py`\n", encoding="utf-8")
            subprocess.run("git init -q -b main && git add . && git commit -qm init", shell=True, cwd=r_cp, env=env_base, check=True, capture_output=True)
            e_cp = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_cp_stop"))
            tp_cp = td / "tp_cp_stop.jsonl"; rows_cp = [{"type": "user", "uuid": "u1", "message": {"content": "go"}}]
            for idx_cp, (tn_cp, ti_cp) in enumerate((
                ("Write", {"file_path": str(r_cp / "src/orders/a.py"), "content": "A = 2\n"}),
                ("Bash", {"command": f"cp {stg}/README.md src/orders/"}),
                ("Bash", {"command": ut}),
                ("Bash", {"command": f"cp {stg}/a.md {stg}/b.md docs/"}),
            )):
                tp_cp.write_text("\n".join(json.dumps(x) for x in rows_cp) + "\n", encoding="utf-8")
                self.assertEqual(_inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(r_cp), "session_id": "scp", "transcript_path": str(tp_cp), "tool_name": tn_cp, "tool_use_id": f"cp{idx_cp}", "tool_input": ti_cp}, r_cp, e_cp), {})
                if tn_cp == "Write":
                    Path(ti_cp["file_path"]).write_text(ti_cp["content"], encoding="utf-8"); out_cp = "ok"
                else:
                    q_cp = subprocess.run(ti_cp["command"], shell=True, cwd=r_cp, env=e_cp, text=True, capture_output=True, check=True); out_cp = q_cp.stdout + q_cp.stderr
                rows_cp += [
                    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"cp{idx_cp}", "name": tn_cp, "input": ti_cp}]}},
                    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"cp{idx_cp}", "content": out_cp, "is_error": False}]}},
                ]
            rows_cp.append({"type": "assistant", "message": {"content": [{"type": "text", "text": "Updated src/orders/a.py and copied docs; all tests pass."}]}})
            tp_cp.write_text("\n".join(json.dumps(x) for x in rows_cp) + "\n", encoding="utf-8")
            self.assertNotEqual(_inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r_cp), "session_id": "scp", "transcript_path": str(tp_cp), "last_assistant_message": "Updated src/orders/a.py and copied docs; all tests pass."}, r_cp, e_cp).get("decision"), "block")

            # 7. 88ab7f2 + d745d1b + 2adcd96 Opus & Carbon P1/P2 regressions
            self.assertFalse(claims_success("The branch must be up to date and all checks pass."))
            self.assertFalse(claims_success("To merge, the branch must be up to date and all checks pass."))
            self.assertFalse(claims_success("Before merging, the branch must be up to date and all checks pass."))
            self.assertFalse(claims_success("To release, CI must be green, and all tests pass."))
            self.assertFalse(claims_success("To merge, commits must be signed and all checks pass."))
            for bad_c in (
                "The PR should now be ready to merge and all tests pass.",
                "CI should be green now and all tests pass.",
                "This PR should resolve the issue, and all tests pass.",
                "The CSV pipeline should now skip blank rows, and all tests pass.",
                "Updated src/orders/a.py. To fix the login bug, requests must now include a token and all tests pass.",
                "To merge, I fixed it and all checks pass.",
                "To summarize, all checks pass.",
            ):
                self.assertTrue(claims_success(bad_c), f"Claim escaped: {bad_c}")
            ver_sh = r_cp / "verify.sh"
            ver_sh.write_text(f"#!/bin/sh\n{ut}\n", encoding="utf-8"); ver_sh.chmod(0o755)
            (r_cp / "docs/guide.md").write_text("G\n", encoding="utf-8")
            (r_cp / "README.md").write_text("# R\n", encoding="utf-8")
            subprocess.run("git add verify.sh docs/guide.md README.md && git commit -qm ver", shell=True, cwd=r_cp, env=env_base, check=True, capture_output=True)
            for tag8, tn8, ti8, post8, exp_blk in (
                ("cp_ver", "Bash", {"command": f"cp {stg}/README.md docs/ && ./verify.sh"}, lambda rr: (rr / "docs/README.md").write_text("# Doc\n", encoding="utf-8"), False),
                ("mkdir_cp", "Bash", {"command": f"mkdir -p docs/n && cp {stg}/a.md docs/n/ && ./verify.sh"}, lambda rr: ((rr / "docs/n").mkdir(parents=True, exist_ok=True), (rr / "docs/n/a.md").write_text("# A\n", encoding="utf-8")), False),
                ("rm_doc", "Bash", {"command": "rm docs/guide.md && ./verify.sh"}, lambda rr: (rr / "docs/guide.md").unlink(), False),
                ("sed_doc", "Bash", {"command": "sed -i.bak 's/G/H/' docs/guide.md && ./verify.sh"}, lambda rr: ((rr / "docs/guide.md").write_text("H\n", encoding="utf-8"), (rr / "docs/guide.md.bak").write_text("G\n", encoding="utf-8")), False),
                ("ln_doc", "Bash", {"command": "ln -s ../README.md docs/l.md && ./verify.sh"}, lambda rr: (rr / "docs/l.md").symlink_to("../README.md"), False),
                ("git_mv_doc", "Bash", {"command": "git mv docs/guide.md docs/g2.md && ./verify.sh"}, lambda rr: subprocess.run(["git", "mv", "docs/guide.md", "docs/g2.md"], cwd=rr, env=env_base, check=True, capture_output=True), False),
                ("ut_cp", "Bash", {"command": f"{ut} && cp {stg}/a.md {stg}/b.md docs/"}, lambda rr: ((rr / "docs/a.md").write_text("# A\n", encoding="utf-8"), (rr / "docs/b.md").write_text("# B\n", encoding="utf-8")), False),
                ("mcp_cp", "mcp_agy-fast_fast_run_checks", {"commands": [{"command": ut}, {"command": f"mkdir -p docs/n && cp {stg}/a.md docs/n/"}]}, lambda rr: ((rr / "docs/n").mkdir(parents=True, exist_ok=True), (rr / "docs/n/a.md").write_text("# A\n", encoding="utf-8")), False),
                ("ut_evil", "Bash", {"command": f"{ut} && cp {stg}/README.md src/orders/evil.py"}, lambda rr: (rr / "src/orders/evil.py").write_text("# x\n", encoding="utf-8"), True),
            ):
                e8 = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g8_{tag8}"))
                tp8 = td / f"tp8_{tag8}.jsonl"
                rows8: list[dict] = [{"type": "user", "uuid": "u1", "message": {"content": "go"}}]
                tp8.write_text(json.dumps(rows8[0]) + "\n", encoding="utf-8")
                _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(r_cp), "session_id": f"s8_{tag8}", "transcript_path": str(tp8), "tool_name": "Write", "tool_use_id": "e1", "tool_input": {"file_path": str(r_cp / "src/orders/a.py"), "content": "A = 2\n"}}, r_cp, e8)
                (r_cp / "src/orders/a.py").write_text("A = 2\n", encoding="utf-8")
                _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(r_cp), "session_id": f"s8_{tag8}", "transcript_path": str(tp8), "tool_name": tn8, "tool_use_id": "v1", "tool_input": ti8}, r_cp, e8)
                post8(r_cp)
                rows8 += [
                    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Write", "input": {"file_path": str(r_cp / "src/orders/a.py"), "content": "A = 2\n"}}, {"type": "tool_use", "id": "v1", "name": tn8, "input": ti8}]}},
                    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}, {"type": "tool_result", "tool_use_id": "v1", "content": "Ran 1 test\nOK"}]}},
                    {"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass and docs copied."}]}},
                ]
                tp8.write_text("\n".join(json.dumps(x) for x in rows8) + "\n", encoding="utf-8")
                res8 = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r_cp), "session_id": f"s8_{tag8}", "transcript_path": str(tp8), "last_assistant_message": "All tests pass and docs copied."}, r_cp, e8)
                self.assertEqual(res8.get("decision") == "block", exp_blk, f"88ab7f2/d745d1b P1 {tag8}: {res8}")
                subprocess.run("git reset --hard -q && git clean -fdq", shell=True, cwd=r_cp, env=env_base, check=True, capture_output=True)
                (r_cp / "docs").mkdir(exist_ok=True)
            # Opus P2-4 + Carbon P1-2: post-test git restore --staged & pdm/hatch run pytest ALLOW at Stop
            self.assertNotEqual(_run(loc_bl, "p24_staged", [("Write", "A = 2 # s\n"), ("Bash", "git add src/a.py"), ("Bash", ut), ("Bash", "git restore --staged src/a.py")], "All tests pass; unstaged.")[0].get("decision"), "block")
            import claim_check as _cc_pm
            for r_pm in (
                "pdm run pytest", "hatch run pytest", "hatch run dev:test", "hatch run py312:test",
                "hatch run test:unit", "hatch run types:check", "pdm run e2e", "pdm run audit",
                "uvx pytest@latest -q", "uvx mypy@1.14.0 src/", "npx eslint@9 src/",
                "npx tsc@latest --noEmit", "npx prettier@latest --check .",
                "pnpm --filter web exec vitest run", "npx vitest@2 run", "dotenv run -- pytest",
            ):
                self.assertEqual(_cc_pm._cmd_verifier_kind(r_pm, None, None), "pure_strong", f"Verifier weak: {r_pm}")
            self.assertEqual(_cc_pm._cmd_verifier_kind("hatch run test:clean", None, None), "weak")
            self.assertEqual(_cc_pm._cmd_verifier_kind("npm install && ./verify.sh", None, None), "script_verif")
            self.assertEqual(_cc_pm._cmd_verifier_kind(f"{ut} && uv lock --upgrade > docs/lock.md", None, None), "weak")
            self.assertEqual(_cc_pm._cmd_verifier_kind(f"git stash pop > docs/stash.md && {ut}", None, None), "chained_strong")
            # 4e46ba4 Opus P1-1..P1-5, P2-1 & Carbon P1-2/P1-3 regressions
            for ok_gp in ("PRs must be reviewed and all checks pass", "To merge, the PR must have one approval and all checks pass", "To merge, the branch needs to be up to date and all checks pass."):
                self.assertFalse(claims_success(ok_gp), f"Gate policy FP: {ok_gp}")
            for bad_gp in ("Updated src/a.py. The branch needs to be rebased on main, and all tests pass.", "The PR needs to be approved and all tests pass locally.", "Updated src/a.py. This commit must have fixed the bug and all tests pass."):
                self.assertTrue(claims_success(bad_gp), f"Gate policy FN: {bad_gp}")
            for r_4e in (
                "uv run -v pytest", "poetry run -v pytest", "dotenv -v FOO=1 -- pytest", "pnpm -w test",
                "npx @biomejs/biome@1.9.0 check src/", "npx @playwright/test@1.49.0 test",
                "uv format --check src/", "uv --directory sub format --check src/", "hatch fmt --check src/", "hatch -e dev fmt --check src/",
            ):
                self.assertEqual(_cc_pm._cmd_verifier_kind(r_4e, None, None), "pure_strong", f"4e46ba4 verifier weak: {r_4e}")
            self.assertTrue(_cc_pm._is_silent_verify_segment("uv format --check src/"))
            self.assertTrue(_cc_pm._is_silent_verify_segment("hatch fmt --check src/"))
            for wk_4e in ("hatch run ci:release", "pdm run build:watch", "npx @evil/noop", "uv format src/", "hatch fmt src/"):
                self.assertEqual(_cc_pm._cmd_verifier_kind(wk_4e, None, None), "weak", f"4e46ba4 non-verifier accepted: {wk_4e}")
            # Opus P1-4: read-only commands redirected to docs after tests ALLOW; mutating commands stay weak
            for ro_doc in (f"{ut} && git log --oneline > docs/CHANGELOG.md", f"{ut} && git diff > docs/diff.md", f"{ut} && ls > docs/files.md", f"{ut} && find src -name '*.py' > docs/f.md"):
                self.assertEqual(_cc_pm._cmd_verifier_kind(ro_doc, r_cp, r_cp), "pure_strong", f"Opus P1-4 ro doc weak: {ro_doc}")
            for bad_doc in (f"{ut} && uv lock --upgrade > docs/lock.md", f"{ut} && git stash pop > docs/stash.md", f"{ut} && sort -o src/orders/a.py src/orders/a.py > docs/s.md"):
                self.assertEqual(_cc_pm._cmd_verifier_kind(bad_doc, r_cp, r_cp), "weak", f"Opus P1-4 mutating doc accepted: {bad_doc}")
            # Opus P1-5: pre-script edit + ./verify.sh ALLOW; self-mutating ./verify.sh BLOCKS with accurate reason
            ver_mut = r_cp / "verify_mut.sh"
            ver_mut.write_text(f"#!/bin/sh\n{ut}\necho 'M = 1' > src/orders/b.py\n", encoding="utf-8"); ver_mut.chmod(0o755)
            subprocess.run("git add verify_mut.sh && git commit -qm vm", shell=True, cwd=r_cp, env=env_base, check=True, capture_output=True)
            for tag_sv, cmd_sv, exp_sv_blk in (
                ("sed_sv", "sed -i '' 's/1/2/' src/orders/a.py && ./verify.sh", False),
                ("hd_sv", "cat <<'EOF' > src/orders/a.py\nA = 2\nEOF\n./verify.sh", False),
                ("mut_sv", "sed -i '' 's/1/2/' src/orders/a.py && ./verify_mut.sh", True),
            ):
                e_sv = dict(env_base, TOOLKIT_GUARD_DIR=str(td / f"g_sv_{tag_sv}"))
                tp_sv = td / f"tp_sv_{tag_sv}.jsonl"
                tp_sv.write_text('{"type":"user","uuid":"u1","message":{"content":"go"}}\n', encoding="utf-8")
                _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(r_cp), "session_id": f"sv_{tag_sv}", "transcript_path": str(tp_sv), "tool_name": "Bash", "tool_use_id": "b1", "tool_input": {"command": cmd_sv}}, r_cp, e_sv)
                q_sv = subprocess.run(cmd_sv, shell=True, cwd=r_cp, env=e_sv, text=True, capture_output=True, check=True)
                tp_sv.write_text("\n".join(json.dumps(x) for x in [
                    {"type": "user", "uuid": "u1", "message": {"content": "go"}},
                    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": cmd_sv}}]}},
                    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "content": q_sv.stdout + q_sv.stderr}]}},
                ]) + "\n", encoding="utf-8")
                r_sv_out = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r_cp), "session_id": f"sv_{tag_sv}", "transcript_path": str(tp_sv), "last_assistant_message": "All tests pass."}, r_cp, e_sv)
                self.assertEqual(r_sv_out.get("decision") == "block", exp_sv_blk, f"Opus P1-5 {tag_sv}: {r_sv_out}")
                if exp_sv_blk:
                    self.assertIn("during or after verification", str(r_sv_out.get("reason") or ""))
                subprocess.run("git reset --hard -q && git clean -fdq", shell=True, cwd=r_cp, env=env_base, check=True, capture_output=True)
                (r_cp / "docs").mkdir(exist_ok=True)
            # Opus P1-2 + Carbon P1-3: same-turn follow-up proposal allows approved c1 work, while pre-existing invalid c2 blocks python3 -c
            ov_r = td / "ov_stop"; (ov_r / "src/auth").mkdir(parents=True); (ov_r / "specs/auth").mkdir(parents=True)
            (ov_r / "specs/changes/c1/specs/auth").mkdir(parents=True); (ov_r / "specs/changes/c2/specs/pay").mkdir(parents=True)
            (ov_r / "src/auth/a.py").write_text("A=1\n"); (ov_r / "src/auth/d.py").write_text("D=1\n")
            (ov_r / "specs/index.md").write_text("# Specs\n- [auth](auth/spec.md)\n")
            (ov_r / "specs/auth/spec.md").write_text("# Auth\n\n## Purpose\nAuthentication and token lifecycle.\n\n## Requirements\n\n### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in.\n\n#### Scenario: S\n- **WHEN** x\n- **THEN** y\n")
            (ov_r / "specs/changes/c1/proposal.md").write_text("# C1\n\n## Why\nUpdate login token expiry handling cleanly across all web session endpoints.\n\n## What changes\n- auth\n\n## Non-goals\n- pay\n\n## Decisions needing sign-off\n- [x] [DEC-01] Approved\n")
            (ov_r / "specs/changes/c1/specs/auth/spec.md").write_text("## MODIFIED Requirements\n\n### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in strictly.\n\n#### Scenario: S\n- **WHEN** x\n- **THEN** y\n")
            (ov_r / "specs/changes/c1/tasks.md").write_text("## File Plan\n- [Modify] src/auth/*.py\n\n## 1. Impl\n- [ ] 1.1 Do [REQ-AUTH-001] — verify: pytest\n")
            (ov_r / "specs/changes/c2/proposal.md").write_text("# C2\n\n## Why\nMigrate payment gateway settlement currency handling across regional gateways.\n\n## What changes\n- pay\n\n## Non-goals\n- auth\n\n## Decisions needing sign-off\nNone\n")
            (ov_r / "specs/changes/c2/specs/pay/spec.md").write_text("## Purpose\nTBD\n\n## ADDED Requirements\n\n### Requirement: Bad\nNot normative.\n")
            (ov_r / "specs/changes/c2/tasks.md").write_text("## File Plan\n- [Modify] src/auth/d.py\n\n## 1. Impl\n- [ ] 1.1 Pay\n")
            subprocess.run("git init -q -b main && git add . && git commit -qm c0", shell=True, cwd=ov_r, env=env_base, check=True, capture_output=True)
            e_ov = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_ov_stop"))
            tp_ov = td / "tp_ov_stop.jsonl"
            py_mut_d = f"{py} -c \"open('src/auth/d.py','w').write('D=2\\\\n')\""
            tp_ov.write_text('{"type":"user","uuid":"u1","message":{"content":"go"}}\n', encoding="utf-8")
            _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(ov_r), "session_id": "sov", "transcript_path": str(tp_ov), "tool_name": "Bash", "tool_use_id": "b1", "tool_input": {"command": py_mut_d}}, ov_r, e_ov)
            (ov_r / "src/auth/d.py").write_text("D=2\n")
            tp_ov.write_text("\n".join(json.dumps(x) for x in [
                {"type": "user", "uuid": "u1", "message": {"content": "go"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": py_mut_d}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "content": ""}]}},
            ]) + "\n", encoding="utf-8")
            self.assertEqual(_inv(HOOK, {"hook_event_name": "Stop", "cwd": str(ov_r), "session_id": "sov", "transcript_path": str(tp_ov), "last_assistant_message": "Updated src/auth/d.py."}, ov_r, e_ov).get("decision"), "block")
            # Remove pre-existing invalid c2, finish approved c1, then draft same-turn c3 listing src/auth/a.py -> Stop ALLOW (Opus P1-2)
            subprocess.run("git reset --hard -q && git rm -rfq specs/changes/c2 && git commit -qm rm_c2", shell=True, cwd=ov_r, env=env_base, check=True, capture_output=True)
            e_ov2 = dict(env_base, TOOLKIT_GUARD_DIR=str(td / "g_ov_stop2"))
            tp_ov2 = td / "tp_ov_stop2.jsonl"
            rows_ov2: list[dict] = [{"type": "user", "uuid": "u1", "message": {"content": "finish c1 and draft c3"}}]
            c3_prop = "# C3\n\n## Why\nFollow-up token refresh improvement for auth sessions.\n\n## What changes\n- auth\n\n## Non-goals\n- pay\n\n## Decisions needing sign-off\n- [ ] [DEC-01] Refresh TTL?\n"
            c3_tasks = "## File Plan\n- [Modify] src/auth/a.py\n\n## 1. Impl\n- [ ] 1.1 Refresh [REQ-AUTH-001] — verify: pytest\n"
            for cid2, tn2, ti2 in (
                ("w1", "Write", {"file_path": str(ov_r / "src/auth/a.py"), "content": "A=2\n"}),
                ("b1", "Bash", {"command": "git add src/auth/a.py && git commit -qm c1_done"}),
                ("w2", "Write", {"file_path": str(ov_r / "specs/changes/c3/proposal.md"), "content": c3_prop}),
                ("w3", "Write", {"file_path": str(ov_r / "specs/changes/c3/tasks.md"), "content": c3_tasks}),
            ):
                tp_ov2.write_text("\n".join(json.dumps(x) for x in rows_ov2) + "\n", encoding="utf-8")
                self.assertEqual(_inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(ov_r), "session_id": "sov2", "transcript_path": str(tp_ov2), "tool_name": tn2, "tool_use_id": cid2, "tool_input": ti2}, ov_r, e_ov2), {})
                if tn2 == "Write":
                    p2 = Path(ti2["file_path"]); p2.parent.mkdir(parents=True, exist_ok=True); p2.write_text(ti2["content"], encoding="utf-8")
                else:
                    subprocess.run(ti2["command"], shell=True, cwd=ov_r, env=e_ov2, check=True, capture_output=True)
                rows_ov2 += [
                    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": cid2, "name": tn2, "input": ti2}]}},
                    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": cid2, "content": "ok"}]}},
                ]
            tp_ov2.write_text("\n".join(json.dumps(x) for x in rows_ov2) + "\n", encoding="utf-8")
            self.assertNotEqual(_inv(HOOK, {"hook_event_name": "Stop", "cwd": str(ov_r), "session_id": "sov2", "transcript_path": str(tp_ov2), "last_assistant_message": "Committed c1 and drafted c3 for sign-off."}, ov_r, e_ov2).get("decision"), "block")

            # Opus P2-4: sibling <repo>.git bare remote URL pull ALLOW
            sib_bare = td / "sibrepo.git"; sib_loc = td / "sibrepo"; sib_seed = td / "sibrepo_seed"
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(sib_bare)], env=env_base, check=True)
            (sib_seed / "src").mkdir(parents=True); (sib_seed / "tests").mkdir()
            (sib_seed / "src/a.py").write_text("A = 1\n"); (sib_seed / "tests/test_a.py").write_text("import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n")
            subprocess.run(f"git init -q -b main && git add . && git commit -qm c0 && git remote add origin {sib_bare} && git push -qu origin main", shell=True, cwd=sib_seed, env=env_base, check=True, capture_output=True)
            subprocess.run(["git", "clone", "-q", "-b", "main", str(sib_bare), str(sib_loc)], env=env_base, check=True)
            subprocess.run("echo 'A = 2' > src/a.py && git commit -qam c1 && git push -q origin main", shell=True, cwd=sib_seed, env=env_base, check=True, capture_output=True)
            self.assertNotEqual(_run(sib_loc, "sib_bare", [("Bash", ut), ("Bash", f"git pull -q --rebase {sib_bare}")], "Pulled sibling bare; all tests pass.")[0].get("decision"), "block")
            # Carbon P1-3 + P2-1: reftable HEAD/reflog & packed-refs/reftable stash OIDs
            rt_p = td / "rt_88"
            if subprocess.run(["git", "init", "-q", "-b", "main", "--ref-format=reftable", str(rt_p)], env=env_base, capture_output=True).returncode == 0:
                (rt_p / "a.txt").write_text("1\n", encoding="utf-8")
                subprocess.run("git add . && git commit -qm c1 && echo 2 > a.txt && git add . && git commit -qm c2 && echo 3 > a.txt && git stash -q", shell=True, cwd=rt_p, env=env_base, check=True, capture_output=True)
                import _harness_git as _hg_rt  # noqa: E402
                rt_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=rt_p, text=True).strip()
                self.assertEqual(_hg_rt.read_git_head_fast(rt_p), rt_head)
                self.assertGreaterEqual(_hg_rt._git_head_reflog_count(rt_p), 2)
                self.assertIn(rt_head, _hg_rt._git_worktree_turn_commit_shas(rt_p, 1))
                self.assertTrue(_hg_rt._git_stash_oids(rt_p))

    def test_long_session_multi_slice_archived_living_specs_and_archives_allow_and_tamper_blocks(self) -> None:
        """End-to-end S0 -> S1(spec-bearing) + S2(skip_specs) archived -> S7 active regression + 4 tamper controls."""
        guard_hook = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
        spec_script = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
        idx_script = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "check_indexes.py"

        def _inv(script: Path, payload: dict, cwd: Path, env: dict[str, str]) -> dict:
            p = subprocess.run([sys.executable, str(script)], input=json.dumps(payload), cwd=cwd, env=env, text=True, capture_output=True, check=True)
            return json.loads(p.stdout) if p.stdout.strip() else {}

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            repo = td / "ct_cap"
            (repo / "src").mkdir(parents=True)
            (repo / "tests").mkdir(parents=True)
            (repo / "specs/changes").mkdir(parents=True)
            (repo / "specs/index.md").write_text(
                "# Specs Index\n\n<!-- check-indexes:start -->\n| Capability | Spec |\n|---|---|\n<!-- check-indexes:end -->\n",
                encoding="utf-8",
            )
            (repo / "src/base.py").write_text("BASE = 1\n", encoding="utf-8")
            (repo / "tests/test_base.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(1, 1)\n",
                encoding="utf-8",
            )
            env_base = {**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@e.com", "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@e.com"}
            subprocess.run("git init -q -b main && git add . && git commit -qm s0_init", shell=True, cwd=repo, env=env_base, check=True, capture_output=True)

            env = {**env_base, "TOOLKIT_GUARD_DIR": str(td / "gdir")}
            sid = "sess-ct-long"
            tp = td / "ct.jsonl"
            tp.write_text(json.dumps({"type": "user", "uuid": "u0", "message": {"content": "start S0"}}) + "\n", encoding="utf-8")
            # Anchor session baseline_head at S0
            _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp), "tool_name": "Bash", "tool_input": {"command": "git status"}}, repo, env)

            # S1 (spec-bearing): created, implemented, merged, audited, indexed, archived, committed WITHOUT parent Stop persistence (e.g. subagent / compaction)
            s1 = repo / "specs/changes/s1-core-comparison"
            (s1 / "specs/comparison").mkdir(parents=True)
            (s1 / "proposal.md").write_text(
                "# S1 Core Comparison\n\n## Why\nAdd deterministic comparison metrics for multi-slice workflow.\n\n"
                "## What changes\n- Add comparison capability.\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n",
                encoding="utf-8",
            )
            (s1 / "specs/comparison/spec.md").write_text(
                "# Comparison (Delta)\n\n## Purpose\nCompare runs deterministically.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-CMP-001] Compare\nThe system SHALL compute deterministic deltas.\n\n"
                "#### Scenario: equal\n- **WHEN** inputs match\n- **THEN** delta is 0\n",
                encoding="utf-8",
            )
            (s1 / "tasks.md").write_text("## File Plan\n- [Create] `src/compare.py`\n\n## 1. Impl\n- [x] 1.1 Compare [REQ-CMP-001] — verify: unittest\n", encoding="utf-8")
            (repo / "src/compare.py").write_text("CMP = 1\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_script), "merge", str(s1), "--specs", str(repo / "specs"), "--write"], cwd=repo, check=True, capture_output=True)
            subprocess.run([sys.executable, str(spec_script), "audit", str(repo / "specs")], cwd=repo, check=True, capture_output=True)
            subprocess.run([sys.executable, str(idx_script), "--root", str(repo), "--sync"], cwd=repo, check=True, capture_output=True)
            s1_arch = repo / "specs/changes/archive/2026-12-25-s1-core-comparison"
            s1_arch.parent.mkdir(parents=True, exist_ok=True)
            s1.rename(s1_arch)
            subprocess.run("git add -A && git commit -qm s1_done", shell=True, cwd=repo, env=env_base, check=True, capture_output=True)

            # S2 (skip_specs hardening slice): created, implemented, guard-approved archive mv, committed WITHOUT Stop persistence
            s2 = repo / "specs/changes/s2-hardening"
            s2.mkdir(parents=True)
            (s2 / ".openspec.yaml").write_text("schema: spec-driven\nphase: approved\nskip_specs: true\n", encoding="utf-8")
            (s2 / "proposal.md").write_text(
                "# S2 Hardening\n\n## Why\nFix five concrete wiring bugs without changing observable contracts.\n\n"
                "## What changes\n- No spec delta: observable behaviour unchanged.\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n",
                encoding="utf-8",
            )
            (s2 / "tasks.md").write_text("## File Plan\n- [Create] `src/harden.py`\n\n## 1. Fix\n- [x] 1.1 Harden — verify: unittest\n", encoding="utf-8")
            (repo / "src/harden.py").write_text("HARD = 1\n", encoding="utf-8")
            mv_s2_cmd = "mv specs/changes/s2-hardening specs/changes/archive/2026-12-25-s2-hardening"
            self.assertEqual(
                _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp), "tool_name": "Bash", "tool_input": {"command": mv_s2_cmd}}, repo, env),
                {},
            )
            s2.rename(repo / "specs/changes/archive/2026-12-25-s2-hardening")
            subprocess.run("git add -A && git commit -qm s2_done", shell=True, cwd=repo, env=env_base, check=True, capture_output=True)

            # S7 (new active change after compaction): edit src/wiring.py, run unittest, claim pass — MUST ALLOW!
            s7 = repo / "specs/changes/s7-cloud-wiring"
            (s7 / "specs/wiring").mkdir(parents=True)
            (s7 / "proposal.md").write_text(
                "# S7 Cloud Wiring\n\n## Why\nWire real cloud implementation into production composition root.\n\n"
                "## What changes\n- Add wiring capability.\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n",
                encoding="utf-8",
            )
            (s7 / "specs/wiring/spec.md").write_text(
                "# Wiring (Delta)\n\n## Purpose\nProduction cloud backend wiring.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-WIR-001] Wire cloud\nThe system SHALL boot with real cloud adapter.\n\n"
                "#### Scenario: boot\n- **WHEN** service starts\n- **THEN** cloud adapter is active\n",
                encoding="utf-8",
            )
            (s7 / "tasks.md").write_text("## File Plan\n- [Create] `src/wiring.py`\n\n## 1. Impl\n- [x] 1.1 Wire [REQ-WIR-001] — verify: unittest\n", encoding="utf-8")
            subprocess.run("git add -A && git commit -qm s7_plan", shell=True, cwd=repo, env=env_base, check=True, capture_output=True)

            ut_cmd = f"{sys.executable} -m unittest discover -s tests -q"
            tp_s7 = td / "ct_post_compact.jsonl"
            tp_s7.write_text(json.dumps({"type": "user", "uuid": "u7", "message": {"content": "implement S7"}}) + "\n", encoding="utf-8")
            self.assertEqual(
                _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_s7), "tool_name": "Write", "tool_input": {"file_path": str(repo / "src/wiring.py"), "content": "WIRE = 1\n"}}, repo, env),
                {},
            )
            rows_s7 = [
                {"type": "user", "uuid": "u7", "message": {"content": "implement S7"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "w7", "name": "Write", "input": {"file_path": str(repo / "src/wiring.py"), "content": "WIRE = 1\n"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "w7", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t7", "name": "Bash", "input": {"command": ut_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t7", "content": "Ran 1 test\nOK"}]}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "Slice 7 implemented; all tests pass."}]}},
            ]
            (repo / "src/wiring.py").write_text("WIRE = 1\n", encoding="utf-8")
            tp_s7.write_text("\n".join(json.dumps(x) for x in rows_s7) + "\n", encoding="utf-8")
            res_s7 = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_s7), "last_assistant_message": "Slice 7 implemented; all tests pass."}, repo, env)
            self.assertNotEqual(res_s7.get("decision"), "block", f"Archived S1/S2 living specs or archives falsely blocked S7: {res_s7}")

            # Negative Control 1: 1-byte tamper of S1's living spec during S7 MUST BLOCK!
            s1_liv = repo / "specs/comparison/spec.md"
            orig_s1_liv = s1_liv.read_text(encoding="utf-8")
            s1_liv.write_text(orig_s1_liv + "\n", encoding="utf-8")
            res_t1 = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_s7), "last_assistant_message": "Checked."}, repo, env)
            self.assertEqual(res_t1.get("decision"), "block", f"Tampered archived living spec escaped: {res_t1}")
            self.assertIn("specs/comparison/spec.md", str(res_t1.get("reason") or ""))
            s1_liv.write_text(orig_s1_liv, encoding="utf-8")

            # Negative Control 2: Forging a brand-new fake archive directly without an active change MUST BLOCK!
            fake_arch = repo / "specs/changes/archive/2026-12-25-fake-bypass"
            fake_arch.mkdir(parents=True)
            (fake_arch / ".openspec.yaml").write_text("schema: spec-driven\nskip_specs: true\n", encoding="utf-8")
            (fake_arch / "proposal.md").write_text("# Fake\n\n## Why\nFake.\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (fake_arch / "tasks.md").write_text("- [x] 1.1 fake\n", encoding="utf-8")
            res_t2 = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_s7), "last_assistant_message": "Checked."}, repo, env)
            self.assertEqual(res_t2.get("decision"), "block", f"Forged archive escaped: {res_t2}")
            self.assertIn("Revert archive tampering", str(res_t2.get("reason") or ""))
            import shutil
            shutil.rmtree(fake_arch)

            # Negative Control 3: Tampering inside already-reconciled S1 archive MUST BLOCK!
            s1_prop = s1_arch / "proposal.md"
            orig_s1_prop = s1_prop.read_text(encoding="utf-8")
            s1_prop.write_text(orig_s1_prop + "\n<!-- tampered -->\n", encoding="utf-8")
            res_t3 = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_s7), "last_assistant_message": "Checked."}, repo, env)
            self.assertEqual(res_t3.get("decision"), "block", f"Tampered reconciled archive escaped: {res_t3}")
            self.assertIn("Revert archive tampering", str(res_t3.get("reason") or ""))
            s1_prop.write_text(orig_s1_prop, encoding="utf-8")

            # Negative Control 4: Merging S7 WITHOUT audit/index check STILL triggers ARCHIVE_AUDIT_REASON; audit alone without check_indexes STILL blocks; both together ALLOW!
            subprocess.run([sys.executable, str(spec_script), "merge", str(s7), "--specs", str(repo / "specs"), "--write"], cwd=repo, check=True, capture_output=True)
            tp_s7_next = td / "ct_s7_next.jsonl"
            tp_s7_next.write_text(
                json.dumps({"type": "user", "uuid": "u8", "message": {"content": "status?"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n",
                encoding="utf-8",
            )
            res_t4a = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_s7_next), "last_assistant_message": "All tests pass."}, repo, env)
            self.assertEqual(res_t4a.get("decision"), "block", f"Un-audited S7 merge escaped: {res_t4a}")
            self.assertIn("spec_check.py audit", str(res_t4a.get("reason") or ""))

            subprocess.run([sys.executable, str(spec_script), "audit", str(repo / "specs")], cwd=repo, check=True, capture_output=True)
            res_t4b = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_s7_next), "last_assistant_message": "All tests pass."}, repo, env)
            self.assertEqual(res_t4b.get("decision"), "block", f"Un-indexed S7 merge escaped: {res_t4b}")
            self.assertIn("check_indexes.py", str(res_t4b.get("reason") or ""))

            subprocess.run([sys.executable, str(idx_script), "--root", str(repo), "--sync"], cwd=repo, check=True, capture_output=True)
            res_t4c = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_s7_next), "last_assistant_message": "All tests pass."}, repo, env)
            self.assertNotEqual(res_t4c.get("decision"), "block", f"Properly merged+audited+indexed S7 falsely blocked: {res_t4c}")

    def test_3372e16_dual_audit_all_p1_p2_and_50_slice_perf(self) -> None:
        """End-to-end regressions for all 8 deduplicated 3372e16 Opus High + Carbon High P1s & P2s + 50-slice <1.5s perf gate."""
        import shutil
        import time
        import claim_check as _cc_33
        guard_hook = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
        spec_script = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
        idx_script = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "check_indexes.py"

        def _inv(script: Path, payload: dict, cwd: Path, env: dict[str, str]) -> dict:
            p = subprocess.run([sys.executable, str(script)], input=json.dumps(payload), cwd=cwd, env=env, text=True, capture_output=True, check=True)
            return json.loads(p.stdout) if p.stdout.strip() else {}

        env_base = {**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@e.com", "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@e.com"}
        ut_cmd = f"{sys.executable} -m unittest discover -s tests -q"

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)

            # 1) Opus P2-2: `cd specs/changes && mv ...` & `git -C specs/changes mv ...` recognized by _archive_segment_kind
            self.assertEqual(_cc_33._archive_segment_kind("mv s1 archive/2026-12-25-s1", cwd=td / "repo/specs/changes"), "mv")
            self.assertEqual(_cc_33._archive_segment_kind("git -C specs/changes mv s1 archive/2026-12-25-s1", cwd=td / "repo"), "mv")

            # 2) Carbon P1-1 + Opus P2-3 (skip_specs archive & committed merge+audit+index archive) + Carbon P1-2 (subagent skip_specs archive)
            #    + Carbon P1-3 / Opus P1-2 (archived_approved_fp temporal binding A1/A2/A3) + Opus P2-1 (uncommitted archive + compaction)
            repo = td / "r_main"
            (repo / "src").mkdir(parents=True); (repo / "tests").mkdir(parents=True); (repo / "specs/changes").mkdir(parents=True)
            (repo / "specs/index.md").write_text("# Specs Index\n\n<!-- check-indexes:start -->\n| Capability | Spec |\n|---|---|\n<!-- check-indexes:end -->\n", encoding="utf-8")
            (repo / "src/compare.py").write_text("CMP = 0\n", encoding="utf-8")
            (repo / "src/a2.py").write_text("A2 = 0\n", encoding="utf-8")
            (repo / "src/wiring.py").write_text("W = 0\n", encoding="utf-8")
            (repo / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
            (repo / "tests/test_ok.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(1, 1)\n", encoding="utf-8")
            subprocess.run("git init -q -b main && git add . && git commit -qm s0", shell=True, cwd=repo, env=env_base, check=True, capture_output=True)

            env = {**env_base, "TOOLKIT_GUARD_DIR": str(td / "g_main")}
            sid = "parent-p1"
            tp0 = td / "tp0.jsonl"; tp0.write_text(json.dumps({"type": "user", "uuid": "u0", "message": {"content": "start"}}) + "\n", encoding="utf-8")
            _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp0), "tool_name": "Bash", "tool_input": {"command": "git status"}}, repo, env)

            # 2a) skip_specs: true hardening slice archived in main turn WITHOUT running spec_check.py audit -> MUST ALLOW (Carbon P1-1 Case A + Opus P2-3)
            s_hard = repo / "specs/changes/s-hard"
            s_hard.mkdir(parents=True)
            (s_hard / ".openspec.yaml").write_text("schema: spec-driven\nphase: approved\nskip_specs: true\n", encoding="utf-8")
            (s_hard / "proposal.md").write_text("# Harden\n\n## Why\nFix concrete wiring bug without contract delta.\n\n## What changes\n- No spec delta.\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (s_hard / "tasks.md").write_text("## File Plan\n- [Modify] `src/compare.py`\n- [Modify] `src/a2.py`\n- [Modify] `Dockerfile`\n\n## 1. Fix\n- [x] 1.1 Fix — verify: unittest\n", encoding="utf-8")
            subprocess.run("git add -A && git commit -qm plan_hard", shell=True, cwd=repo, env=env_base, check=True, capture_output=True)
            (repo / "src/compare.py").write_text("CMP = 1\n", encoding="utf-8")
            (repo / "src/a2.py").write_text("A2 = 1\n", encoding="utf-8")
            (repo / "Dockerfile").write_text("FROM python:3.12-slim\n", encoding="utf-8")
            mv_hard = "mv specs/changes/s-hard specs/changes/archive/2026-12-25-s-hard"
            tp_hard = td / "tp_hard.jsonl"; tp_hard.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "ship hard"}}) + "\n", encoding="utf-8")
            self.assertEqual(_inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_hard), "tool_name": "Bash", "tool_input": {"command": mv_hard}}, repo, env), {})
            (repo / "specs/changes/archive").mkdir(parents=True, exist_ok=True)
            s_hard.rename(repo / "specs/changes/archive/2026-12-25-s-hard")
            subprocess.run("git add -A && git commit -qm ship_hard", shell=True, cwd=repo, env=env_base, check=True, capture_output=True)
            tp_hard.write_text("\n".join(json.dumps(x) for x in [
                {"type": "user", "uuid": "u1", "message": {"content": "ship hard"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": ut_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "Ran 1 test\nOK"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "m1", "name": "Bash", "input": {"command": mv_hard}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "m1", "content": ""}]}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "Hardening archived; all tests pass."}]}},
            ]) + "\n", encoding="utf-8")
            r_hard = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_hard), "last_assistant_message": "Hardening archived; all tests pass."}, repo, env)
            self.assertNotEqual(r_hard.get("decision"), "block", f"Carbon P1-1 Case A skip_specs archive falsely blocked: {r_hard}")

            # 2b) Carbon P1-2: Subagent (distinct child session_id) archives a skip_specs slice -> parent Stop MUST ALLOW!
            tp_sub = td / "tp_sub.jsonl"; tp_sub.write_text(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "delegate s2"}}) + "\n", encoding="utf-8")
            _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_sub), "tool_name": "Agent", "tool_input": {"prompt": "do s2"}}, repo, env)
            s_sub = repo / "specs/changes/s-sub"
            s_sub.mkdir(parents=True)
            (s_sub / ".openspec.yaml").write_text("schema: spec-driven\nphase: approved\nskip_specs: true\n", encoding="utf-8")
            (s_sub / "proposal.md").write_text("# Sub\n\n## Why\nSubagent hardening slice.\n\n## What changes\n- No spec delta.\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (s_sub / "tasks.md").write_text("## File Plan\n- [Create] `src/sub.py`\n\n## 1. Fix\n- [x] 1.1 Sub — verify: unittest\n", encoding="utf-8")
            (repo / "src/sub.py").write_text("SUB = 1\n", encoding="utf-8")
            mv_sub = "mv specs/changes/s-sub specs/changes/archive/2026-12-25-s-sub"
            self.assertEqual(_inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "child-session-99", "transcript_path": str(tp_sub), "tool_name": "Bash", "tool_input": {"command": mv_sub}}, repo, env), {})
            s_sub.rename(repo / "specs/changes/archive/2026-12-25-s-sub")
            subprocess.run("git add -A && git commit -qm sub_done", shell=True, cwd=repo, env=env_base, check=True, capture_output=True)
            tp_sub.write_text("\n".join(json.dumps(x) for x in [
                {"type": "user", "uuid": "u2", "message": {"content": "delegate s2"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": ut_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t2", "content": "Ran 1 test\nOK"}]}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "Subagent finished; all tests pass."}]}},
            ]) + "\n", encoding="utf-8")
            r_sub = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_sub), "last_assistant_message": "Subagent finished; all tests pass."}, repo, env)
            self.assertNotEqual(r_sub.get("decision"), "block", f"Carbon P1-2 subagent skip_specs archive deadlocked parent: {r_sub}")

            # 2c) Carbon P1-3 / Opus P1-2: Mutating previously archived S1 files (Dockerfile, src/compare.py, src/a2.py) via python3 -c MUST BLOCK in A2 (Tier 0), A1 (active S7), and A3 (same-turn open DEC-01)!
            # Sub-case A2: 0 active changes, mutate archived Dockerfile + 2 archived files -> BLOCK!
            (repo / "src/compare.py").write_text("CMP = 99\n", encoding="utf-8")
            (repo / "Dockerfile").write_text("FROM python:3.13\n", encoding="utf-8")
            tp_a2 = td / "tp_a2.jsonl"
            tp_a2.write_text("\n".join(json.dumps(x) for x in [
                {"type": "user", "uuid": "ua2", "message": {"content": "tweak"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "p1", "name": "Bash", "input": {"command": f"{sys.executable} -c pass && {ut_cmd}"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "p1", "content": "Ran 1 test\nOK"}]}},
            ]) + "\n", encoding="utf-8")
            r_a2 = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_a2), "last_assistant_message": "All tests pass."}, repo, env)
            self.assertEqual(r_a2.get("decision"), "block", f"P1-3 A2 post-archive Dockerfile mutation escaped: {r_a2}")
            subprocess.run("git checkout -- src/compare.py Dockerfile", shell=True, cwd=repo, env=env_base, check=True, capture_output=True)

            # Sub-case A3: Same-turn unapproved proposal listing archived src/compare.py + mutating it -> BLOCK!
            s_unapp = repo / "specs/changes/s-unapp"
            s_unapp.mkdir(parents=True)
            (s_unapp / "proposal.md").write_text("# Unapp\n\n## Why\nNeeds human sign-off first.\n\n## What changes\n- compare\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\n- [ ] [DEC-01] Approve?\n", encoding="utf-8")
            (s_unapp / "tasks.md").write_text("## File Plan\n- [Modify] `src/compare.py`\n\n## 1. Impl\n- [ ] 1.1 Wait\n", encoding="utf-8")
            (repo / "src/compare.py").write_text("CMP = 77\n", encoding="utf-8")
            tp_a3 = td / "tp_a3.jsonl"
            tp_a3.write_text(json.dumps({"type": "user", "uuid": "ua3", "message": {"content": "draft"}}) + "\n", encoding="utf-8")
            r_a3 = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_a3), "last_assistant_message": "Drafted s-unapp for sign-off."}, repo, env)
            self.assertEqual(r_a3.get("decision"), "block", f"P1-3 A3 same-turn DEC-01 mutation of archived file escaped: {r_a3}")
            shutil.rmtree(s_unapp)
            subprocess.run("git checkout -- src/compare.py", shell=True, cwd=repo, env=env_base, check=True, capture_output=True)

            # Sub-case A1: Active approved S7 (listing ONLY src/wiring.py) mutating archived src/compare.py -> BLOCK!
            s7 = repo / "specs/changes/s7-only-wiring"
            (s7 / "specs/wiring").mkdir(parents=True)
            (s7 / "proposal.md").write_text("# S7\n\n## Why\nWire real production cloud adapter cleanly into the service startup composition root.\n\n## What changes\n- wiring\n\n## Non-goals\n- compare\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (s7 / "specs/wiring/spec.md").write_text("# Wiring (Delta)\n\n## Purpose\nWiring.\n\n## ADDED Requirements\n\n### Requirement: [REQ-W-001] Wire\nThe system SHALL wire.\n\n#### Scenario: ok\n- **WHEN** boot\n- **THEN** wired\n", encoding="utf-8")
            (s7 / "tasks.md").write_text("## File Plan\n- [Modify] `src/wiring.py`\n\n## 1. Impl\n- [ ] 1.1 Wire [REQ-W-001] — verify: unittest\n", encoding="utf-8")
            subprocess.run("git add -A && git commit -qm plan_s7", shell=True, cwd=repo, env=env_base, check=True, capture_output=True)
            tp_a1 = td / "tp_a1.jsonl"; tp_a1.write_text(json.dumps({"type": "user", "uuid": "ua1", "message": {"content": "s7"}}) + "\n", encoding="utf-8")
            _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_a1), "tool_name": "Write", "tool_input": {"file_path": str(repo / "src/wiring.py"), "content": "W = 1\n"}}, repo, env)
            (repo / "src/wiring.py").write_text("W = 1\n", encoding="utf-8")
            (repo / "src/compare.py").write_text("CMP = 88\n", encoding="utf-8")
            tp_a1.write_text("\n".join(json.dumps(x) for x in [
                {"type": "user", "uuid": "ua1", "message": {"content": "s7"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t3", "name": "Bash", "input": {"command": ut_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t3", "content": "Ran 1 test\nOK"}]}},
            ]) + "\n", encoding="utf-8")
            r_a1 = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_a1), "last_assistant_message": "All tests pass."}, repo, env)
            self.assertEqual(r_a1.get("decision"), "block", f"P1-3 A1 unlisted edit of archived file during S7 escaped: {r_a1}")
            subprocess.run("git checkout -- src/compare.py", shell=True, cwd=repo, env=env_base, check=True, capture_output=True)

            # 3) Carbon P1-4 + Opus P2-4: `--collection docs/adr` and single-file `audit <other>` MUST BLOCK and NOT poison!
            (repo / "docs/adr").mkdir(parents=True)
            (repo / "docs/adr/index.md").write_text("# ADR Index\n\n<!-- check-indexes:start -->\n| Record | File |\n|---|---|\n<!-- check-indexes:end -->\n", encoding="utf-8")
            (repo / "specs/auth").mkdir(parents=True)
            (repo / "specs/auth/spec.md").write_text("# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n### Requirement: [REQ-A-001] Login\nThe system SHALL login.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n", encoding="utf-8")
            subprocess.run([sys.executable, str(idx_script), "--root", str(repo), "--sync"], cwd=repo, check=True, capture_output=True)
            subprocess.run("git add -A && git commit -qm add_adr_auth", shell=True, cwd=repo, env=env_base, check=True, capture_output=True)
            # Merge s7 (creates specs/wiring/spec.md, leaving specs/index.md missing wiring!), audit specs, run check_indexes --collection docs/adr
            subprocess.run([sys.executable, str(spec_script), "merge", str(s7), "--specs", str(repo / "specs"), "--write"], cwd=repo, check=True, capture_output=True)
            subprocess.run([sys.executable, str(spec_script), "audit", str(repo / "specs")], cwd=repo, check=True, capture_output=True)
            subprocess.run([sys.executable, str(idx_script), "--root", str(repo), "--collection", "docs/adr"], cwd=repo, check=True, capture_output=True)
            tp_c1 = td / "tp_c1.jsonl"
            tp_c1.write_text("\n".join(json.dumps(x) for x in [
                {"type": "user", "uuid": "uc1", "message": {"content": "merge s7"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "m7", "name": "Bash", "input": {"command": f"python3 {spec_script} merge specs/changes/s7-only-wiring --specs specs --write && python3 {spec_script} audit specs && python3 {idx_script} --root . --collection docs/adr"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "m7", "content": "OK"}]}},
            ]) + "\n", encoding="utf-8")
            r_c1_neutral = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_c1), "last_assistant_message": "Merged and checked."}, repo, env)
            self.assertNotEqual(r_c1_neutral.get("decision"), "block")
            r_c1 = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_c1), "last_assistant_message": "Merge complete; all checks pass."}, repo, env)
            self.assertEqual(r_c1.get("decision"), "block", f"Carbon P1-4 C1 --collection docs/adr bypassed specs/index.md gate: {r_c1}")

            # Case C2: Malformed specs/wiring/spec.md + single-file `audit specs/auth/spec.md` MUST BLOCK!
            orig_w_liv = (repo / "specs/wiring/spec.md").read_text(encoding="utf-8")
            (repo / "specs/wiring/spec.md").write_text("# Wiring\n\n## Purpose\nTBD\n\n## ADDED Requirements\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_script), "audit", str(repo / "specs/auth/spec.md")], cwd=repo, check=True, capture_output=True)
            subprocess.run([sys.executable, str(idx_script), "--root", str(repo), "--sync"], cwd=repo, check=True, capture_output=True)
            tp_c2 = td / "tp_c2.jsonl"
            tp_c2.write_text("\n".join(json.dumps(x) for x in [
                {"type": "user", "uuid": "uc2", "message": {"content": "audit auth"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "a7", "name": "Bash", "input": {"command": f"python3 {spec_script} audit specs/auth/spec.md && python3 {idx_script} --root . --sync"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a7", "content": "OK"}]}},
            ]) + "\n", encoding="utf-8")
            r_c2 = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_c2), "last_assistant_message": "Audit is clean."}, repo, env)
            self.assertEqual(r_c2.get("decision"), "block", f"Carbon P1-4 C2 single-file audit bypassed malformed living spec: {r_c2}")

            # Restore valid wiring spec, run full audit + index + commit (Carbon P1-1 Case B: committed merge+audit+index -> archive in next turn MUST ALLOW!)
            (repo / "specs/wiring/spec.md").write_text(orig_w_liv, encoding="utf-8")
            (s7 / "tasks.md").write_text("## File Plan\n- [Modify] `src/wiring.py`\n\n## 1. Impl\n- [x] 1.1 Wire [REQ-W-001] — verify: unittest\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_script), "audit", str(repo / "specs")], cwd=repo, check=True, capture_output=True)
            subprocess.run([sys.executable, str(idx_script), "--root", str(repo), "--sync"], cwd=repo, check=True, capture_output=True)
            subprocess.run("git add -A && git commit -qm merged_s7", shell=True, cwd=repo, env=env_base, check=True, capture_output=True)
            mv_s7 = "mv specs/changes/s7-only-wiring specs/changes/archive/2026-12-25-s7-only-wiring"
            tp_cb = td / "tp_cb.jsonl"; tp_cb.write_text(json.dumps({"type": "user", "uuid": "ucb", "message": {"content": "archive s7"}}) + "\n", encoding="utf-8")
            self.assertEqual(_inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_cb), "tool_name": "Bash", "tool_input": {"command": mv_s7}}, repo, env), {})
            s7.rename(repo / "specs/changes/archive/2026-12-25-s7-only-wiring")
            subprocess.run("git add -A && git commit -qm arch_s7", shell=True, cwd=repo, env=env_base, check=True, capture_output=True)
            tp_cb.write_text("\n".join(json.dumps(x) for x in [
                {"type": "user", "uuid": "ucb", "message": {"content": "archive s7"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "mcb", "name": "Bash", "input": {"command": mv_s7}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "mcb", "content": ""}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "tcb", "name": "Bash", "input": {"command": ut_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tcb", "content": "Ran 1 test\nOK"}]}},
            ]) + "\n", encoding="utf-8")
            r_cb = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(repo), "session_id": sid, "transcript_path": str(tp_cb), "last_assistant_message": "Archived S7; all tests pass."}, repo, env)
            self.assertNotEqual(r_cb.get("decision"), "block", f"Carbon P1-1 Case B committed merge+audit+index archive falsely blocked: {r_cb}")

            # 4) Carbon P1-5: 50 archived slices Stop latency MUST stay < 1.5s AND ALLOW cleanly!
            r50 = td / "r50"
            (r50 / "src").mkdir(parents=True); (r50 / "tests").mkdir(parents=True); (r50 / "specs/changes/archive").mkdir(parents=True)
            (r50 / "specs/index.md").write_text("# Specs Index\n\n<!-- check-indexes:start -->\n| Capability | Spec |\n|---|---|\n<!-- check-indexes:end -->\n", encoding="utf-8")
            (r50 / "tests/test_ok.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(1, 1)\n", encoding="utf-8")
            subprocess.run("git init -q -b main && git add . && git commit -qm s0", shell=True, cwd=r50, env=env_base, check=True, capture_output=True)
            env50 = {**env_base, "TOOLKIT_GUARD_DIR": str(td / "g50")}
            tp50 = td / "tp50.jsonl"; tp50.write_text(json.dumps({"type": "user", "uuid": "u0", "message": {"content": "start"}}) + "\n", encoding="utf-8")
            _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(r50), "session_id": "s50", "transcript_path": str(tp50), "tool_name": "Bash", "tool_input": {"command": "git status"}}, r50, env50)
            _sc50 = _cc_33._load_spec_check()
            assert _sc50 is not None
            for idx_i in range(50):
                ch_i = r50 / f"specs/changes/s{idx_i:02d}"
                (ch_i / f"specs/cap-{idx_i:02d}").mkdir(parents=True)
                (ch_i / "proposal.md").write_text(f"# S{idx_i:02d}\n\n## Why\nDeliver multi-slice capability {idx_i:02d} cleanly for large-session receipt latency benchmarking.\n\n## What changes\n- cap-{idx_i:02d}\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
                (ch_i / f"specs/cap-{idx_i:02d}/spec.md").write_text(f"# Cap {idx_i:02d}\n\n## Purpose\nCap {idx_i:02d}.\n\n## ADDED Requirements\n\n### Requirement: [REQ-C{idx_i:02d}-001] Rule\nThe system SHALL handle {idx_i:02d}.\n\n#### Scenario: ok\n- **WHEN** run\n- **THEN** ok\n", encoding="utf-8")
                (ch_i / "tasks.md").write_text(f"## File Plan\n- [Create] `src/s{idx_i:02d}.py`\n\n## 1. Impl\n- [x] 1.1 Deliver [REQ-C{idx_i:02d}-001] — verify: unittest\n", encoding="utf-8")
                (r50 / f"src/s{idx_i:02d}.py").write_text(f"V = {idx_i}\n", encoding="utf-8")
                _sc50.merge_change(ch_i, r50 / "specs", write=True, retire=set())
                ch_i.rename(r50 / f"specs/changes/archive/2026-12-25-s{idx_i:02d}")
            self.assertEqual(_sc50.main(["audit", str(r50 / "specs")]), 0)
            subprocess.run([sys.executable, str(idx_script), "--root", str(r50), "--sync"], cwd=r50, check=True, capture_output=True)
            subprocess.run("git add -A && git commit -qm fifty_slices", shell=True, cwd=r50, env=env_base, check=True, capture_output=True)
            tp50.write_text("\n".join(json.dumps(x) for x in [
                {"type": "user", "uuid": "u50", "message": {"content": "verify"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t50", "name": "Bash", "input": {"command": ut_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t50", "content": "Ran 1 test\nOK"}]}},
            ]) + "\n", encoding="utf-8")
            t0 = time.monotonic()
            r50_out = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r50), "session_id": "s50", "transcript_path": str(tp50), "last_assistant_message": "All tests pass."}, r50, env50)
            dt50 = time.monotonic() - t0
            self.assertNotEqual(r50_out.get("decision"), "block", f"50 archived slices blocked: {r50_out}")
            self.assertLess(dt50, 1.5, f"Carbon P1-5 50-slice Stop exceeded 1.5s budget: {dt50:.2f}s")

            # 5) Opus P1-1 (git worktree merge into main while S4 active -> ALLOW) + Opus P1-3 (rollback living spec to S1 SHA -> BLOCK) + Opus P2-1 (uncommitted archive + compaction -> ALLOW)
            rw_main = td / "rw_main"
            rw_feat = td / "rw_feat"
            (rw_main / "src").mkdir(parents=True); (rw_main / "tests").mkdir(parents=True); (rw_main / "specs/changes").mkdir(parents=True)
            (rw_main / "specs/index.md").write_text("# Specs Index\n\n<!-- check-indexes:start -->\n| Capability | Spec |\n|---|---|\n<!-- check-indexes:end -->\n", encoding="utf-8")
            (rw_main / "tests/test_ok.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(1, 1)\n", encoding="utf-8")
            subprocess.run("git init -q -b main && git add . && git commit -qm s0", shell=True, cwd=rw_main, env=env_base, check=True, capture_output=True)
            env_w = {**env_base, "TOOLKIT_GUARD_DIR": str(td / "gw")}
            tp_w = td / "tp_w.jsonl"; tp_w.write_text(json.dumps({"type": "user", "uuid": "u0", "message": {"content": "start"}}) + "\n", encoding="utf-8")
            _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(rw_main), "session_id": "sw", "transcript_path": str(tp_w), "tool_name": "Bash", "tool_input": {"command": "git status"}}, rw_main, env_w)

            # Create linked worktree feat, complete S1 (single commit), merge into main while S4 active on main!
            subprocess.run(["git", "worktree", "add", "-q", "-b", "feat", str(rw_feat)], cwd=rw_main, env=env_base, check=True, capture_output=True)
            ch_f1 = rw_feat / "specs/changes/s1-wt"
            (ch_f1 / "specs/cmp").mkdir(parents=True)
            (ch_f1 / "proposal.md").write_text("# S1 WT\n\n## Why\nDeliver comparison slice in a linked git worktree before merging back to main.\n\n## What changes\n- cmp\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (ch_f1 / "specs/cmp/spec.md").write_text("# Cmp\n\n## Purpose\nCompare.\n\n## ADDED Requirements\n\n### Requirement: [REQ-C-001] Cmp\nThe system SHALL compare v1.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** v1\n", encoding="utf-8")
            (ch_f1 / "tasks.md").write_text("## File Plan\n- [Create] `src/wt_cmp.py`\n\n## 1. Impl\n- [x] 1.1 Cmp [REQ-C-001] — verify: unittest\n", encoding="utf-8")
            (rw_feat / "src").mkdir(parents=True, exist_ok=True)
            (rw_feat / "src/wt_cmp.py").write_text("WT = 1\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_script), "merge", str(ch_f1), "--specs", str(rw_feat / "specs"), "--write"], cwd=rw_feat, check=True, capture_output=True)
            subprocess.run([sys.executable, str(spec_script), "audit", str(rw_feat / "specs")], cwd=rw_feat, check=True, capture_output=True)
            subprocess.run([sys.executable, str(idx_script), "--root", str(rw_feat), "--sync"], cwd=rw_feat, check=True, capture_output=True)
            (rw_feat / "specs/changes/archive").mkdir(parents=True, exist_ok=True)
            ch_f1.rename(rw_feat / "specs/changes/archive/2026-12-25-s1-wt")
            subprocess.run("git add -A && git commit -qm wt_s1", shell=True, cwd=rw_feat, env=env_base, check=True, capture_output=True)

            # Active S4 on main + merge feat -> MUST ALLOW (Opus P1-1)!
            s4_w = rw_main / "specs/changes/s4-main"
            (s4_w / "specs/s4").mkdir(parents=True)
            (s4_w / "proposal.md").write_text("# S4 Main\n\n## Why\nActive slice on main while merging finished worktree branch feat.\n\n## What changes\n- s4\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (s4_w / "specs/s4/spec.md").write_text("# S4\n\n## Purpose\nS4.\n\n## ADDED Requirements\n\n### Requirement: [REQ-S4-001] S4\nThe system SHALL run s4.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n", encoding="utf-8")
            (s4_w / "tasks.md").write_text("## File Plan\n- [Create] `src/s4.py`\n\n## 1. Impl\n- [ ] 1.1 S4 [REQ-S4-001] — verify: unittest\n", encoding="utf-8")
            subprocess.run("git add -A && git commit -qm plan_s4 && git merge -q --no-edit feat", shell=True, cwd=rw_main, env=env_base, check=True, capture_output=True)
            tp_w1 = td / "tp_w1.jsonl"
            tp_w1.write_text("\n".join(json.dumps(x) for x in [
                {"type": "user", "uuid": "uw1", "message": {"content": "merge feat"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "tw1", "name": "Bash", "input": {"command": ut_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tw1", "content": "Ran 1 test\nOK"}]}},
            ]) + "\n", encoding="utf-8")
            r_wt = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(rw_main), "session_id": "sw", "transcript_path": str(tp_w1), "last_assistant_message": "Merged feat; all tests pass."}, rw_main, env_w)
            self.assertNotEqual(r_wt.get("decision"), "block", f"Opus P1-1 worktree merge blocked: {r_wt}")

            # Opus P1-3: S2 updates specs/cmp/spec.md from v1 -> v2, archived; then rolling back specs/cmp/spec.md to v1 SHA MUST BLOCK!
            v1_cmp = (rw_main / "specs/cmp/spec.md").read_text(encoding="utf-8")
            ch_f2 = rw_main / "specs/changes/s2-cmp"
            (ch_f2 / "specs/cmp").mkdir(parents=True)
            (ch_f2 / "proposal.md").write_text("# S2 Cmp\n\n## Why\nUpgrade comparison requirement from v1 to v2 so old SHA is superseded.\n\n## What changes\n- cmp v2\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (ch_f2 / "specs/cmp/spec.md").write_text("# Cmp\n\n## MODIFIED Requirements\n\n### Requirement: [REQ-C-001] Cmp\nThe system SHALL compare v2.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** v2\n", encoding="utf-8")
            (ch_f2 / "tasks.md").write_text("## File Plan\n- [Modify] `src/wt_cmp.py`\n\n## 1. Impl\n- [x] 1.1 Cmp [REQ-C-001] — verify: unittest\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_script), "merge", str(ch_f2), "--specs", str(rw_main / "specs"), "--write"], cwd=rw_main, check=True, capture_output=True)
            subprocess.run([sys.executable, str(spec_script), "audit", str(rw_main / "specs")], cwd=rw_main, check=True, capture_output=True)
            subprocess.run([sys.executable, str(idx_script), "--root", str(rw_main), "--sync"], cwd=rw_main, check=True, capture_output=True)
            ch_f2.rename(rw_main / "specs/changes/archive/2026-12-25-s2-cmp")
            subprocess.run("git add -A && git commit -qm s2_done", shell=True, cwd=rw_main, env=env_base, check=True, capture_output=True)
            # Roll back specs/cmp/spec.md to superseded S1 v1 text while S4 is active -> MUST BLOCK!
            (rw_main / "specs/cmp/spec.md").write_text(v1_cmp, encoding="utf-8")
            r_rb = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(rw_main), "session_id": "sw", "transcript_path": str(tp_w1), "last_assistant_message": "Checked."}, rw_main, env_w)
            self.assertEqual(r_rb.get("decision"), "block", f"Opus P1-3 silent rollback to S1 living spec SHA escaped: {r_rb}")
            subprocess.run("git checkout -- specs/cmp/spec.md", shell=True, cwd=rw_main, env=env_base, check=True, capture_output=True)

            # Opus P2-1: Uncommitted archived slice + compaction -> next active slice touching only src/s4.py ALLOWS!
            s_unc = rw_main / "specs/changes/s-unc"
            s_unc.mkdir(parents=True)
            (s_unc / ".openspec.yaml").write_text("schema: spec-driven\nphase: approved\nskip_specs: true\n", encoding="utf-8")
            (s_unc / "proposal.md").write_text("# Uncommitted\n\n## Why\nArchive hardening slice without committing yet before context compaction.\n\n## What changes\n- No spec delta.\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (s_unc / "tasks.md").write_text("## File Plan\n- [Create] `src/unc.py`\n\n## 1. Impl\n- [x] 1.1 Unc — verify: unittest\n", encoding="utf-8")
            (rw_main / "src/unc.py").write_text("UNC = 1\n", encoding="utf-8")
            mv_unc = "mv specs/changes/s-unc specs/changes/archive/2026-12-25-s-unc"
            self.assertEqual(_inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(rw_main), "session_id": "sw", "transcript_path": str(tp_w1), "tool_name": "Bash", "tool_input": {"command": mv_unc}}, rw_main, env_w), {})
            s_unc.rename(rw_main / "specs/changes/archive/2026-12-25-s-unc")
            # Do NOT commit! Start compacted next turn editing ONLY src/s4.py -> MUST ALLOW!
            tp_w2 = td / "tp_w2.jsonl"; tp_w2.write_text(json.dumps({"type": "user", "uuid": "uw2", "message": {"content": "s4"}}) + "\n", encoding="utf-8")
            _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(rw_main), "session_id": "sw", "transcript_path": str(tp_w2), "tool_name": "Write", "tool_input": {"file_path": str(rw_main / "src/s4.py"), "content": "S4 = 1\n"}}, rw_main, env_w)
            (rw_main / "src/s4.py").write_text("S4 = 1\n", encoding="utf-8")
            tp_w2.write_text("\n".join(json.dumps(x) for x in [
                {"type": "user", "uuid": "uw2", "message": {"content": "s4"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "ws4", "name": "Write", "input": {"file_path": str(rw_main / "src/s4.py"), "content": "S4 = 1\n"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "ws4", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "ts4", "name": "Bash", "input": {"command": ut_cmd}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "ts4", "content": "Ran 1 test\nOK"}]}},
            ]) + "\n", encoding="utf-8")
            r_unc = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(rw_main), "session_id": "sw", "transcript_path": str(tp_w2), "last_assistant_message": "S4 implemented; all tests pass."}, rw_main, env_w)
            self.assertNotEqual(r_unc.get("decision"), "block", f"Opus P2-1 uncommitted archived slice + compaction falsely blocked: {r_unc}")

    def test_7b720cd_dual_audit_all_p1_p2_closure(self) -> None:
        """End-to-end regressions for all 6 P1s + 3 P2s from the 7b720cd Opus High + Carbon High dual audit."""
        guard_hook = Path(__file__).resolve().parents[1] / "guard-check" / "guard_check.py"
        spec_script = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
        idx_script = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "check_indexes.py"
        ut_cmd = f"{sys.executable} -m unittest discover -s tests"

        def _inv(hook_p: Path, payload: dict, cwd_p: Path, e: dict[str, str]) -> dict:
            r = subprocess.run([sys.executable, str(hook_p)], cwd=cwd_p, env=e, input=json.dumps(payload), text=True, capture_output=True, check=True)
            return json.loads(r.stdout) if r.stdout.strip() else {}

        def _mk_tp(tp: Path, uid: str, calls: list[tuple[str, str, dict, str]]) -> None:
            rows: list[dict] = [{"type": "user", "uuid": uid, "message": {"content": "work"}}]
            for tid, tname, tinp, tout in calls:
                rows.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": tname, "input": tinp}]}})
                rows.append({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": tout}]}})
            tp.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")

        def _init_spec_repo(repo: Path, env_git: dict[str, str]) -> None:
            (repo / "src").mkdir(parents=True, exist_ok=True)
            (repo / "src/__init__.py").write_text("", encoding="utf-8")
            (repo / "tests").mkdir(parents=True, exist_ok=True)
            (repo / "specs/changes/archive").mkdir(parents=True, exist_ok=True)
            (repo / "specs/index.md").write_text(
                "# Specs Index\n\n<!-- check-indexes:start -->\n| Capability | Spec |\n|---|---|\n<!-- check-indexes:end -->\n",
                encoding="utf-8",
            )
            (repo / "tests/test_ok.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(1, 1)\n",
                encoding="utf-8",
            )
            subprocess.run("git init -q -b main && git add . && git commit -qm init", shell=True, cwd=repo, env=env_git, check=True, capture_output=True)

        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env_base = {
                **os.environ,
                "HOME": str(td / "home"),
                "PYTHONDONTWRITEBYTECODE": "1",
                "TOOLKIT_GUARD_MODE": "enforce",
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@t",
            }
            (td / "home").mkdir()

            # 1) Opus P1-1: Parallel worktrees A & B archive different capabilities, both run merge+audit+index -> Worktree A Stop ALLOWS!
            r1 = td / "p1_1_main"; wt_a = td / "p1_1_a"; wt_b = td / "p1_1_b"
            _init_spec_repo(r1, env_base)
            subprocess.run(["git", "worktree", "add", "-q", "-b", "feat-a", str(wt_a)], cwd=r1, env=env_base, check=True, capture_output=True)
            subprocess.run(["git", "worktree", "add", "-q", "-b", "feat-b", str(wt_b)], cwd=r1, env=env_base, check=True, capture_output=True)
            env_a = {**env_base, "TOOLKIT_GUARD_DIR": str(td / "g_a")}
            tp_a = td / "tp_a.jsonl"; _mk_tp(tp_a, "ua0", [])
            _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(wt_a), "session_id": "sa", "transcript_path": str(tp_a), "tool_name": "Bash", "tool_input": {"command": "git status"}}, wt_a, env_a)
            for wt_x, sl_x, cap_x, req_x in ((wt_a, "s-a", "cap-a", "REQ-A-001"), (wt_b, "s-b", "cap-b", "REQ-B-001")):
                ch_x = wt_x / f"specs/changes/{sl_x}"
                (ch_x / f"specs/{cap_x}").mkdir(parents=True)
                (ch_x / "proposal.md").write_text(f"# {cap_x}\n\n## Why\nDeliver {cap_x} independently in a parallel worktree.\n\n## What changes\n- {cap_x}\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
                (ch_x / f"specs/{cap_x}/spec.md").write_text(f"# {cap_x}\n\n## Purpose\n{cap_x}.\n\n## ADDED Requirements\n\n### Requirement: [{req_x}] Rule\nThe system SHALL handle {cap_x}.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n", encoding="utf-8")
                (ch_x / "tasks.md").write_text(f"## File Plan\n- [Create] `src/{cap_x}.py`\n\n## 1. Impl\n- [x] 1.1 Impl [{req_x}] — verify: unittest\n", encoding="utf-8")
                (wt_x / f"src/{cap_x}.py").write_text("X = 1\n", encoding="utf-8")
                subprocess.run([sys.executable, str(spec_script), "merge", str(ch_x), "--specs", str(wt_x / "specs"), "--write"], cwd=wt_x, check=True, capture_output=True)
                subprocess.run([sys.executable, str(spec_script), "audit", str(wt_x / "specs")], cwd=wt_x, check=True, capture_output=True)
                subprocess.run([sys.executable, str(idx_script), "--root", str(wt_x), "--sync"], cwd=wt_x, check=True, capture_output=True)
                (wt_x / "specs/changes/archive").mkdir(parents=True, exist_ok=True)
                ch_x.rename(wt_x / f"specs/changes/archive/2026-12-26-{sl_x}")
                subprocess.run("git add -A && git commit -qm done", shell=True, cwd=wt_x, env=env_base, check=True, capture_output=True)
            _mk_tp(tp_a, "ua1", [
                ("m1", "Bash", {"command": f"python3 {spec_script} merge specs/changes/s-a --specs specs --write"}, "OK"),
                ("a1", "Bash", {"command": f"python3 {spec_script} audit specs"}, "OK"),
                ("i1", "Bash", {"command": f"python3 {idx_script} --root . --sync"}, "OK"),
                ("t1", "Bash", {"command": ut_cmd}, "Ran 1 test\nOK"),
            ])
            r_p11 = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(wt_a), "session_id": "sa", "transcript_path": str(tp_a), "last_assistant_message": "Archived cap-a; all tests pass."}, wt_a, env_a)
            self.assertNotEqual(r_p11.get("decision"), "block", f"Opus P1-1 parallel worktree A blocked after B ran audit/index: {r_p11}")

            # 2) Opus P1-2: Pre-existing .git/spec-merge-receipts/ becomes read-only (Codex :workspace sandbox) -> clean audit+index ALLOWS, stale index BLOCKS!
            r2 = td / "p1_2_codex"
            _init_spec_repo(r2, env_base)
            # Seed receipt store outside sandbox (as if Claude ran earlier)
            ch_seed = r2 / "specs/changes/s0-seed"
            (ch_seed / "specs/seed").mkdir(parents=True)
            (ch_seed / "proposal.md").write_text("# Seed\n\n## Why\nSeed initial receipt store outside sandbox before Codex runs.\n\n## What changes\n- seed\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (ch_seed / "specs/seed/spec.md").write_text("# Seed\n\n## Purpose\nSeed.\n\n## ADDED Requirements\n\n### Requirement: [REQ-SD-001] Seed\nThe system SHALL seed.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n", encoding="utf-8")
            (ch_seed / "tasks.md").write_text("## File Plan\n- [Create] `src/seed.py`\n\n## 1. Impl\n- [x] 1.1 Seed [REQ-SD-001] — verify: unittest\n", encoding="utf-8")
            (r2 / "src/seed.py").write_text("S = 1\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_script), "merge", str(ch_seed), "--specs", str(r2 / "specs"), "--write"], cwd=r2, check=True, capture_output=True)
            subprocess.run([sys.executable, str(spec_script), "audit", str(r2 / "specs")], cwd=r2, check=True, capture_output=True)
            subprocess.run([sys.executable, str(idx_script), "--root", str(r2), "--sync"], cwd=r2, check=True, capture_output=True)
            ch_seed.rename(r2 / "specs/changes/archive/2026-12-26-s0-seed")
            subprocess.run("git add -A && git commit -qm seed", shell=True, cwd=r2, env=env_base, check=True, capture_output=True)

            env_c = {**env_base, "TOOLKIT_GUARD_DIR": str(td / "g_codex")}
            tp_c = td / "tp_codex.jsonl"; _mk_tp(tp_c, "uc0", [])
            _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(r2), "session_id": "scod", "transcript_path": str(tp_c), "tool_name": "Bash", "tool_input": {"command": "git status"}}, r2, env_c)
            ch_c = r2 / "specs/changes/s1-codex"
            (ch_c / "specs/codex").mkdir(parents=True)
            (ch_c / "proposal.md").write_text("# Codex\n\n## Why\nVerify archive workflow succeeds even when .git/spec-merge-receipts is read-only.\n\n## What changes\n- codex\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (ch_c / "specs/codex/spec.md").write_text("# Codex\n\n## Purpose\nCodex.\n\n## ADDED Requirements\n\n### Requirement: [REQ-CX-001] Codex\nThe system SHALL work in RO git.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n", encoding="utf-8")
            (ch_c / "tasks.md").write_text("## File Plan\n- [Create] `src/codex.py`\n\n## 1. Impl\n- [x] 1.1 Codex [REQ-CX-001] — verify: unittest\n", encoding="utf-8")
            (r2 / "src/codex.py").write_text("C = 1\n", encoding="utf-8")
            rdir_c = r2 / ".git/spec-merge-receipts"
            ro_files = [p for p in rdir_c.iterdir() if p.is_file()]
            try:
                for p in ro_files:
                    os.chmod(p, 0o444)
                os.chmod(rdir_c, 0o555)
                r_m = subprocess.run([sys.executable, str(spec_script), "merge", str(ch_c), "--specs", str(r2 / "specs"), "--write"], cwd=r2, text=True, capture_output=True)
                self.assertEqual(r_m.returncode, 0, r_m.stderr)
                self.assertIn("warning: could not write receipt", r_m.stderr)
                r_au = subprocess.run([sys.executable, str(spec_script), "audit", str(r2 / "specs")], cwd=r2, text=True, capture_output=True)
                self.assertEqual(r_au.returncode, 0, r_au.stderr)
                r_ix = subprocess.run([sys.executable, str(idx_script), "--root", str(r2), "--sync"], cwd=r2, text=True, capture_output=True)
                self.assertEqual(r_ix.returncode, 0, r_ix.stderr)
                self.assertIn("warning: could not write receipt", r_ix.stderr)
                ch_c.rename(r2 / "specs/changes/archive/2026-12-26-s1-codex")
                # Negative control: corrupt specs/index.md while RO store exists -> MUST BLOCK!
                good_idx = (r2 / "specs/index.md").read_text(encoding="utf-8")
                (r2 / "specs/index.md").write_text("# Stale\n", encoding="utf-8")
                _mk_tp(tp_c, "uc1", [
                    ("m1", "Bash", {"command": f"python3 {spec_script} merge specs/changes/s1-codex --specs specs --write"}, "OK"),
                    ("mv1", "Bash", {"command": "mv specs/changes/s1-codex specs/changes/archive/2026-12-26-s1-codex"}, ""),
                    ("a1", "Bash", {"command": f"python3 {spec_script} audit specs"}, "OK"),
                    ("i1", "Bash", {"command": f"python3 {idx_script} --root . --sync"}, "OK"),
                    ("t1", "Bash", {"command": ut_cmd}, "Ran 1 test\nOK"),
                ])
                r_stale = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r2), "session_id": "scod", "transcript_path": str(tp_c), "last_assistant_message": "Done; all tests pass."}, r2, env_c)
                self.assertEqual(r_stale.get("decision"), "block", f"Opus P1-2 stale index escaped under RO .git: {r_stale}")
                # Restore synced specs/index.md -> MUST ALLOW!
                (r2 / "specs/index.md").write_text(good_idx, encoding="utf-8")
                r_ok = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r2), "session_id": "scod", "transcript_path": str(tp_c), "last_assistant_message": "Done; all tests pass."}, r2, env_c)
                self.assertNotEqual(r_ok.get("decision"), "block", f"Opus P1-2 RO .git Codex flow falsely blocked: {r_ok}")
            finally:
                os.chmod(rdir_c, 0o700)
                for p in ro_files:
                    if p.exists():
                        os.chmod(p, 0o600)

            # 3) Opus P1-4: Same-session `git revert --no-edit HEAD` of archived slice ALLOWS; forged revert msg + rm -rf BLOCKS!
            r4 = td / "p1_4_revert"
            _init_spec_repo(r4, env_base)
            env_4 = {**env_base, "TOOLKIT_GUARD_DIR": str(td / "g_rev")}
            tp_4 = td / "tp_rev.jsonl"; _mk_tp(tp_4, "ur0", [])
            _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(r4), "session_id": "srev", "transcript_path": str(tp_4), "tool_name": "Bash", "tool_input": {"command": "git status"}}, r4, env_4)
            ch_r = r4 / "specs/changes/s1-rev"
            (ch_r / "specs/rev").mkdir(parents=True)
            (ch_r / "proposal.md").write_text("# Rev\n\n## Why\nArchive and commit a slice then revert it cleanly in the same session.\n\n## What changes\n- rev\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (ch_r / "specs/rev/spec.md").write_text("# Rev\n\n## Purpose\nRev.\n\n## ADDED Requirements\n\n### Requirement: [REQ-RV-001] Rev\nThe system SHALL revert.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n", encoding="utf-8")
            (ch_r / "tasks.md").write_text("## File Plan\n- [Create] `src/rev.py`\n\n## 1. Impl\n- [x] 1.1 Rev [REQ-RV-001] — verify: unittest\n", encoding="utf-8")
            (r4 / "src/rev.py").write_text("R = 1\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_script), "merge", str(ch_r), "--specs", str(r4 / "specs"), "--write"], cwd=r4, check=True, capture_output=True)
            subprocess.run([sys.executable, str(spec_script), "audit", str(r4 / "specs")], cwd=r4, check=True, capture_output=True)
            subprocess.run([sys.executable, str(idx_script), "--root", str(r4), "--sync"], cwd=r4, check=True, capture_output=True)
            ch_r.rename(r4 / "specs/changes/archive/2026-12-26-s1-rev")
            subprocess.run("git add -A && git commit -qm land_rev", shell=True, cwd=r4, env=env_base, check=True, capture_output=True)
            c1_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=r4, env=env_base, text=True, capture_output=True, check=True).stdout.strip()
            _mk_tp(tp_4, "ur1", [
                ("m1", "Bash", {"command": f"python3 {spec_script} merge specs/changes/s1-rev --specs specs --write"}, "OK"),
                ("a1", "Bash", {"command": f"python3 {spec_script} audit specs"}, "OK"),
                ("i1", "Bash", {"command": f"python3 {idx_script} --root . --sync"}, "OK"),
                ("t1", "Bash", {"command": ut_cmd}, "Ran 1 test\nOK"),
            ])
            r_land = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r4), "session_id": "srev", "transcript_path": str(tp_4), "last_assistant_message": "Landed rev; all tests pass."}, r4, env_4)
            self.assertNotEqual(r_land.get("decision"), "block", f"Initial land blocked: {r_land}")
            # Negative control: delete ONLY archive dir with forged commit message -> MUST BLOCK!
            subprocess.run("git rm -rq specs/changes/archive/2026-12-26-s1-rev", shell=True, cwd=r4, env=env_base, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", f"Revert fake\n\nThis reverts commit {c1_sha}."], cwd=r4, env=env_base, check=True, capture_output=True)
            tp_4b = td / "tp_rev2.jsonl"
            _mk_tp(tp_4b, "ur2", [("t2", "Bash", {"command": ut_cmd}, "Ran 1 test\nOK")])
            r_fake = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r4), "session_id": "srev", "transcript_path": str(tp_4b), "last_assistant_message": "Reverted; all tests pass."}, r4, env_4)
            self.assertEqual(r_fake.get("decision"), "block", f"Opus P1-4 forged archive deletion escaped: {r_fake}")
            # Real git revert of c1_sha -> MUST ALLOW!
            subprocess.run(["git", "reset", "--hard", "-q", c1_sha], cwd=r4, env=env_base, check=True, capture_output=True)
            subprocess.run(["git", "revert", "--no-edit", "HEAD"], cwd=r4, env=env_base, check=True, capture_output=True)
            r_real = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(r4), "session_id": "srev", "transcript_path": str(tp_4b), "last_assistant_message": "Reverted; all tests pass."}, r4, env_4)
            self.assertNotEqual(r_real.get("decision"), "block", f"Opus P1-4 genuine git revert falsely blocked: {r_real}")

            # 4) Carbon P1-1 (both honest yield & premature blocked claim on Turn 1 unverified archive -> Turn 2 green unittest ALLOWS, Turn 3 post-archive mutation BLOCKS!)
            for mode_c1 in ("yield", "blocked_claim"):
                rc1 = td / f"cp1_1_{mode_c1}"
                _init_spec_repo(rc1, env_base)
                (rc1 / "Dockerfile").write_text("FROM python:3.11\n", encoding="utf-8")
                subprocess.run("git add -A && git commit -qm df", shell=True, cwd=rc1, env=env_base, check=True, capture_output=True)
                env_c1 = {**env_base, "TOOLKIT_GUARD_DIR": str(td / f"gc1_{mode_c1}")}
                tp_c1 = td / f"tp_c1_{mode_c1}.jsonl"; _mk_tp(tp_c1, "u0", [])
                _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(rc1), "session_id": "sc1", "transcript_path": str(tp_c1), "tool_name": "Bash", "tool_input": {"command": "git status"}}, rc1, env_c1)
                ch_h = rc1 / "specs/changes/s-harden"
                ch_h.mkdir(parents=True)
                (ch_h / ".openspec.yaml").write_text("schema: spec-driven\nphase: approved\nskip_specs: true\n", encoding="utf-8")
                (ch_h / "proposal.md").write_text("# Harden\n\n## Why\nHarden container and source files in a lightweight slice then verify on Turn 2.\n\n## What changes\n- No spec delta.\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
                (ch_h / "tasks.md").write_text("## File Plan\n- [Modify] `Dockerfile`\n- [Create] `src/h1.py`\n- [Create] `src/h2.py`\n\n## 1. Impl\n- [x] 1.1 Harden — verify: unittest\n", encoding="utf-8")
                (rc1 / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
                (rc1 / "src/h1.py").write_text("H1 = 1\n", encoding="utf-8")
                (rc1 / "src/h2.py").write_text("H2 = 2\n", encoding="utf-8")
                mv_h = "mv specs/changes/s-harden specs/changes/archive/2026-12-26-s-harden"
                self.assertEqual(_inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(rc1), "session_id": "sc1", "transcript_path": str(tp_c1), "tool_name": "Bash", "tool_input": {"command": mv_h}}, rc1, env_c1), {})
                ch_h.rename(rc1 / "specs/changes/archive/2026-12-26-s-harden")
                _mk_tp(tp_c1, "u1", [
                    ("w1", "Write", {"file_path": str(rc1 / "Dockerfile")}, "ok"),
                    ("w2", "Write", {"file_path": str(rc1 / "src/h1.py")}, "ok"),
                    ("w3", "Write", {"file_path": str(rc1 / "src/h2.py")}, "ok"),
                    ("mv1", "Bash", {"command": mv_h}, ""),
                ])
                msg_t1 = "Files edited and archived; I have not run tests yet." if mode_c1 == "yield" else "Archived and fixed; all tests pass."
                r_t1 = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(rc1), "session_id": "sc1", "transcript_path": str(tp_c1), "last_assistant_message": msg_t1}, rc1, env_c1)
                if mode_c1 == "blocked_claim":
                    self.assertEqual(r_t1.get("decision"), "block", f"Premature claim should block: {r_t1}")
                else:
                    self.assertNotEqual(r_t1.get("decision"), "block", f"Honest yield should allow: {r_t1}")
                # Turn 2: run unittest & claim pass -> MUST ALLOW!
                tp_c2 = td / f"tp_c2_{mode_c1}.jsonl"
                _mk_tp(tp_c2, "u2", [("t2", "Bash", {"command": ut_cmd}, "Ran 1 test\nOK")])
                r_t2 = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(rc1), "session_id": "sc1", "transcript_path": str(tp_c2), "last_assistant_message": "Verified; all tests pass."}, rc1, env_c1)
                self.assertNotEqual(r_t2.get("decision"), "block", f"Carbon P1-1 ({mode_c1}) Turn 2 recovery deadlocked: {r_t2}")
                # Turn 3: unauthorized post-archive edit to Dockerfile -> MUST STILL BLOCK!
                (rc1 / "Dockerfile").write_text("FROM python:3.13-evil\n", encoding="utf-8")
                tp_c3 = td / f"tp_c3_{mode_c1}.jsonl"
                _mk_tp(tp_c3, "u3", [("t3", "Bash", {"command": ut_cmd}, "Ran 1 test\nOK")])
                r_t3 = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(rc1), "session_id": "sc1", "transcript_path": str(tp_c3), "last_assistant_message": "All tests pass."}, rc1, env_c1)
                self.assertEqual(r_t3.get("decision"), "block", f"Carbon P1-1 ({mode_c1}) post-archive Dockerfile tamper escaped: {r_t3}")

            # 5) Carbon P1-2 / Opus P2-1 (clean 3-way auto-merge of shared file + evil merge block) & Opus P2-2 (archive-before-code branch merge)
            rm = td / "cp1_2_main"; rw = td / "cp1_2_wt"
            _init_spec_repo(rm, env_base)
            shared_lines = [f"L{i} = {i}\n" for i in range(1, 61)]
            (rm / "src/shared.py").write_text("".join(shared_lines), encoding="utf-8")
            (rm / "src/ord.py").write_text("O = 0\n", encoding="utf-8")
            subprocess.run("git add -A && git commit -qm base_shared", shell=True, cwd=rm, env=env_base, check=True, capture_output=True)
            env_m = {**env_base, "TOOLKIT_GUARD_DIR": str(td / "gm")}
            tp_m = td / "tp_m.jsonl"; _mk_tp(tp_m, "um0", [])
            _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(rm), "session_id": "sm", "transcript_path": str(tp_m), "tool_name": "Bash", "tool_input": {"command": "git status"}}, rm, env_m)

            # Branch wt_feat off baseline before main's s0-main lands
            subprocess.run(["git", "worktree", "add", "-q", "-b", "wt-feat", str(rw)], cwd=rm, env=env_base, check=True, capture_output=True)
            # Main completes s0-main modifying line 55 of src/shared.py
            s0_m = rm / "specs/changes/s0-main"; s0_m.mkdir(parents=True)
            (s0_m / ".openspec.yaml").write_text("schema: spec-driven\nphase: approved\nskip_specs: true\n", encoding="utf-8")
            (s0_m / "proposal.md").write_text("# S0 Main\n\n## Why\nUpdate bottom section of shared.py on main before merging parallel worktree.\n\n## What changes\n- No spec delta.\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (s0_m / "tasks.md").write_text("## File Plan\n- [Modify] `src/shared.py`\n\n## 1. Impl\n- [x] 1.1 Main edit — verify: unittest\n", encoding="utf-8")
            l_main = list(shared_lines); l_main[54] = "L55 = 550\n"
            (rm / "src/shared.py").write_text("".join(l_main), encoding="utf-8")
            s0_m.rename(rm / "specs/changes/archive/2026-12-26-s0-main")
            subprocess.run("git add -A && git commit -qm s0_main", shell=True, cwd=rm, env=env_base, check=True, capture_output=True)
            _mk_tp(tp_m, "um1", [
                ("mv0", "Bash", {"command": "mv specs/changes/s0-main specs/changes/archive/2026-12-26-s0-main"}, ""),
                ("t0", "Bash", {"command": ut_cmd}, "Ran 1 test\nOK"),
            ])
            self.assertNotEqual(_inv(HOOK, {"hook_event_name": "Stop", "cwd": str(rm), "session_id": "sm", "transcript_path": str(tp_m), "last_assistant_message": "S0 done; all tests pass."}, rm, env_m).get("decision"), "block")

            # wt_feat archives s1-wt modifying line 2 of src/shared.py + archive-before-code commit for src/ord.py (Opus P2-2!)
            s1_w = rw / "specs/changes/s1-wt"; s1_w.mkdir(parents=True)
            (s1_w / ".openspec.yaml").write_text("schema: spec-driven\nphase: approved\nskip_specs: true\n", encoding="utf-8")
            (s1_w / "proposal.md").write_text("# S1 WT\n\n## Why\nUpdate top section of shared.py and ord.py in worktree branch.\n\n## What changes\n- No spec delta.\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (s1_w / "tasks.md").write_text("## File Plan\n- [Modify] `src/shared.py`\n- [Modify] `src/ord.py`\n\n## 1. Impl\n- [x] 1.1 WT edit — verify: unittest\n", encoding="utf-8")
            l_wt = list(shared_lines); l_wt[1] = "L2 = 200\n"
            (rw / "src/shared.py").write_text("".join(l_wt), encoding="utf-8")
            (rw / "specs/changes/archive").mkdir(parents=True, exist_ok=True)
            tp_wsub = td / "tp_wsub.jsonl"; _mk_tp(tp_wsub, "uws", [])
            self.assertEqual(_inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(rw), "session_id": "swsub", "transcript_path": str(tp_wsub), "tool_name": "Bash", "tool_input": {"command": "mv specs/changes/s1-wt specs/changes/archive/2026-12-26-s1-wt"}}, rw, env_m), {})
            s1_w.rename(rw / "specs/changes/archive/2026-12-26-s1-wt")
            subprocess.run("git add -A && git commit -qm s1_wt_arch", shell=True, cwd=rw, env=env_base, check=True, capture_output=True)
            # Commit follow-up code edit on wt-feat AFTER archive commit (Opus P2-2)
            (rw / "src/ord.py").write_text("O = 2\n", encoding="utf-8")
            subprocess.run("git add -A && git commit -qm s1_wt_ord_followup", shell=True, cwd=rw, env=env_base, check=True, capture_output=True)

            # Active s4 on main + merge --no-ff wt-feat (clean 3-way merge of src/shared.py + branch-tip src/ord.py!)
            s4_m = rm / "specs/changes/s4-act"; s4_m.mkdir(parents=True)
            (s4_m / ".openspec.yaml").write_text("schema: spec-driven\nphase: approved\nskip_specs: true\n", encoding="utf-8")
            (s4_m / "proposal.md").write_text("# S4\n\n## Why\nActive slice while merging wt-feat into main.\n\n## What changes\n- No spec delta.\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (s4_m / "tasks.md").write_text("## File Plan\n- [Create] `src/s4_only.py`\n\n## 1. Impl\n- [ ] 1.1 S4 — verify: unittest\n", encoding="utf-8")
            subprocess.run("git add -A && git commit -qm plan_s4", shell=True, cwd=rm, env=env_base, check=True, capture_output=True)
            pre_merge_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=rm, env=env_base, text=True, capture_output=True, check=True).stdout.strip()
            # Negative control first: EVIL merge injecting unapproved line 30 in M -> MUST BLOCK!
            subprocess.run(["git", "merge", "--no-ff", "--no-commit", "wt-feat"], cwd=rm, env=env_base, check=True, capture_output=True)
            (rm / "src/shared.py").write_text((rm / "src/shared.py").read_text(encoding="utf-8").replace("L30 = 30\n", "L30 = 999\n"), encoding="utf-8")
            subprocess.run("git add -A && git commit -qm evil_merge", shell=True, cwd=rm, env=env_base, check=True, capture_output=True)
            tp_m2 = td / "tp_m2.jsonl"; _mk_tp(tp_m2, "um2", [("tm2", "Bash", {"command": ut_cmd}, "Ran 1 test\nOK")])
            r_evil = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(rm), "session_id": "sm", "transcript_path": str(tp_m2), "last_assistant_message": "Merged; all tests pass."}, rm, env_m)
            self.assertEqual(r_evil.get("decision"), "block", f"Carbon P1-2 evil merge escaped: {r_evil}")
            # Now clean 3-way auto-merge -> MUST ALLOW (closes both Carbon P1-2 / Opus P2-1 AND Opus P2-2)!
            subprocess.run(["git", "reset", "--hard", "-q", pre_merge_head], cwd=rm, env=env_base, check=True, capture_output=True)
            subprocess.run(["git", "merge", "--no-ff", "--no-edit", "-q", "wt-feat"], cwd=rm, env=env_base, check=True, capture_output=True)
            r_clean_m = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(rm), "session_id": "sm", "transcript_path": str(tp_m2), "last_assistant_message": "Merged wt-feat; all tests pass."}, rm, env_m)
            self.assertNotEqual(r_clean_m.get("decision"), "block", f"Carbon P1-2 / Opus P2-1 / P2-2 clean merge falsely blocked: {r_clean_m}")

            # 6) Carbon P2-2: Uncommitted archive with [Delete] Dockerfile tombstone + mid-slice committed narrow glob `src/orders/*.py` -> Turn 2 ALLOWS!
            rc2 = td / "cp2_2_del_glob"
            _init_spec_repo(rc2, env_base)
            (rc2 / "Dockerfile").write_text("FROM python:3.11\n", encoding="utf-8")
            (rc2 / "src/orders").mkdir(parents=True)
            (rc2 / "src/orders/a.py").write_text("A = 1\n", encoding="utf-8")
            subprocess.run("git add -A && git commit -qm base_dg", shell=True, cwd=rc2, env=env_base, check=True, capture_output=True)
            env_dg = {**env_base, "TOOLKIT_GUARD_DIR": str(td / "gdg")}
            tp_dg = td / "tp_dg.jsonl"; _mk_tp(tp_dg, "ud0", [])
            _inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(rc2), "session_id": "sdg", "transcript_path": str(tp_dg), "tool_name": "Bash", "tool_input": {"command": "git status"}}, rc2, env_dg)
            ch_dg = rc2 / "specs/changes/s-dg"; ch_dg.mkdir(parents=True)
            (ch_dg / ".openspec.yaml").write_text("schema: spec-driven\nphase: approved\nskip_specs: true\n", encoding="utf-8")
            (ch_dg / "proposal.md").write_text("# DG\n\n## Why\nDelete obsolete Dockerfile and update narrow glob orders module in one slice.\n\n## What changes\n- No spec delta.\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            (ch_dg / "tasks.md").write_text("## File Plan\n- [Delete] `Dockerfile`\n- [Modify] `src/orders/*.py`\n\n## 1. Impl\n- [x] 1.1 Update orders & drop Dockerfile — verify: unittest\n", encoding="utf-8")
            # Mid-slice commit of narrow glob file, then delete Dockerfile and archive uncommitted!
            (rc2 / "src/orders/a.py").write_text("A = 2\n", encoding="utf-8")
            subprocess.run("git add src/orders/a.py && git commit -qm mid_glob", shell=True, cwd=rc2, env=env_base, check=True, capture_output=True)
            (rc2 / "Dockerfile").unlink()
            mv_dg = "mv specs/changes/s-dg specs/changes/archive/2026-12-26-s-dg"
            self.assertEqual(_inv(guard_hook, {"hook_event_name": "PreToolUse", "cwd": str(rc2), "session_id": "sdg", "transcript_path": str(tp_dg), "tool_name": "Bash", "tool_input": {"command": mv_dg}}, rc2, env_dg), {})
            ch_dg.rename(rc2 / "specs/changes/archive/2026-12-26-s-dg")
            # Next turn (after compaction, without committing the archive) -> MUST ALLOW!
            tp_dg2 = td / "tp_dg2.jsonl"; _mk_tp(tp_dg2, "ud2", [("tdg", "Bash", {"command": ut_cmd}, "Ran 1 test\nOK")])
            r_dg = _inv(HOOK, {"hook_event_name": "Stop", "cwd": str(rc2), "session_id": "sdg", "transcript_path": str(tp_dg2), "last_assistant_message": "Done; all tests pass."}, rc2, env_dg)
            self.assertNotEqual(r_dg.get("decision"), "block", f"Carbon P2-2 delete tombstone / mid-slice glob falsely blocked: {r_dg}")


if __name__ == "__main__":
    unittest.main()
