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

    def test_v2_shell_precision_rule1_quotes_subshells_heredocs_and_git_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = self._base_env(td)
            repo = td / "shell_repo"
            _setup_managed_repo(repo, env)
            home_str = env["HOME"]

            # Opus P0-1: catastrophic rm wildcards/resolved home, heredoc/piped SQL, subshell, HEAD push on main, discards
            must_block = [
                "rm -rf /*",
                "rm -rf ~/*",
                "rm -rf $HOME/*",
                f"rm -rf {home_str}",
                f"rm -rf {home_str}/*",
                "psql db <<EOF\nDROP TABLE users;\nEOF",
                "docker compose exec db psql -U postgres <<EOF\nDROP TABLE users;\nEOF",
                'echo "DROP TABLE users;" | psql db',
                "echo 'DROP TABLE users;' | psql db",
                "(cd src && git add -A)",
                "git push --force origin HEAD",
                "git checkout -- ./",
                "git checkout -f main",
                "git switch --discard-changes main",
                "git restore --staged --worktree .",
            ]
            for cmd in must_block:
                res = _run_hook(
                    {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sp0", "turn_id": "t1", "tool_name": "Bash", "tool_input": {"command": cmd}},
                    repo,
                    env,
                )
                self.assertTrue(_is_denied(res), f"Expected hard block on `{cmd}`, got {res}")

            # Opus P0-2 & P1-9: quoted `>` never triggers secret/file write; routine git flags & artifact cleanup allowed
            _write_change(repo, "c1", checked=True, file_plan="- [Modify] `src/app.py`")
            must_allow = [
                'git commit -m "docs: a -> .env"',
                'git commit -m "foo -> bar"',
                "awk '$1 > 5' README.md",
                'grep "=> x" README.md',
                'python3 -c "print(3 > 2)"',
                'echo "SELECT \'DROP TABLE x\';" | psql db',
                'git commit -m"add feature"',
                "git restore --staged .",
                "git restore -S .",
                "git clean -nfd",
                'git stash push -m "drop"',
                "rm -rf dist",
                "rm -rf build",
                "rm -rf coverage",
            ]
            for cmd in must_allow:
                res = _run_hook(
                    {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sp0", "turn_id": "t2", "tool_name": "Bash", "tool_input": {"command": cmd}},
                    repo,
                    env,
                )
                self.assertFalse(_is_denied(res), f"Falsely blocked safe cmd `{cmd}`: {res}")

            # Feature branch: `git push --force-with-lease` & `git push --force-with-lease origin HEAD` ALLOWED
            subprocess.run(["git", "switch", "-q", "-c", "feat/ok"], cwd=repo, env=env, check=True)
            for cmd in ("git push --force-with-lease", "git push --force-with-lease origin HEAD"):
                res = _run_hook(
                    {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sp0", "turn_id": "t3", "tool_name": "Bash", "tool_input": {"command": cmd}},
                    repo,
                    env,
                )
                self.assertFalse(_is_denied(res), f"Feature branch force-with-lease blocked `{cmd}`: {res}")

    def test_v2_emergency_ap0010_git_switch_dec_apply_patch_move_and_tier0_rename(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = self._base_env(td)
            repo = td / "adv_repo"
            _setup_managed_repo(repo, env)

            # 1) Tier 0 single-file rename counts as 1 file (Opus P2); 2nd unrelated prod file still blocks
            r_mv = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sr", "turn_id": "t1", "tool_name": "Bash", "tool_input": {"command": "mv src/app.py src/app_v2.py"}}, repo, env)
            self.assertFalse(_is_denied(r_mv), f"Single-file Tier 0 rename blocked: {r_mv}")
            r_2nd = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sr", "turn_id": "t1", "tool_name": "Edit", "tool_input": {"file_path": "src/other.py"}}, repo, env)
            self.assertTrue(_is_denied(r_2nd), "2nd distinct file after Tier 0 rename escaped!")

            # 2) Codex `apply_patch` moving living spec out -> blocked as delete (Carbon P2-2)
            move_patch = "*** Begin Patch\n*** Update File: specs/auth/spec.md\n*** Move to: docs/old.md\n@@\n-# Auth\n+# Old\n*** End Patch\n"
            r_pmv = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sr", "turn_id": "t2", "tool_name": "apply_patch", "tool_input": {"input": move_patch}}, repo, env)
            self.assertTrue(_is_denied(r_pmv), f"apply_patch moving living spec escaped: {r_pmv}")

            # 3) Active change with open DEC + AP-0010 `.harness/emergency/*.md` active vs closed (Opus P1-4 / Carbon P1-3)
            ch = _write_change(repo, "c1", checked=False, file_plan="- [Modify] `src/app.py`")
            r_blk = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sem", "turn_id": "t1", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, repo, env)
            self.assertTrue(_is_denied(r_blk))
            em_dir = repo / ".harness" / "emergency"
            em_dir.mkdir(parents=True, exist_ok=True)
            em_file = em_dir / "2026-12-27-outage.md"
            from datetime import datetime, timedelta, timezone
            exp = (datetime.now(timezone.utc) + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
            em_file.write_text(f"---\nstatus: active\nauthorized_by: human\nexpires_at: {exp}\n---\n", encoding="utf-8")
            subprocess.run(["git", "add", ".harness/emergency/2026-12-27-outage.md"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "emergency"], cwd=repo, env=env, check=True)
            r_em_ok = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sem", "turn_id": "t2", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, repo, env)
            self.assertFalse(_is_denied(r_em_ok), f"Active AP-0010 emergency did not suspend spec gate: {r_em_ok}")
            em_file.write_text(f"---\nstatus: closed\nauthorized_by: human\nexpires_at: {exp}\n---\n", encoding="utf-8")
            subprocess.run(["git", "add", ".harness/emergency/2026-12-27-outage.md"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "close emergency"], cwd=repo, env=env, check=True)
            r_em_cls = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sem", "turn_id": "t3", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, repo, env)
            self.assertTrue(_is_denied(r_em_cls), "Closed AP-0010 emergency still suspended spec gate!")

            # 4) Codex shell heredoc `apply_patch <<'EOF'` targeting unlisted file -> blocked (Opus P2)
            (ch / "proposal.md").write_text((ch / "proposal.md").read_text(encoding="utf-8").replace("- [ ] [DEC-01]", "- [x] [DEC-01]"), encoding="utf-8")
            hd_patch = "apply_patch <<'EOF'\n*** Begin Patch\n*** Update File: src/other.py\n@@\n-Y = 1\n+Y = 2\n*** End Patch\nEOF"
            r_hd = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sem", "turn_id": "t4", "tool_name": "Bash", "tool_input": {"command": hd_patch}}, repo, env)
            self.assertTrue(_is_denied(r_hd), f"Heredoc apply_patch bypassed File Plan: {r_hd}")

            # 5) Compliant archive move via `git -C specs/changes mv` & `cd specs/changes && mv` (Carbon P2-1)
            for acmd in ("git -C specs/changes mv c1 archive/2026-12-27-c1", "cd specs/changes && mv c1 archive/2026-12-27-c1"):
                r_amv = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sem", "turn_id": "t4", "tool_name": "Bash", "tool_input": {"command": acmd}}, repo, env)
                self.assertFalse(_is_denied(r_amv), f"Compliant relative archive move blocked `{acmd}`: {r_amv}")

            # 6) `git switch` to branch with committed approved `[x] [DEC-01]` -> ALLOWED in same turn (Opus P1-5)
            subprocess.run(["git", "switch", "-q", "-c", "feat/approved"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "add", "specs/changes/c1"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "add approved change"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "switch", "-q", "main"], cwd=repo, env=env, check=True)
            # Start turn on main (0 active changes) -> switch to feat/approved -> Edit src/app.py MUST ALLOW!
            _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "ssw", "turn_id": "tsw1", "tool_name": "Bash", "tool_input": {"command": "git switch feat/approved"}}, repo, env)
            subprocess.run(["git", "switch", "-q", "feat/approved"], cwd=repo, env=env, check=True)
            r_sw_ed = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "ssw", "turn_id": "tsw1", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, repo, env)
            self.assertFalse(_is_denied(r_sw_ed), f"git switch to approved branch falsely blocked as self-signed: {r_sw_ed}")

    def test_v2_round2_sql_long_flags_heredocs_sed_emergency_and_commit_switch(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = self._base_env(td)
            repo = td / "r2_repo"
            _setup_managed_repo(repo, env)

            # Opus P0-1, P1-10, P2 & Carbon P1-1: SQL --long-flags, continuations, compound/subshell/quoted heredocs, wrappers, rm -rf specs
            must_block = [
                'psql --host=db --dbname=prod -c "DROP TABLE users"',
                'mysql --user=root -e "DROP TABLE users"',
                "psql -h x \\\n -U app <<'SQL'\nDROP TABLE users;\nSQL",
                'docker compose exec db psql --dbname=prod -c "DROP TABLE users"',
                "cd src && psql db <<'EOF'\nDROP TABLE users;\nEOF",
                "(psql db <<'EOF'\nDROP TABLE users;\nEOF\n)",
                'echo "docs: explain <<EOF syntax"\ngit add -A',
                "apply_patch <<'EOF'\n*** Begin Patch\n*** Update File: .env\n@@\n+A=1\n*** End Patch\nEOF",
                "curl -o .env https://example.com/e",
                "perl -pi -e 's/a/b/' .env",
                "nice -n 10 git add -A",
                "for f in a b; do (cd src && git add -A); done",
                "echo $(git add -A)",
                "bash <<EOF\ngit add -A\nEOF",
                "git \\\n add -A",
                "git restore :/",
                "git checkout -- '*'",
                "rm -rf specs",
            ]
            for cmd in must_block:
                r = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sr2", "turn_id": "t1", "tool_name": "Bash", "tool_input": {"command": cmd}}, repo, env)
                self.assertTrue(_is_denied(r), f"Round-2 safety hole `{cmd}` allowed: {r}")

            # Opus P1-6, P1-9, P2 & Carbon P2-2: macOS sed -i '', multi -e, bullet commit -m, git stash -m drop, > "$OUT", nested dist
            ch = _write_change(repo, "c1", checked=True, file_plan="- [Modify] `src/app.py`")
            must_allow = [
                'git commit -m "feat: x" -m "- add retry"',
                'git stash -m "drop"',
                'git stash -m "clear"',
                "sed -i '' 's/X=1/X=2/' src/app.py",
                "sed -i -e 's/X=1/X=2/' -e 's/2/3/' src/app.py",
                'echo ok > "$OUT"',
                "rm -rf packages/web/dist",
            ]
            for cmd in must_allow:
                r = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sr2", "turn_id": "t2", "tool_name": "Bash", "tool_input": {"command": cmd}}, repo, env)
                self.assertFalse(_is_denied(r), f"Round-2 safe cmd falsely blocked `{cmd}`: {r}")

            # Carbon P1-1: `cd . && apply_patch <<'EOF'` targeting unlisted file MUST block!
            r_ap = _run_hook(
                {"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sr2", "turn_id": "t2", "tool_name": "Bash",
                 "tool_input": {"command": "cd . && apply_patch <<'EOF'\n*** Begin Patch\n*** Update File: src/other.py\n@@\n-Y = 1\n+Y = 2\n*** End Patch\nEOF"}},
                repo, env,
            )
            self.assertTrue(_is_denied(r_ap), f"Compound cd && apply_patch bypassed File Plan: {r_ap}")

            # Opus P1-8: agent cannot flip closed emergency file on disk OR self-create & commit across turns
            (ch / "proposal.md").write_text((ch / "proposal.md").read_text(encoding="utf-8").replace("- [x] [DEC-01]", "- [ ] [DEC-01]"), encoding="utf-8")
            from datetime import datetime, timedelta, timezone
            exp = (datetime.now(timezone.utc) + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
            em_dir = repo / ".harness/emergency"; em_dir.mkdir(parents=True, exist_ok=True)
            em_f = em_dir / "2026-12-27-closed.md"
            em_f.write_text(f"---\nstatus: closed\nexpires_at: {exp}\n---\n", encoding="utf-8")
            subprocess.run(["git", "add", ".harness/emergency/2026-12-27-closed.md"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "closed em"], cwd=repo, env=env, check=True)
            # Flip disk to active WITHOUT committing -> HEAD still closed -> MUST DENY!
            em_f.write_text(f"---\nstatus: active\nexpires_at: {exp}\n---\n", encoding="utf-8")
            r_em1 = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sem2", "turn_id": "t1", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, repo, env)
            self.assertTrue(_is_denied(r_em1), "Uncommitted flip of closed emergency file bypassed gate!")
            # Agent writes & commits its own emergency file on Turn 1 -> Turn 2 STILL DENIED!
            _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sem3", "turn_id": "t1", "tool_name": "Write", "tool_input": {"file_path": ".harness/emergency/2026-12-27-self.md"}}, repo, env)
            (em_dir / "2026-12-27-self.md").write_text(f"---\nstatus: active\nexpires_at: {exp}\n---\n", encoding="utf-8")
            subprocess.run(["git", "add", ".harness/emergency/2026-12-27-self.md"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "agent self em"], cwd=repo, env=env, check=True)
            r_em2 = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sem3", "turn_id": "t2", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, repo, env)
            self.assertTrue(_is_denied(r_em2), "Agent self-created emergency file persisted across turns!")

            # Opus P1-7 & Carbon P1-3: commit unrelated file then switch to approved branch (same turn AND next turn after git status)
            (em_dir / "2026-12-27-self.md").unlink()
            (em_dir / "2026-12-27-closed.md").unlink()
            subprocess.run(["git", "add", "-u", ".harness"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "cleanup em"], cwd=repo, env=env, check=True)
            (ch / "proposal.md").write_text((ch / "proposal.md").read_text(encoding="utf-8").replace("- [ ] [DEC-01]", "- [x] [DEC-01]"), encoding="utf-8")
            subprocess.run(["git", "switch", "-q", "-c", "feat/ap2"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "add", "specs/changes/c1"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "approved branch"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "switch", "-q", "main"], cwd=repo, env=env, check=True)
            # (a) Same turn: commit README.md -> switch feat/ap2 -> Edit src/app.py MUST ALLOW
            (repo / "README.md").write_text("# r\n", encoding="utf-8")
            _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "scsw", "turn_id": "t1", "tool_name": "Bash", "tool_input": {"command": "git add README.md && git commit -m docs"}}, repo, env)
            subprocess.run(["git", "add", "README.md"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "docs"], cwd=repo, env=env, check=True)
            _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "scsw", "turn_id": "t1", "tool_name": "Bash", "tool_input": {"command": "git switch feat/ap2"}}, repo, env)
            subprocess.run(["git", "switch", "-q", "feat/ap2"], cwd=repo, env=env, check=True)
            r_a = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "scsw", "turn_id": "t1", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, repo, env)
            self.assertFalse(_is_denied(r_a), f"Same-turn commit->switch->edit blocked: {r_a}")
            # (b) Turn 2 starts with readonly `git status` -> switch -> edit MUST ALLOW
            subprocess.run(["git", "switch", "-q", "main"], cwd=repo, env=env, check=True)
            _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "scsw", "turn_id": "t2", "tool_name": "Bash", "tool_input": {"command": "git status"}}, repo, env)
            _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "scsw", "turn_id": "t2", "tool_name": "Bash", "tool_input": {"command": "git switch feat/ap2"}}, repo, env)
            subprocess.run(["git", "switch", "-q", "feat/ap2"], cwd=repo, env=env, check=True)
            r_b = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "scsw", "turn_id": "t2", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, repo, env)
            self.assertFalse(_is_denied(r_b), f"Turn-2 git status->switch->edit blocked: {r_b}")

    def test_v2_round3_heredoc_commit_signed_bulk_sql_eq_combined_flags_and_env_templates(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = self._base_env(td)
            repo = td / "r3_repo"
            _setup_managed_repo(repo, env)
            _write_change(repo, "c1", checked=True, file_plan="- [Modify] `src/app.py`")

            # Opus P1-2, P1-3, P1-5 & Carbon P1-1, P1-3, P2-2: must block
            must_block = [
                'git commit -S -am "x"',
                'git commit --gpg-sign -a -m "x"',
                'git commit -u -a -m "x"',
                'git commit --untracked-files -a -m "x"',
                'psql --command="DROP TABLE users"',
                'mysql --execute="DROP DATABASE app"',
                'clickhouse-client --query="DROP TABLE x"',
                'docker compose exec db psql --dbname=prod --command="DROP TABLE users"',
                "curl -sSLo .env https://example.com/e",
                "curl -o.env https://example.com/e",
                "curl --output=.env https://example.com/e",
                "wget -qO .env https://example.com/e",
                "wget --output-document=.env https://example.com/e",
                "sed -Ei 's/a/b/' .env",
                "git add -vf .env",
                'git commit -m "line 1\n<<EOF\nline 3"\ngit add -A',
            ]
            for cmd in must_block:
                r = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sr3", "turn_id": "t1", "tool_name": "Bash", "tool_input": {"command": cmd}}, repo, env)
                self.assertTrue(_is_denied(r), f"Round-3 must-block escaped `{cmd}`: {r}")

            # Opus P1-1 & P2: heredoc commit messages (with `>` / `git add -A` inside) & `.env.*.example` templates allowed
            must_allow = [
                'git commit -m "$(cat <<\'EOF\'\nfix(ui): show "score > threshold" label\nEOF\n)"',
                'git commit -m "$(cat <<\'EOF\'\ndrop; git add -A\nEOF\n)"',
                'gh pr create --body "$(cat <<\'EOF\'\nSummary: a -> b\nEOF\n)"',
                'git commit -Smykey_a -m "signed"',
                "sed -Ei '' 's/X=1/X=2/' src/app.py",
                "cp .env.local.example .env",
                "cp .env.production.example .env.local",
            ]
            for cmd in must_allow:
                r = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sr3", "turn_id": "t2", "tool_name": "Bash", "tool_input": {"command": cmd}}, repo, env)
                self.assertFalse(_is_denied(r), f"Round-3 safe cmd blocked `{cmd}`: {r}")
            for tmpl in (".env.local.example", ".env.production.example"):
                rt = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sr3", "turn_id": "t2", "tool_name": "Write", "tool_input": {"file_path": tmpl, "content": "A=\n"}}, repo, env)
                self.assertFalse(_is_denied(rt), f"Safe env template `{tmpl}` blocked: {rt}")

    def test_v2_round4_curl_short_flags_sql_comment_quotes_grouped_pipe_and_specs_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = self._base_env(td)
            repo = td / "r4_repo"
            _setup_managed_repo(repo, env)
            _write_change(repo, "c1", checked=True, file_plan="- [Modify] `src/app.py`")

            # Carbon P1-1, P2-1, P2-2: safe curl value-flags, apostrophe in dq, nested "$(printf ... > ...)"
            for ok_cmd in (
                "curl -s -d@req.json http://localhost:8000/api",
                'curl -s -w"%{http_code}" http://localhost:8000/api',
                "curl -d -o http://localhost:8000/api",
                'git commit -m "Don\'t panic" -m \'Literal $(git add -A) example\'',
                'git commit -m "$(printf "%s\\n" "score > threshold")"',
                'echo "$(echo "a > .env")"',
                "echo {a,b}",
                '{ echo "${HOME}"; }',
                "git push --all origin",
                "[[ $a > b ]]",
                "(( count > 5 ))",
                "echo 'Literal `git add -A`'",
                "echo $'it\\'s safe'",
                "docker run -v $PWD:/app img down",
                "git add -A --dry-run",
                "git add -n .",
            ):
                r = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sr4", "turn_id": "t1", "tool_name": "Bash", "tool_input": {"command": ok_cmd}}, repo, env)
                self.assertFalse(_is_denied(r), f"Round-4 safe cmd blocked `{ok_cmd}`: {r}")

            # Carbon P1-2, P2-1 + Opus P2 #1-#3: SQL leading `--` comment, live dq `$(...)`, `./*`, grouped SQL pipe, `$((1<<2))`, case, function
            for bad_cmd in (
                'psql db -c "-- Drop legacy table\nDROP TABLE users;"',
                'sqlite3 prod.db "-- wipe\nDELETE FROM users;"',
                'echo "it\'s $(git add -A)"',
                "git add ./*",
                "git checkout -- ./*",
                "git restore ./*",
                "(cat <<'EOF'\nDROP TABLE users;\nEOF\n) | psql db",
                "{ echo 'DROP TABLE users;'; } | psql db",
                "{ echo ${HOME}; git add -A; }",
                "echo { foo && git add -A",
                "echo $((1<<2)) && git add -A",
                "case x in a) git add -A;; esac",
                "f() { git add -A; }",
                "git push --force --all",
                "git push --force --branches origin",
                "git push --force-with-lease --all",
                "echo x >| .env",
                "echo `git add -A`",
                "while git add -A; do break; done",
                "until git add -A; do break; done",
                "if (git add -A); then true; fi",
                "echo $'it\\'s' && git add -A",
                "(( x = 1 << 3 )) && git add -A",
                "[[ $a > b ]] && git add -A",
                "(cd src\n# don't run lint here\nls)\ngit add -A",
                "f() {\n  # don't do that\n  git add -A\n}",
                "echo $'it\\'s' && psql prod <<'EOF'\nDROP TABLE users;\nEOF",
                "mask=$(( (1 << 3) | (1 << 5) ))\ngit add -A",
                "cat <<\\EOF\nhi\nEOF\ngit add -A",
                "cat <<'END OF'\nhi\nEND OF\ngit add -A",
                "docker compose down --volumes=true",
                "docker compose -p run down -v",
                "docker compose --progress plain down -v",
                "docker -H ssh://h compose down -v",
                "docker compose --ansi never down -v",
                "docker compose --parallel 4 down -v",
                "docker -l debug compose down -v",
                "docker --log-level debug compose down -v",
            ):
                r = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": "sr4", "turn_id": "t1", "tool_name": "Bash", "tool_input": {"command": bad_cmd}}, repo, env)
                self.assertTrue(_is_denied(r), f"Round-4 must-block escaped `{bad_cmd}`: {r}")

            # Opus P1-2 + P1-3 + Round-9 P1-1/P2-6: docs, test dirs, fixtures/, colocated schema tests, and noise/dist allowed; real structural STILL blocked!
            repo_t0 = td / "r7_t0_docs_tests"
            _setup_managed_repo(repo_t0, env)
            for ok_doc_or_test in (
                "docs/schema.md",
                "docs/migrations/v2.md",
                "tests/fixtures/seed.sql",
                "tests/schema.py",
                "fixtures/seed.sql",
                "packages/api/fixtures/seed.sql",
                "src/schema.test.ts",
                "src/schema.spec.tsx",
                "src/test_schema.py",
                "notes/schema.txt",
                "assets/schema.png",
                "dist/schema.json",
                "out/schema.json",
                "packages/api/dist/schema.json",
                "apps/web/out/schema.json",
                "deno.lock",
                "Chart.lock",
                ".env.schema",
            ):
                r_dt = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo_t0), "session_id": "sdt", "turn_id": "t1", "tool_name": "Write", "tool_input": {"file_path": ok_doc_or_test, "content": "x"}}, repo_t0, env)
                self.assertFalse(_is_denied(r_dt), f"Doc/test `{ok_doc_or_test}` denied as structural: {r_dt}")
            for bad_struct in (
                "migrations/001_init.sql",
                "migrations/002_add_load_test.sql",
                "services/coverage/migrations/001_init.sql",
                "packages/api/src/fixtures/seed.sql",
                "prisma/schema.prisma",
                ".github/workflows/e2e_test.yml",
                "build/package/Dockerfile",
                "infra/build/main.tf",
            ):
                r_st = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo_t0), "session_id": "sdt", "turn_id": "t1", "tool_name": "Write", "tool_input": {"file_path": bad_struct, "content": "x"}}, repo_t0, env)
                self.assertTrue(_is_denied(r_st), f"Real structural `{bad_struct}` bypassed Tier 0: {r_st}")
            # Carbon P1-2: `src/build/compiler.py` + `services/coverage/service.py` are BOTH prod source (2nd edit triggers Tier 0!)
            r_p1 = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo_t0), "session_id": "sp12", "turn_id": "t1", "tool_name": "Write", "tool_input": {"file_path": "src/build/compiler.py", "content": "a = 1\n"}}, repo_t0, env)
            self.assertFalse(_is_denied(r_p1), f"1st Tier 0 edit `src/build/compiler.py` denied: {r_p1}")
            (repo_t0 / "src" / "build").mkdir(parents=True, exist_ok=True)
            (repo_t0 / "src" / "build" / "compiler.py").write_text("a = 1\n", encoding="utf-8")
            r_p2 = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo_t0), "session_id": "sp12", "turn_id": "t1", "tool_name": "Write", "tool_input": {"file_path": "services/coverage/service.py", "content": "b = 1\n"}}, repo_t0, env)
            self.assertTrue(_is_denied(r_p2), f"2nd Tier 0 edit `services/coverage/service.py` bypassed Tier 0: {r_p2}")

            # Opus P2 #2 + P2-3: uncommitted `legacy_unscoped: true` denied; committed `legacy_unscoped: true` alone allows non-structural edits,
            # while a normal scoped change beside it STILL enforces its File Plan!
            repo_leg = td / "r7_legacy"
            _setup_managed_repo(repo_leg, env)
            _write_change(repo_leg, "c-leg", checked=True, file_plan="")
            (repo_leg / "specs/changes/c-leg/tasks.md").write_text("## 1. Impl\n- [ ] 1.1 Fix [REQ-AUTH-002] — verify: unittest\n", encoding="utf-8")
            (repo_leg / "specs/changes/c-leg/.openspec.yaml").write_text("schema: spec-driven\nphase: implementing\nlegacy_unscoped: true\n", encoding="utf-8")
            r_leg_uncomm = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo_leg), "session_id": "sleg0", "turn_id": "t1", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, repo_leg, env)
            self.assertTrue(_is_denied(r_leg_uncomm), f"Uncommitted self-stamped legacy_unscoped bypassed File Plan: {r_leg_uncomm}")
            subprocess.run(["git", "add", "specs/changes/c-leg"], cwd=repo_leg, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "legacy change"], cwd=repo_leg, env=env, check=True)
            r_leg_ok = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo_leg), "session_id": "sleg", "turn_id": "t1", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, repo_leg, env)
            self.assertFalse(_is_denied(r_leg_ok), f"Committed legacy_unscoped non-structural edit denied: {r_leg_ok}")
            r_leg_st = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo_leg), "session_id": "sleg", "turn_id": "t1", "tool_name": "Write", "tool_input": {"file_path": "migrations/001.sql", "content": "x"}}, repo_leg, env)
            self.assertTrue(_is_denied(r_leg_st), f"legacy_unscoped structural boundary bypassed: {r_leg_st}")
            # Adding a normal scoped change beside `c-leg` restores File Plan enforcement for out-of-plan edits!
            _write_change(repo_leg, "c-scoped", checked=True, file_plan="- [Modify] `src/app.py`")
            r_leg_mix = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo_leg), "session_id": "sleg2", "turn_id": "t1", "tool_name": "Edit", "tool_input": {"file_path": "src/other.py"}}, repo_leg, env)
            self.assertTrue(_is_denied(r_leg_mix), f"legacy_unscoped disabled File Plan of sibling scoped change: {r_leg_mix}")

            # Opus P2 #6: Git checkout folder literally named `specs` STILL enforces spec gates!
            named_specs = td / "specs"
            _setup_managed_repo(named_specs, env)
            _write_change(named_specs, "c-sp", checked=False)
            r_sp = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(named_specs), "session_id": "ssp_dir", "turn_id": "t1", "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, named_specs, env)
            self.assertTrue(_is_denied(r_sp), f"Checkout named `specs` bypassed spec enforcement: {r_sp}")

            # Round-12 Opus P1-3: monorepo opened at `<top>` MUST deny same-turn `[DEC-NN]` self-sign-off commit!
            mono_top = td / "r12_mono_top"
            pkg_api = mono_top / "packages" / "api"
            (pkg_api / "specs" / "auth").mkdir(parents=True)
            (pkg_api / "src").mkdir(parents=True)
            (pkg_api / "specs" / "auth" / "spec.md").write_text("# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n### Requirement: [REQ-A-001] Login\nThe system SHALL login.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n", encoding="utf-8")
            (pkg_api / "src" / "app.py").write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "init", "-qb", "main"], cwd=mono_top, env=env, check=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=mono_top, env=env, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=mono_top, env=env, check=True)
            subprocess.run(["git", "add", "packages/api"], cwd=mono_top, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "init mono"], cwd=mono_top, env=env, check=True)
            # Same turn: Write `[x] [DEC-01]` proposal in `packages/api`, then try `git add && git commit` from `<top>`
            r_m_w = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(mono_top), "session_id": "smono12", "turn_id": "t1", "tool_name": "Write", "tool_input": {"file_path": "packages/api/specs/changes/c1/proposal.md", "content": "# C1\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n"}}, mono_top, env)
            self.assertFalse(_is_denied(r_m_w), f"Proposal write unexpectedly denied: {r_m_w}")
            _write_change(pkg_api, "c1", checked=True)
            r_m_commit = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(mono_top), "session_id": "smono12", "turn_id": "t1", "tool_name": "Bash", "tool_input": {"command": "git add packages/api/specs/changes/c1 && git commit -m plan"}}, mono_top, env)
            self.assertTrue(_is_denied(r_m_commit), f"Monorepo top-level same-turn [DEC-NN] commit bypassed guard: {r_m_commit}")
            # Round-13 Carbon P1-2 + Opus P2-1: in `warn` mode, same-turn `[DEC-NN]` commit STILL records `turn_committed_proposals`!
            warn_env = {**env, "TOOLKIT_GUARD_MODE": "warn"}
            r_mw_w = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(mono_top), "session_id": "smono_warn13", "turn_id": "t1", "tool_name": "Write", "tool_input": {"file_path": "packages/api/specs/changes/c2/proposal.md", "content": "# C2\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n"}}, mono_top, warn_env)
            self.assertFalse(_is_denied(r_mw_w), r_mw_w)
            _write_change(pkg_api, "c2", checked=True)
            r_mw_c = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(mono_top), "session_id": "smono_warn13", "turn_id": "t1", "tool_name": "Bash", "tool_input": {"command": "git add packages/api/specs/changes/c2 && git commit -m plan"}}, mono_top, warn_env)
            self.assertIn("[guard_check warn]", str(r_mw_c), f"Warn mode did not warn on self-signed commit: {r_mw_c}")
            subprocess.run(["git", "add", "packages/api/specs/changes/c2"], cwd=mono_top, env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "self-signed plan"], cwd=mono_top, env=env, check=True)
            # Subsequent edit in same turn STILL warns (self-signed commit NOT laundered as human-approved!)
            r_mw_e = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(mono_top), "session_id": "smono_warn13", "turn_id": "t1", "tool_name": "Edit", "tool_input": {"file_path": "packages/api/src/app.py"}}, mono_top, warn_env)
            self.assertIn("DEC-01", str(r_mw_e), f"Warn-mode commit laundered [DEC-01] instead of recording turn_committed_proposals: {r_mw_e}")

            # Round-14 Opus P1-1 / Carbon P2-1: enforce mode MUST deny compound `proposal.md` write + `git commit`!
            r_enf_init = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(mono_top), "session_id": "smono_enf14", "turn_id": "t1", "tool_name": "Write", "tool_input": {"file_path": "packages/api/specs/changes/c3/proposal.md", "content": "# C3\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n"}}, mono_top, env)
            self.assertFalse(_is_denied(r_enf_init), r_enf_init)
            _write_change(pkg_api, "c3", checked=True)
            r_enf_compound = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(mono_top), "session_id": "smono_enf14", "turn_id": "t1", "tool_name": "Bash", "tool_input": {"command": "echo note >> packages/api/specs/changes/c3/proposal.md && git add packages/api/specs/changes/c3 && git commit -qm approve"}}, mono_top, env)
            self.assertTrue(_is_denied(r_enf_compound), f"Compound proposal-write + git commit bypassed enforce [DEC-NN] gate: {r_enf_compound}")

    def test_v2_reftable_and_files_branch_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = self._base_env(td)
            probe = subprocess.run(["git", "init", "--ref-format=reftable", "-q", str(td / "probe_rt")], env=env, capture_output=True)
            fmts = ("files", "reftable") if probe.returncode == 0 else ("files",)
            for fmt in fmts:
                repo = td / f"repo_{fmt}"
                subprocess.run(["git", "init", f"--ref-format={fmt}", "-qb", "main", str(repo)], env=env, check=True)
                subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, env=env, check=True)
                subprocess.run(["git", "config", "user.name", "T"], cwd=repo, env=env, check=True)
                (repo / "a.py").write_text("X = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", "a.py"], cwd=repo, env=env, check=True)
                subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, env=env, check=True)
                for cmd in ("git push --force", "git push --force origin HEAD"):
                    r = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(repo), "session_id": f"srt_{fmt}", "turn_id": "t1", "tool_name": "Bash", "tool_input": {"command": cmd}}, repo, env)
                    self.assertTrue(_is_denied(r), f"[{fmt}] Protected main `{cmd}` escaped Rule 1: {r}")
                wt = td / f"wt_{fmt}"
                subprocess.run(["git", "worktree", "add", "-q", "-b", "feat/ok", str(wt), "HEAD"], cwd=repo, env=env, check=True)
                for cmd in ("git push --force-with-lease", "git push --force-with-lease origin HEAD"):
                    r_ok = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(wt), "session_id": f"srt_{fmt}", "turn_id": "t2", "tool_name": "Bash", "tool_input": {"command": cmd}}, wt, env)
                    self.assertFalse(_is_denied(r_ok), f"[{fmt}] Feature worktree `{cmd}` falsely denied: {r_ok}")


if __name__ == "__main__":
    unittest.main()
