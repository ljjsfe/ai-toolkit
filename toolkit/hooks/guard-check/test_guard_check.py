#!/usr/bin/env python3
"""Focused, fast unit & end-to-end tests for minimal guard_check.py (v2)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import guard_check  # noqa: E402

HOOK = Path(__file__).with_name("guard_check.py")


def _run_hook(payload: dict, cwd: Path, env: dict[str, str]) -> dict:
    r = subprocess.run(
        [sys.executable, str(HOOK)],
        cwd=cwd,
        env=env,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(r.stdout) if r.stdout.strip() else {}


def _is_denied(res: dict, is_agy: bool = False) -> bool:
    if is_agy:
        return res.get("decision") == "deny"
    return res.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


def _init_git(repo: Path, env: dict[str, str]) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "add", "specs", "src"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, env=env, check=True)


def _setup_managed_repo(repo: Path, env: dict[str, str]) -> None:
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src/app.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "src/other.py").write_text("Y = 1\n", encoding="utf-8")
    (repo / "specs/auth").mkdir(parents=True, exist_ok=True)
    (repo / "specs/changes/archive").mkdir(parents=True, exist_ok=True)
    (repo / "specs/index.md").write_text(
        "# Specs Index\n\n<!-- check-indexes:start -->\n| Capability | Spec |\n|---|---|\n| auth | [auth/spec.md](auth/spec.md) |\n<!-- check-indexes:end -->\n",
        encoding="utf-8",
    )
    (repo / "specs/auth/spec.md").write_text(
        "# Auth\n\n## Purpose\nAuth capability.\n\n## Requirements\n\n"
        "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log users in.\n\n"
        "#### Scenario: ok\n- **WHEN** valid\n- **THEN** allowed\n",
        encoding="utf-8",
    )
    _init_git(repo, env)


def _write_change(repo: Path, slug: str, *, checked: bool = True, file_plan: str = "- [Modify] `src/app.py`", skip_specs: bool = False) -> Path:
    ch = repo / "specs/changes" / slug
    ch.mkdir(parents=True, exist_ok=True)
    if skip_specs:
        (ch / ".openspec.yaml").write_text("schema: spec-driven\nphase: approved\nskip_specs: true\n", encoding="utf-8")
    else:
        (ch / "specs/auth").mkdir(parents=True, exist_ok=True)
        (ch / "specs/auth/spec.md").write_text(
            "# Auth (Delta)\n\n## ADDED Requirements\n\n"
            "### Requirement: [REQ-AUTH-002] Logout\nThe system SHALL log users out.\n\n"
            "#### Scenario: ok\n- **WHEN** logout\n- **THEN** revoked\n",
            encoding="utf-8",
        )
    dec_line = "- [x] [DEC-01] Proceed with auth update" if checked else "- [ ] [DEC-01] Proceed with auth update"
    (ch / "proposal.md").write_text(
        f"# {slug}\n\n## Why\nUpdate auth behavior cleanly to satisfy production requirements and tests.\n\n"
        f"## What changes\n- auth\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\n{dec_line}\n",
        encoding="utf-8",
    )
    req_ref = "" if skip_specs else " [REQ-AUTH-002]"
    (ch / "tasks.md").write_text(
        f"## File Plan\n{file_plan}\n\n## 1. Impl\n- [ ] 1.1 Update{req_ref} — verify: pytest\n",
        encoding="utf-8",
    )
    return ch


class GuardCheckV2Tests(unittest.TestCase):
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

    def test_rule1_global_safety_hard_blocks_and_safe_allowances(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env_warn = self._base_env(td, mode="warn")
            repo = td / "plain"
            repo.mkdir()

            blocked_cmds = [
                "git add -A",
                "git add .",
                "git add -u",
                "git commit -am 'all'",
                "git add -f .env",
                "git push -f origin main",
                "git push --force origin master",
                "git push origin :main",
                "git reset --hard HEAD~1",
                "git checkout -- .",
                "git restore .",
                "git clean -fd",
                "git stash drop",
                "rm -rf /",
                "rm -rf ~",
                "rm -rf .git",
                "docker compose down -v",
                "psql -c 'DROP TABLE users;'",
                "sqlite3 prod.db 'DELETE FROM sessions;'",
                "echo SECRET=1 > .env",
                "cp bad.txt .env.local",
                "bash -c 'git add -A'",
            ]
            for cmd in blocked_cmds:
                res = _run_hook(
                    {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "s1", "tool_name": "Bash", "tool_input": {"command": cmd}},
                    repo,
                    env_warn,  # Rule 1 MUST stay hard-blocked even in warn mode!
                )
                self.assertTrue(_is_denied(res), f"Rule 1 failed to hard-block `{cmd}` in warn mode: {res}")

            allowed_cmds = [
                "git add src/a.py tests/test_a.py",
                "git push --force-with-lease origin feat-branch",
                "git checkout -- src/a.py",
                "cp .env.example .env",
                "cp .env.example .env.local",
                "sqlite3 :memory: 'DROP TABLE t;'",
                "psql -c \"SELECT 'DROP TABLE x'\"",
                "psql -c 'DELETE FROM sessions WHERE expired = 1;'",
                "echo hi | tee >(cat >/dev/null)",
                "rm -rf /tmp/throwaway-audit-dir",
            ]
            for cmd in allowed_cmds:
                res = _run_hook(
                    {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "s1", "tool_name": "Bash", "tool_input": {"command": cmd}},
                    repo,
                    env_warn,
                )
                self.assertFalse(_is_denied(res), f"Rule 1 falsely blocked safe cmd `{cmd}`: {res}")

            # Structured Write to .env blocked; .env.example allowed
            r_env = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "s1", "tool_name": "Write", "tool_input": {"file_path": ".env", "content": "A=1"}}, repo, env_warn)
            self.assertTrue(_is_denied(r_env))
            r_ex = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "s1", "tool_name": "Write", "tool_input": {"file_path": ".env.example", "content": "A=\n"}}, repo, env_warn)
            self.assertFalse(_is_denied(r_ex))

    def test_tier0_tier1_file_plan_and_docs_freedom(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = self._base_env(td)
            repo = td / "managed"
            _setup_managed_repo(repo, env)

            # Docs, README, tests, and companion configs are ALWAYS free to edit!
            for free_p in ("README.md", "docs/arch.md", "tests/test_app.py", "pyproject.toml"):
                r = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "s2", "turn_id": "t1", "tool_name": "Edit", "tool_input": {"file_path": free_p}}, repo, env)
                self.assertFalse(_is_denied(r), f"Non-prod file `{free_p}` falsely blocked: {r}")

            # Tier 0 (0 active changes): 1 non-structural source file allowed; 2nd file blocked; structural file blocked!
            r1 = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "s2", "turn_id": "t1", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, repo, env)
            self.assertFalse(_is_denied(r1), r1)
            r2 = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "s2", "turn_id": "t1", "tool_name": "Edit", "tool_input": {"file_path": "src/other.py"}}, repo, env)
            self.assertTrue(_is_denied(r2), "Tier 0 allowed editing a 2nd distinct prod source file!")
            r_str = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "s2", "turn_id": "t2", "tool_name": "Write", "tool_input": {"file_path": "migrations/001.sql", "content": "CREATE TABLE t(id int);"}}, repo, env)
            self.assertTrue(_is_denied(r_str), "Tier 0 allowed structural migration file!")

            # Active change with unchecked [DEC-01] blocks code edit
            ch = _write_change(repo, "c1", checked=False, file_plan="- [Modify] `src/app.py`")
            r_dec = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "s2", "turn_id": "t3", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, repo, env)
            self.assertTrue(_is_denied(r_dec), "Allowed code edit with open [DEC-01]!")

            # Approve [DEC-01] in Turn 4 -> listed file allowed, unlisted file blocked!
            (ch / "proposal.md").write_text((ch / "proposal.md").read_text(encoding="utf-8").replace("- [ ] [DEC-01]", "- [x] [DEC-01]"), encoding="utf-8")
            r_ok = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "s2", "turn_id": "t4", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, repo, env)
            self.assertFalse(_is_denied(r_ok), f"Approved File Plan target falsely blocked: {r_ok}")
            r_un = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "s2", "turn_id": "t4", "tool_name": "Edit", "tool_input": {"file_path": "src/other.py"}}, repo, env)
            self.assertTrue(_is_denied(r_un), "Unlisted prod file escaped File Plan gate!")

    def test_turn_start_dec_anti_self_signoff_and_turn2_human_approval(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = self._base_env(td)
            repo = td / "dec_repo"
            _setup_managed_repo(repo, env)

            # Turn 1 starts with 0 changes -> snapshot has {} -> agent creates pre-checked proposal -> next write BLOCKED!
            _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sd", "turn_id": "turn1", "tool_name": "Write", "tool_input": {"file_path": "specs/changes/c1/proposal.md"}}, repo, env)
            ch = _write_change(repo, "c1", checked=True)
            r_self = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sd", "turn_id": "turn1", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, repo, env)
            self.assertTrue(_is_denied(r_self), f"Same-turn self-signed [DEC-01] escaped: {r_self}")
            # Editing proposal.md itself to revert [x] -> [ ] MUST remain allowed!
            r_fix = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sd", "turn_id": "turn1", "tool_name": "Edit", "tool_input": {"file_path": "specs/changes/c1/proposal.md"}}, repo, env)
            self.assertFalse(_is_denied(r_fix), "Deadlocked reverting self-signed proposal!")

            # Turn 2: proposal existed as `[ ]` at Turn-2 start -> human approves in chat -> checking `[x]` on Turn 2 ALLOWS!
            (ch / "proposal.md").write_text((ch / "proposal.md").read_text(encoding="utf-8").replace("- [x] [DEC-01]", "- [ ] [DEC-01]"), encoding="utf-8")
            _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sd", "turn_id": "turn2", "tool_name": "Edit", "tool_input": {"file_path": "specs/changes/c1/proposal.md"}}, repo, env)
            (ch / "proposal.md").write_text((ch / "proposal.md").read_text(encoding="utf-8").replace("- [ ] [DEC-01]", "- [x] [DEC-01]"), encoding="utf-8")
            r_t2 = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sd", "turn_id": "turn2", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, repo, env)
            self.assertFalse(_is_denied(r_t2), f"Turn-2 human-approved sign-off falsely deadlocked: {r_t2}")

    def test_h1_living_spec_archive_immutability_and_tmp_clone_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = self._base_env(td)
            repo = td / "h1_repo"
            _setup_managed_repo(repo, env)

            # Direct `rm specs/auth/spec.md` BLOCKED even with 0 active changes!
            r_rm = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sh1", "turn_id": "t1", "tool_name": "Bash", "tool_input": {"command": "rm specs/auth/spec.md"}}, repo, env)
            self.assertTrue(_is_denied(r_rm), "Allowed manual rm of living spec with 0 active changes!")

            # Direct edit of living spec with active change BLOCKED; pure `git checkout -- specs/auth/spec.md` ALLOWED!
            _write_change(repo, "c1", checked=True)
            r_ed = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sh1", "turn_id": "t2", "tool_name": "Edit", "tool_input": {"file_path": "specs/auth/spec.md"}}, repo, env)
            self.assertTrue(_is_denied(r_ed), "Allowed direct edit of living spec while active change exists!")
            r_rst = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sh1", "turn_id": "t2", "tool_name": "Bash", "tool_input": {"command": "git checkout -- specs/auth/spec.md"}}, repo, env)
            self.assertFalse(_is_denied(r_rst), f"Pure git restore of living spec blocked: {r_rst}")

            # Direct edit inside changes/archive/ BLOCKED; compliant mv archive ALLOWED
            r_ar = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sh1", "turn_id": "t2", "tool_name": "Write", "tool_input": {"file_path": "specs/changes/archive/2026-01-01-old/proposal.md"}}, repo, env)
            self.assertTrue(_is_denied(r_ar), "Allowed direct write inside changes/archive/!")
            r_mv = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sh1", "turn_id": "t2", "tool_name": "Bash", "tool_input": {"command": "mv specs/changes/c1 specs/changes/archive/2026-12-26-c1"}}, repo, env)
            self.assertFalse(_is_denied(r_mv), f"Compliant archive mv blocked: {r_mv}")

            # Scratch clone cleanup under /tmp MUST be allowed even if it contains specs/changes/archive/
            r_tmp = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sh1", "turn_id": "t2", "tool_name": "Bash", "tool_input": {"command": f"rm -rf {repo}"}}, td, env)
            self.assertFalse(_is_denied(r_tmp), f"Throwaway /tmp spec-repo cleanup falsely blocked: {r_tmp}")

    def test_three_hosts_warn_mode_monorepo_and_session_start(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = self._base_env(td)
            # Monorepo subpackage
            mtop = td / "mono"
            mpkg = mtop / "packages/api"
            _setup_managed_repo(mpkg, env)
            _write_change(mpkg, "c-api", checked=False)

            # Claude Code deny shape
            rc = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(mpkg), "session_id": "sc", "turn_id": "t1", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, mpkg, env)
            self.assertEqual(rc.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # Antigravity deny shape + MCP apply_edits + SessionStart HUD
            ra = _run_hook(
                {"hookEventName": "PreToolUse", "cwd": str(mpkg), "conversationId": "ag1", "toolCall": {"name": "edit_file", "args": {"Path": str(mpkg / "src/app.py")}}},
                mpkg,
                env,
            )
            self.assertEqual(ra.get("decision"), "deny")
            ra_mcp = _run_hook(
                {"hookEventName": "PreToolUse", "cwd": str(mpkg), "conversationId": "ag1", "toolCall": {"name": "mcp_agy-fast_fast_apply_edits", "args": {"cwd": str(mpkg), "edits": [{"path": "src/app.py", "hunks": []}]}}},
                mpkg,
                env,
            )
            self.assertEqual(ra_mcp.get("decision"), "deny")
            ss_agy = _run_hook({"hookEventName": "SessionStart", "cwd": str(mpkg), "conversationId": "ag1"}, mpkg, env)
            self.assertIn("c-api", json.dumps(ss_agy))

            # Codex apply_patch deny + warn-mode downgrade
            patch_txt = "*** Begin Patch\n*** Update File: src/app.py\n@@\n-X = 1\n+X = 2\n*** End Patch\n"
            rx = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(mpkg), "session_id": "cx1", "turn_id": "t1", "tool_name": "apply_patch", "tool_input": {"input": patch_txt}}, mpkg, env)
            self.assertTrue(_is_denied(rx))
            env_w = {**env, "TOOLKIT_GUARD_MODE": "warn"}
            rx_w = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(mpkg), "session_id": "cx1", "turn_id": "t1", "tool_name": "apply_patch", "tool_input": {"input": patch_txt}}, mpkg, env_w)
            self.assertFalse(_is_denied(rx_w))
            self.assertIn("[guard_check warn]", rx_w.get("hookSpecificOutput", {}).get("additionalContext", ""))
            self.assertTrue(Path(env_w["TOOLKIT_GUARD_LOG"]).is_file())


if __name__ == "__main__":
    unittest.main()
