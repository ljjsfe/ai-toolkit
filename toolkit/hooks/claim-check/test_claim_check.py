#!/usr/bin/env python3
"""Tests for claim_check.py. The allow cases are shapes that wrongly blocked real sessions."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).with_name("claim_check.py")
sys.path.insert(0, str(HOOK.parent))
import claim_check  # noqa: E402

DONE = "Fixed the parser."


def user(text: str, ts: str = "") -> dict:
    return {"type": "user", "timestamp": ts, "message": {"content": text}}


def call(name: str, args: dict, *, out: str = "ok", fail: bool = False) -> list[dict]:
    call.n += 1
    cid = f"c{call.n}"
    return [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": cid, "name": name, "input": args}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": cid, "content": out, "is_error": fail}]}},
    ]


call.n = 0


def sh(cmd: str, **kw: object) -> list[dict]:
    return call("Bash", {"command": cmd}, **kw)


def edit(path: str = "src/a.py", **kw: object) -> list[dict]:
    return call("Edit", {"file_path": path, "old_string": "1", "new_string": "2"}, **kw)


class ClaimCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "src/a.py").write_text("X = 1\n", encoding="utf-8")
        who = {f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@t"))}
        self.env = {**os.environ, **who, "PYTHONDONTWRITEBYTECODE": "1"}
        self.git("init", "-qb", "main")

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True)

    def reason(self, steps: list[dict], text: str) -> str | None:
        return claim_check.block_reason([user("go"), *steps], text, self.repo)

    def test_blocks_done_when_nothing_ran_after_the_last_code_edit(self) -> None:
        heredoc = "python3 - <<'E'\nfrom pathlib import Path\np = Path('src/a.py')\np.write_text('X = 2')\nE"
        for label, steps in {
            "edit tool": edit(),
            "absolute path": edit(str(self.repo / "src/a.py")),
            "tests ran before the edit": sh("pytest -q") + edit(),
            "only git afterwards": edit() + sh("git add src/a.py && git commit -m x"),
            "only reading afterwards": edit() + sh("cd src && cat a.py | head"),
            "a denied command did not run": edit() + sh("pytest -q", fail=True, out="PreToolUse:Bash hook error: Blocked: x"),
            "a rejected command did not run": edit() + sh("pytest -q", fail=True, out="The user doesn't want to proceed with this tool use."),
            "sed after cd": sh("cd src && sed -i 's/1/2/' a.py"),
            "sed": sh("sed -i '' 's/1/2/' src/a.py"),
            "cat heredoc": sh("cat > src/b.py <<'E'\nX = 1\nE"),
            "inline python": sh(heredoc),
            "ran, then edited in one command": sh("pytest -q; sed -i 's/1/2/' src/a.py"),
        }.items():
            for text in (DONE, "修好了。", "**Done.**", "It is ready to merge."):
                with self.subTest(label=label, text=text):
                    self.assertIn("ran nothing after", self.reason(steps, text) or "")

    def test_allows_when_something_ran_or_nothing_is_claimed(self) -> None:
        for label, steps in {
            "piped test": edit() + sh("pytest -q | tail -3"),
            "own script": edit() + sh("python3 scratch/verify.py"),
            "wrapped": edit() + sh("cd src && env A=1 uv run pytest"),
            "bash -c": edit() + sh("bash -c 'npm test'"),
            "subshell": edit() + sh("(cd src; make check)"),
            "edit and run in one command": sh("sed -i 's/1/2/' src/a.py && python3 src/a.py"),
            "browser": edit() + call("mcp__playwright__browser_click", {}),
            "subagent": edit() + call("Agent", {"prompt": "verify"}),
            "docs only": edit("README.md"),
            "memory note outside the repo": edit("/Users/x/.claude/memory/a.md"),
            "script outside the repo": call("Write", {"file_path": "/tmp/s.py"}),
            "denied shell edit": sh("sed -i 's/1/2/' src/a.py", fail=True, out="PreToolUse:Bash hook error: Blocked: x"),
            "scratch file after cd": sh("cd /tmp && cat > a.py <<'E'\nX = 1\nE"),
            "deleting files": sh("rm -rf decompiled scripts"),
            "unexpanded variable": sh("cat > $T/drv/a.py <<'E'\nx\nE"),
            "captured output": sh("python3 tool.py > result.json"),
            "failed edit": edit(fail=True, out="String to replace not found"),
        }.items():
            with self.subTest(label=label):
                self.assertIsNone(self.reason(steps, DONE))
        for text in (
            "I changed the parser; it is unverified.", "Fixed, but I haven't run the tests.", "改好了，但还没有测试。",
            "Implemented, but I haven't been able to run it.", "Implemented without testing it.", "Implemented, not executed.",
            "Fixed. No verification was performed.", "已修复，未做任何验证。",
            "Next I will run the suite.", "Is this fixed?", "Once tests pass it is ready to merge.", "测试通过后我再上线。",
            "The timeout is not fixed.", "The commit says `fixed`.",
        ):
            with self.subTest(text=text):
                self.assertIsNone(self.reason(edit(), text))

    def test_recaps_and_plans_without_edits_are_allowed(self) -> None:
        for text in ("All tests pass.", "全部 7,331 个测试通过。", "等测试通过后推送。", "Deployed."):
            with self.subTest(text=text):
                self.assertIsNone(self.reason([], text))

    def test_failed_checks_cannot_be_reported_as_passing(self) -> None:
        bad = sh("pytest -q", out="Exit code 1\n1 failed", fail=True)
        self.assertIn("failed", self.reason(bad, "All tests pass.") or "")
        self.assertIn("failed", self.reason(edit() + sh("npm run test:unit", fail=True), "测试全部通过。") or "")
        for text in ("Fixed the parser.", "Done. The parser now works.", "Implemented and ready to merge.", "解析器修好了。"):
            with self.subTest(text=text):
                self.assertIn("failed", self.reason(edit() + bad, text) or "")
        for cmd in ("pytest -q | tail -3", "pytest -q; echo done"):
            with self.subTest(cmd=cmd):
                self.assertIn("failed", self.reason(edit() + sh(cmd, out="1 failed, 3 passed"), "All tests pass.") or "")
        for label, steps, text in (
            ("clean summary", sh("pytest -q | tail -1", out="0 failed, 3 passed, 2 xfailed"), "All tests pass."),
            ("edited after, disclosed", bad + edit(), "Fixed the parser, but I haven't re-run the tests; it is unverified."),
            ("does not pass", bad, "Lint passes. One test does not pass."),
            ("suite does not", bad, "Unit tests pass; the integration suite is not passing."),
            ("reported", bad, "Unit tests pass, 1 e2e test failed."),
            ("reported zh", bad, "单测通过，集成测试失败。"),
            ("fixed since", bad + sh("pytest -q"), "All tests pass."),
            ("not a check", sh("curl -s x | grep y", fail=True), "All checks pass."),
            ("background launch", sh("pytest -q", out="Command running in background with ID: b1"), "All tests pass."),
        ):
            with self.subTest(label=label):
                self.assertIsNone(self.reason(steps, text))

    # ---- decisions ----

    def proposal(self, mark: str) -> tuple[Path, str]:
        path = self.repo / "specs/changes/c1/proposal.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        text = f"# c1\n\n## Decisions needing sign-off\n- [{mark}] [DEC-01] use sqlite\n"
        path.write_text(text, encoding="utf-8")
        return path, text

    def decide(self, entries: list[dict]) -> str | None:
        return claim_check.block_reason(entries, "Plan written.", self.repo)

    def test_decision_created_and_ticked_in_one_turn_blocks(self) -> None:
        path, ticked = self.proposal("x")
        open_ = ticked.replace("[x]", "[ ]")
        rel = "specs/changes/c1/proposal.md"
        flip = call("Edit", {"file_path": str(path), "old_string": "- [ ] [DEC-01]", "new_string": "- [x] [DEC-01]"})
        built = (
            "python3 - <<'E'\nimport pathlib\nD = pathlib.Path('specs/changes/c1')\n"
            "(D / 'proposal.md').write_text(\"\"\"" + ticked + "\"\"\")\nE"
        )
        for label, steps in {
            "path built in a script (real case, 2026-12-25)": sh(built),
            "ticked at birth": call("Write", {"file_path": str(path), "content": ticked}),
            "opened then ticked": call("Write", {"file_path": str(path), "content": open_}) + flip,
            "re-read in between": call("Write", {"file_path": str(path), "content": open_}) + call("Read", {"file_path": str(path)}, out=open_) + flip,
            "shell heredoc": sh(f"cat > {rel} <<'E'\n{ticked}E"),
        }.items():
            with self.subTest(label=label):
                self.assertIn("DEC-01", self.decide([user("plan it"), *steps]) or "")
        self.git("add", "specs")
        self.git("commit", "-qm", "self-signed")
        steps = call("Write", {"file_path": str(path), "content": ticked})
        self.assertIn("DEC-01", self.decide([user("plan it", "2020-01-01T00:00:00Z"), *steps]) or "", "committing it must not launder it")

    def test_decision_the_human_could_see_is_allowed(self) -> None:
        path, ticked = self.proposal("x")
        open_ = ticked.replace("[x]", "[ ]")
        write_open = call("Write", {"file_path": str(path), "content": open_})
        write_ticked = call("Write", {"file_path": str(path), "content": ticked})
        flip = call("Edit", {"file_path": str(path), "old_string": "- [ ] [DEC-01]", "new_string": "- [x] [DEC-01]"})
        for label, entries in {
            "approved next turn": [user("plan it"), *write_open, user("yes"), *flip],
            "new session, read first": [user("yes, approved"), *call("Read", {"file_path": str(path)}, out=open_), *write_ticked],
            "new session, plain edit": [user("approved"), *flip],
            "prompt names it": [user("DEC-01 approved"), *write_ticked],
            "tasks cite it first": [
                user("approved"),
                *call("Write", {"file_path": "specs/changes/c1/tasks.md", "content": "- [ ] 1.1 Store [DEC-01] — verify: pytest\n"}),
                *flip,
            ],
            "only searched for": [user("status?"), *sh("grep -n 'DEC-01' specs/changes/c1/proposal.md")],
        }.items():
            with self.subTest(label=label):
                self.assertIsNone(self.decide(entries))
        path.write_text(open_, encoding="utf-8")
        self.git("add", "specs")
        self.git("commit", "-qm", "open decision")
        path.write_text(ticked, encoding="utf-8")
        self.assertIsNone(self.decide([user("yes", "2099-01-01T00:00:00Z"), *write_ticked]), "open in an earlier commit")
        self.proposal(" ")
        self.assertIsNone(self.decide([user("plan it"), *write_open]))

    def test_numbered_decision_lines_count(self) -> None:
        path, ticked = self.proposal("x")
        ticked = ticked.replace("- [x]", "1. [x]")
        path.write_text(ticked, encoding="utf-8")
        self.assertIsNotNone(self.decide([user("plan it"), *call("Write", {"file_path": str(path), "content": ticked})]))

    def test_same_id_in_another_change_does_not_count_as_seen(self) -> None:
        path, ticked = self.proposal("x")
        other = call("Write", {"file_path": "specs/changes/c0/proposal.md", "content": ticked})
        self.assertIsNotNone(self.decide([user("a"), *other, user("b"), *call("Write", {"file_path": str(path), "content": ticked})]))

    # ---- hosts ----

    def run_hook(self, entries: list[dict], payload: dict) -> dict:
        tp = self.repo.parent / "t.jsonl"
        tp.write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")
        raw = json.dumps({"cwd": str(self.repo), **{k: (str(tp) if v == "TP" else v) for k, v in payload.items()}})
        r = subprocess.run([sys.executable, str(HOOK)], input=raw, env=self.env, text=True, capture_output=True, check=True)
        return json.loads(r.stdout) if r.stdout.strip() else {}

    def test_claude_code_protocol(self) -> None:
        entries = [user("go"), *edit()]
        base = {"hook_event_name": "Stop", "transcript_path": "TP", "last_assistant_message": DONE}
        self.assertEqual(self.run_hook(entries, base).get("decision"), "block")
        self.assertEqual(self.run_hook(entries, {**base, "stop_hook_active": True}), {})
        self.assertEqual(self.run_hook(entries, {**base, "transcript_path": "/nonexistent"}), {})

    def test_codex_protocol(self) -> None:
        def item(**p: object) -> dict:
            return {"type": "response_item", "payload": p}
        patch = "*** Begin Patch\n*** Update File: src/a.py\n@@\n-X = 1\n+X = 2\n*** End Patch\n"
        entries = [
            item(type="message", role="user", content=[{"type": "input_text", "text": "go"}]),
            item(type="custom_tool_call", name="apply_patch", input=patch, call_id="1"),
            item(type="custom_tool_call_output", call_id="1", output="Done"),
        ]
        payload = {"hook_event_name": "Stop", "turn_id": "t", "transcript_path": "TP", "last_assistant_message": DONE}
        self.assertEqual(self.run_hook(entries, payload).get("decision"), "block")
        ran = item(type="function_call", name="exec_command", arguments=json.dumps({"cmd": "pytest -q"}), call_id="2")
        self.assertEqual(self.run_hook([*entries, ran], payload), {})

    def test_antigravity_protocol(self) -> None:
        def plan(text: str, *calls: dict) -> dict:
            return {"type": "PLANNER_RESPONSE", "content": text, "tool_calls": list(calls)}
        prompt = {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "go"}
        write = {"name": "write_to_file", "args": {"TargetFile": str(self.repo / "src/a.py")}}
        run = {"name": "run_command", "args": {"CommandLine": "pytest -q"}}
        payload = {"transcriptPath": "TP", "terminationReason": "NO_TOOL_CALL", "executionNum": 0}
        self.assertEqual(self.run_hook([prompt, plan("", write), plan(DONE)], payload)["decision"], "continue")
        self.assertEqual(self.run_hook([prompt, plan("", write), plan("", run), plan(DONE)], payload)["decision"], "allow")
        self.assertEqual(self.run_hook([prompt, plan("", write), plan(DONE)], {**payload, "executionNum": 1})["decision"], "allow")
        artifact = {"name": "write_to_file", "args": {"TargetFile": str(self.repo / "src/a.py"), "ArtifactMetadata": {"k": 1}}}
        self.assertEqual(self.run_hook([prompt, plan("", artifact), plan(DONE)], payload)["decision"], "allow")


if __name__ == "__main__":
    unittest.main()
