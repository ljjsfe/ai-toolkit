#!/usr/bin/env python3
"""Tests for guard_check.py (PreToolUse physical gate across Claude Code, Codex, and Antigravity)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import guard_check  # noqa: E402

HOOK = Path(__file__).with_name("guard_check.py")

# Real PreToolUse stdin shapes captured during live CLI smoke tests (codex-cli 0.177.4, agy 1.6.1)
REAL_AGY_SAMPLE = {
    "artifactDirectoryPath": "/tmp/brain/conv-1",
    "conversationId": "2d9d7694-5f86-40a0-9b0c-4f5522979d2f",
    "cwd": "/tmp/repo",
    "hookEventName": "PreToolUse",
    "lastUserInput": "Run echo smoke_agy via run_command and reply ok.",
    "modelName": "gemini-4-neon-high",
    "rootConversationId": "2d9d7694-5f86-40a0-9b0c-4f5522979d2f",
    "stepIdx": 3,
    "toolCall": {
        "args": {"CommandLine": "echo smoke_agy", "WaitMsBeforeAsync": 5000, "toolSummary": "Echo smoke test"},
        "id": "call_982721144450333326",
        "name": "run_command",
    },
    "transcriptPath": "",
    "workspacePaths": ["/tmp/repo"],
}

REAL_CODEX_SAMPLE = {
    "session_id": "01a29630-a066-7030-a5b4-ba88aa4eef33",
    "turn_id": "01a29630-a2fa-7b11-bf59-19e836e24009",
    "transcript_path": None,
    "cwd": "/tmp/repo",
    "hook_event_name": "PreToolUse",
    "model": "gpt-6.3-astra",
    "permission_mode": "default",
    "tool_name": "Bash",
    "tool_input": {"command": "echo smoke_codex_trusted"},
    "tool_use_id": "exec-a325cdd0-2dbd-420d-b400-08d8c45884df",
}

REAL_CLAUDE_SAMPLE = {
    "session_id": "claude-sess-1",
    "transcript_path": "",
    "cwd": "/tmp/repo",
    "permission_mode": "default",
    "hook_event_name": "PreToolUse",
    "tool_name": "Bash",
    "tool_input": {"command": "echo smoke_claude"},
    "tool_use_id": "toolu_01abc",
}


VALID_PROPOSAL = """# Add quota

## Why
Single-tenant runaway loops can burn API budget without atomic quota checks in the request path.

## What changes
- billing: enforce atomic token quota

## Non-goals
- UI dashboard

## Decisions needing sign-off
{decisions}
"""

VALID_DELTA = """# Billing (Delta)

## Purpose
Tracks tenant token quotas.

## ADDED Requirements

### Requirement: [REQ-BILL-001] Atomic quota reservation
The system SHALL atomically reserve tokens before forwarding a request.

#### Scenario: Quota exceeded returns 429
- **WHEN** a tenant has insufficient remaining quota
- **THEN** the system rejects the request with HTTP 429
"""

VALID_TASKS = "- [ ] 1.1 enforce atomic quota [REQ-BILL-001]\n"


def make_managed_repo(root: Path, layout: str = "specs") -> Path:
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
    (root / "src" / "billing").mkdir(parents=True)
    (root / "src" / "billing" / "parser.py").write_text("def parse(x): return x\n", encoding="utf-8")
    (root / "src" / "billing" / "quota.py").write_text("def reserve(): return True\n", encoding="utf-8")
    if layout == "openspec":
        (root / "openspec" / "specs").mkdir(parents=True)
        (root / "openspec" / "changes").mkdir(parents=True)
        changes = root / "openspec" / "changes"
    else:
        (root / "specs" / "changes").mkdir(parents=True)
        changes = root / "specs" / "changes"
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
    return changes


def add_change(changes: Path, slug: str = "add-quota", decisions: str = "None",
               valid: bool = True, skip_specs: bool = False) -> Path:
    ch = changes / slug
    ch.mkdir(parents=True, exist_ok=True)
    (ch / "proposal.md").write_text(VALID_PROPOSAL.format(decisions=decisions), encoding="utf-8")
    (ch / "tasks.md").write_text(VALID_TASKS if valid else "- plain bullet no box\n", encoding="utf-8")
    if skip_specs:
        (ch / ".openspec.yaml").write_text("schema: spec-driven\nskip_specs: true\n", encoding="utf-8")
    else:
        (ch / "specs" / "billing").mkdir(parents=True, exist_ok=True)
        (ch / "specs" / "billing" / "spec.md").write_text(VALID_DELTA, encoding="utf-8")
    return ch


class GuardCheckTests(unittest.TestCase):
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

    def _run_hook(self, payload: dict, guard_dir: Path, mode: str | None = "enforce") -> dict:
        env = os.environ.copy()
        env["TOOLKIT_GUARD_DIR"] = str(guard_dir)
        if mode is None:
            env.pop("TOOLKIT_GUARD_MODE", None)
        else:
            env["TOOLKIT_GUARD_MODE"] = mode
        res = subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        return json.loads(res.stdout) if res.stdout.strip() else {}

    def test_three_host_allow_and_deny_wire_protocol(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            gdir = Path(tmp) / "guard-receipts"

            # Allow on all 3 hosts
            agy = json.loads(json.dumps(REAL_AGY_SAMPLE))
            agy["cwd"] = str(root)
            agy["workspacePaths"] = [str(root)]
            self.assertEqual(self._run_hook(agy, gdir), {"decision": "allow"})

            codex = json.loads(json.dumps(REAL_CODEX_SAMPLE))
            codex["cwd"] = str(root)
            self.assertEqual(self._run_hook(codex, gdir), {})

            claude = json.loads(json.dumps(REAL_CLAUDE_SAMPLE))
            claude["cwd"] = str(root)
            self.assertEqual(self._run_hook(claude, gdir), {})

            # Deny on all 3 hosts (git add -A)
            agy_deny = json.loads(json.dumps(agy))
            agy_deny["toolCall"]["args"]["CommandLine"] = "git add -A"
            out_agy = self._run_hook(agy_deny, gdir)
            self.assertEqual(out_agy.get("decision"), "deny")
            self.assertTrue(out_agy.get("reason"))

            codex_deny = json.loads(json.dumps(codex))
            codex_deny["tool_input"]["command"] = "git add -A"
            out_codex = self._run_hook(codex_deny, gdir)
            hso = out_codex.get("hookSpecificOutput", {})
            self.assertEqual(hso.get("hookEventName"), "PreToolUse")
            self.assertEqual(hso.get("permissionDecision"), "deny")
            self.assertTrue(hso.get("permissionDecisionReason"))

            claude_deny = json.loads(json.dumps(claude))
            claude_deny["tool_input"]["command"] = "git commit -am 'wip'"
            out_claude = self._run_hook(claude_deny, gdir)
            self.assertEqual(out_claude["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_global_high_risk_guardrails_git_and_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            gdir = Path(tmp) / "guard"
            for cmd in ("git add --all", "git commit -a -m x", "git push --force origin main", "git push -f origin master"):
                p = dict(REAL_CODEX_SAMPLE, cwd=str(root), tool_name="Bash", tool_input={"command": cmd})
                out = self._run_hook(p, gdir)
                self.assertEqual(out.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", cmd)

            for secret_path in (str(root / ".env"), str(root / ".env.local"), str(root / "certs/server.key"), str(root / "tls.pem")):
                p = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), tool_name="Write", tool_input={"file_path": secret_path, "content": "SECRET=1"})
                out = self._run_hook(p, gdir)
                self.assertEqual(out.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", secret_path)

            # .env.example is allowed
            ok = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), tool_name="Write", tool_input={"file_path": str(root / ".env.example"), "content": "FOO=\n"})
            self.assertEqual(self._run_hook(ok, gdir), {})

    def test_empty_changes_tier0_single_source_file_allowed_second_denied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            make_managed_repo(root)
            gdir = Path(tmp) / "guard"

            # Pre-existing dirty file must NOT count against agent's Tier 0 budget
            (root / "src" / "billing" / "unrelated_dirty.py").write_text("# user dirty\n", encoding="utf-8")

            # Editing 1 source file (even in billing/) + its test file is allowed (T4 fast lane!)
            transcript = Path(tmp) / "transcript.jsonl"
            transcript.write_text("", encoding="utf-8")
            p1 = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(transcript),
                      tool_name="Edit", tool_input={"file_path": str(root / "src/billing/parser.py")})
            self.assertEqual(self._run_hook(p1, gdir), {})

            # Record first edit in transcript, then edit test file -> still allowed
            entries = [
                {"type": "user", "message": {"content": "fix parse_amount"}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Edit", "input": {"file_path": str(root / "src/billing/parser.py")}},
                ]}},
            ]
            transcript.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
            p_test = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(transcript),
                          tool_name="Write", tool_input={"file_path": str(root / "tests/test_parser.py")})
            self.assertEqual(self._run_hook(p_test, gdir), {})

            # Attempting to edit a 2nd production source file -> DENIED!
            p2 = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(transcript),
                      tool_name="Edit", tool_input={"file_path": str(root / "src/billing/quota.py")})
            out2 = self._run_hook(p2, gdir)
            self.assertEqual(out2.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # Structural irreversible boundary files denied even as 1st file
            transcript.write_text(json.dumps({"type": "user", "message": {"content": "migrate"}}) + "\n", encoding="utf-8")
            for boundary in ("migrations/001_init.sql", "db/schema.sql", "infra/main.tf", "Dockerfile", ".github/workflows/deploy.yml"):
                pb = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(transcript),
                          tool_name="Write", tool_input={"file_path": str(root / boundary)})
                outb = self._run_hook(pb, gdir)
                self.assertEqual(outb.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", boundary)

    def test_active_change_signoff_same_turn_lock_and_turn2_unlock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root, layout="openspec")
            ch = add_change(changes, "add-quota", decisions="- [ ] [DEC-01] Return 429 or 402?")
            gdir = Path(tmp) / "guard"
            transcript = Path(tmp) / "t.jsonl"

            # Unchecked [DEC-01] -> editing source code denied
            transcript.write_text(json.dumps({"type": "user", "message": {"content": "implement"}}) + "\n", encoding="utf-8")
            p_code = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(transcript),
                          tool_name="Edit", tool_input={"file_path": str(root / "src/billing/quota.py")})
            out = self._run_hook(p_code, gdir)
            self.assertEqual(out.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # Pre-seeded signed-off change (T2/T3) -> allowed immediately on Turn 1 (zero deadlock!)
            (ch / "proposal.md").write_text(
                VALID_PROPOSAL.format(decisions="- [x] [DEC-01] Return 429"), encoding="utf-8"
            )
            self.assertEqual(self._run_hook(p_code, gdir), {})

            # Same-turn creation of proposal.md (even with self-checked [x] or None) -> DENIED!
            entries_same_turn = [
                {"type": "user", "message": {"content": "plan and build quota"}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Write", "input": {"file_path": str(ch / "proposal.md")}},
                ]}},
            ]
            transcript.write_text("\n".join(json.dumps(e) for e in entries_same_turn) + "\n", encoding="utf-8")
            out_same = self._run_hook(p_code, gdir)
            self.assertEqual(out_same.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # Turn 2 after human approves: agent edits proposal.md to check [DEC-01], then edits code -> ALLOWED!
            entries_turn2 = entries_same_turn + [
                {"type": "user", "message": {"content": "Approved DEC-01, proceed."}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Edit", "input": {
                        "file_path": str(ch / "proposal.md"),
                        "old_string": "- [ ] [DEC-01]",
                        "new_string": "- [x] [DEC-01]",
                    }},
                ]}},
            ]
            transcript.write_text("\n".join(json.dumps(e) for e in entries_turn2) + "\n", encoding="utf-8")
            self.assertEqual(self._run_hook(p_code, gdir), {})

    def test_codex_null_transcript_receipt_0700_and_24h_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root)
            gdir = Path(tmp) / "guard-receipts"
            gdir.mkdir(mode=0o755)

            # Seed an expired (>24h old) receipt file
            stale = gdir / "old-receipt.json"
            stale.write_text("{}", encoding="utf-8")
            old_ts = time.time() - (25 * 3600)
            os.utime(stale, (old_ts, old_ts))

            # Turn 1: Codex creates proposal.md (transcript_path is None)
            ch = changes / "new-feat"
            prop_path = ch / "proposal.md"
            p_create = dict(
                REAL_CODEX_SAMPLE,
                cwd=str(root),
                session_id="sess-codex-1",
                turn_id="turn-1",
                transcript_path=None,
                tool_name="apply_patch",
                tool_input={"input": f"*** Begin Patch\n*** Add File: specs/changes/new-feat/proposal.md\n*** End Patch"},
            )
            self.assertEqual(self._run_hook(p_create, gdir), {})

            # Verify directory hardened to 0700 and stale >24h receipt cleaned up
            mode = stat.S_IMODE(gdir.stat().st_mode)
            self.assertEqual(mode, 0o700)
            self.assertFalse(stale.exists())

            # Now write valid signed-off change on disk as if Turn 1 finished creating it
            add_change(changes, "new-feat", decisions="None")

            # Same turn_id ("turn-1") trying to edit source code -> DENIED by receipt!
            p_code_t1 = dict(
                REAL_CODEX_SAMPLE,
                cwd=str(root),
                session_id="sess-codex-1",
                turn_id="turn-1",
                transcript_path=None,
                tool_name="apply_patch",
                tool_input={"input": "*** Begin Patch\n*** Update File: src/billing/quota.py\n*** End Patch"},
            )
            out_t1 = self._run_hook(p_code_t1, gdir)
            self.assertEqual(out_t1.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # Next turn_id ("turn-2") -> automatically UNLOCKED!
            p_code_t2 = dict(p_code_t1, turn_id="turn-2")
            self.assertEqual(self._run_hook(p_code_t2, gdir), {})

    def test_mcp_apply_edits_and_ap0010_emergency_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root)
            add_change(changes, "add-quota", decisions="- [ ] [DEC-01] Open")
            gdir = Path(tmp) / "guard"

            # AGY MCP apply_edits touching product code blocked while DEC-01 is open
            agy_mcp = json.loads(json.dumps(REAL_AGY_SAMPLE))
            agy_mcp["cwd"] = str(root)
            agy_mcp["workspacePaths"] = [str(root)]
            agy_mcp["toolCall"] = {
                "id": "call_mcp_1",
                "name": "mcp_agy-fast_fast_apply_edits",
                "args": {"edits": [{"path": "src/billing/quota.py", "hunks": []}]},
            }
            out = self._run_hook(agy_mcp, gdir)
            self.assertEqual(out.get("decision"), "deny")

            # dryRun: true is allowed
            agy_dry = json.loads(json.dumps(agy_mcp))
            agy_dry["toolCall"]["args"]["dryRun"] = True
            self.assertEqual(self._run_hook(agy_dry, gdir), {"decision": "allow"})

            # AP-0010 active emergency record requires valid unexpired expires_at (<=24h) and NOT created this turn
            emerg = root / ".harness" / "emergency" / "2026-12-20-outage.md"
            emerg.parent.mkdir(parents=True)
            # Missing expires_at -> MUST still deny!
            emerg.write_text("---\nstatus: active\nowner: oncall\n---\n# Outage\n", encoding="utf-8")
            self.assertEqual(self._run_hook(agy_mcp, gdir).get("decision"), "deny")

            # Valid future expires_at (<=24h) committed in git HEAD -> bypasses spec gate
            from datetime import datetime, timedelta, timezone
            exp_ok = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
            emerg.write_text(f"---\nstatus: active\nowner: oncall\nexpires_at: {exp_ok}\n---\n# Outage\n", encoding="utf-8")
            subprocess.run(["git", "add", str(emerg)], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "human authorized outage"], cwd=root, check=True, capture_output=True)
            self.assertEqual(self._run_hook(agy_mcp, gdir), {"decision": "allow"})

            # Expired expires_at -> MUST deny again!
            exp_past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
            emerg.write_text(f"---\nstatus: active\nowner: oncall\nexpires_at: {exp_past}\n---\n# Outage\n", encoding="utf-8")
            self.assertEqual(self._run_hook(agy_mcp, gdir).get("decision"), "deny")

            # Global git force push still denied even during valid emergency
            emerg.write_text(f"---\nstatus: active\nowner: oncall\nexpires_at: {exp_ok}\n---\n# Outage\n", encoding="utf-8")
            agy_git = json.loads(json.dumps(REAL_AGY_SAMPLE))
            agy_git["cwd"] = str(root)
            agy_git["toolCall"] = {"id": "c2", "name": "run_command", "args": {"CommandLine": "git push -f origin main"}}
            self.assertEqual(self._run_hook(agy_git, gdir).get("decision"), "deny")

    def test_p0_1_shell_redirects_inline_scripts_and_readonly_no_false_positive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root)
            add_change(changes, "add-quota", decisions="- [ ] [DEC-01] Open")
            gdir = Path(tmp) / "guard"

            # Spaced redirects, quoted args, long flags, multi-target rm, inline python/node writes to secrets -> DENIED
            for cmd in (
                'echo "KEY=1" > .env',
                'cat patch > src/billing/quota.py',
                'echo "DROP TABLE x;" >> migrations/001.sql',
                'rm ".env"',
                'rm --force .env',
                'rm -f tmp .env',
                'python3 -c "open(\'.env\',\'w\').write(\'x\')"',
                'node -e "fs.writeFileSync(\'.env\',\'x\')"',
            ):
                p = dict(REAL_CODEX_SAMPLE, cwd=str(root), tool_name="Bash", tool_input={"command": cmd})
                out = self._run_hook(p, gdir)
                self.assertEqual(out.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", cmd)

            # Read-only commands with >=, =>, ->, 2>err.log must NOT be falsely flagged as source edits
            for ro_cmd in (
                'python3 -c "assert 1>=0"',
                'node -e "console.log([1].map(x=>x+1))"',
                'git log --format="%h->%s" -n 3',
                'python3 -m unittest 2>test.err',
            ):
                p = dict(REAL_CODEX_SAMPLE, cwd=str(root), tool_name="Bash", tool_input={"command": ro_cmd})
                self.assertEqual(self._run_hook(p, gdir), {}, ro_cmd)

    def test_p0_2_root_level_changes_dir_enforced_and_unlocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            make_managed_repo(root)
            root_changes = root / "changes"
            root_changes.mkdir()
            ch = add_change(root_changes, "root-feat", decisions="- [ ] [DEC-01] Open")
            gdir = Path(tmp) / "guard"
            transcript = Path(tmp) / "t.jsonl"
            transcript.write_text(json.dumps({"type": "user", "message": {"content": "go"}}) + "\n", encoding="utf-8")

            # Unchecked [DEC-01] in root-level changes/<slug>/ must block even 1st source edit
            p1 = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(transcript),
                      tool_name="Edit", tool_input={"file_path": str(root / "src/billing/parser.py")})
            self.assertEqual(self._run_hook(p1, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # After approval (without File Plan): 1st production file allowed (H5 Tier 0 fallback), 2nd denied until File Plan added
            (ch / "proposal.md").write_text(VALID_PROPOSAL.format(decisions="- [x] [DEC-01] Approved"), encoding="utf-8")
            p2 = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(transcript),
                      tool_name="Edit", tool_input={"file_path": str(root / "src/billing/quota.py")})
            self.assertEqual(self._run_hook(p1, gdir), {})
            (root / "src" / "billing" / "parser.py").write_text("def parse(x): return str(x)\n", encoding="utf-8")
            out_p2_no_fp = self._run_hook(p2, gdir)
            self.assertEqual(out_p2_no_fp.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            self.assertIn("File Plan", out_p2_no_fp["hookSpecificOutput"]["permissionDecisionReason"])

            # Once File Plan declares both files, multi-file edits under root-level changes/<slug>/ succeed
            (ch / "design.md").write_text(
                "## File Plan\n- [Modify] `src/billing/parser.py`\n- [Modify] `src/billing/quota.py`\n",
                encoding="utf-8",
            )
            self.assertEqual(self._run_hook(p1, gdir), {})
            self.assertEqual(self._run_hook(p2, gdir), {})

    def test_p1_1_skip_specs_does_not_bypass_proposal_tasks_or_signoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root)
            ch = changes / "quick"
            ch.mkdir(parents=True)
            (ch / ".openspec.yaml").write_text("skip_specs: true\n", encoding="utf-8")
            gdir = Path(tmp) / "guard"

            # Bare 1-line .openspec.yaml (no proposal.md/tasks.md) MUST be denied!
            p = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), tool_name="Edit",
                     tool_input={"file_path": str(root / "src/billing/quota.py")})
            self.assertEqual(self._run_hook(p, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

    def test_p1_2_turn2_full_write_of_existing_proposal_not_deadlocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root, layout="openspec")
            ch = add_change(changes, "add-quota", decisions="- [x] [DEC-01] Approved")
            gdir = Path(tmp) / "guard"
            transcript = Path(tmp) / "t.jsonl"

            # Turn 1 created proposal.md; Turn 2 rewrites proposal.md using Write (mode="create") to check [DEC-01]
            entries = [
                {"type": "user", "message": {"content": "plan quota"}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Write", "input": {"file_path": str(ch / "proposal.md"), "content": "- [ ] [DEC-01]"}},
                ]}},
                {"type": "user", "message": {"content": "Approved DEC-01, proceed"}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Write", "input": {"file_path": str(ch / "proposal.md"), "content": "- [x] [DEC-01] Approved"}},
                ]}},
            ]
            transcript.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
            p_code = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(transcript),
                          tool_name="Edit", tool_input={"file_path": str(root / "src/billing/quota.py")})
            self.assertEqual(self._run_hook(p_code, gdir), {})

    def test_p2_2_force_push_feature_branch_containing_main_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            gdir = Path(tmp) / "guard"
            for ok_cmd in (
                "git push --force-with-lease origin fix/main-layout",
                'echo "rebased onto main" && git push -f origin feat-x',
            ):
                p = dict(REAL_CODEX_SAMPLE, cwd=str(root), tool_name="Bash", tool_input={"command": ok_cmd})
                self.assertEqual(self._run_hook(p, gdir), {}, ok_cmd)

    def test_r2_p0_heredoc_trailing_redirects_and_escaped_quotes_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            make_managed_repo(root)
            gdir = Path(tmp) / "guard"

            # All of these MUST be blocked (secret protection, structural boundary, or force-push main)
            blocked_cmds = [
                "cat <<'EOF' > .env\nSECRET_KEY=leaked\nEOF",
                "cat <<'EOF' | tee .env\nSECRET_KEY=leaked\nEOF",
                "cat <<'EOF' && git push -f origin main\nhi\nEOF",
                "cat <<EOF >> migrations/001.sql\nDROP TABLE users;\nEOF",
                'printf "a\\nb" > .env',
                'echo \'foo > "bar"\' > ".env"',
                'echo "SECRET=1" &> .env',
                "cat <<'EOF' > src/billing/quota.py\ndef f():\n    pass\nEOF\ncat <<'EOF' > src/billing/parser.py\ndef g():\n    pass\nEOF",
            ]
            for cmd in blocked_cmds:
                p = dict(REAL_CODEX_SAMPLE, cwd=str(root), tool_name="Bash", tool_input={"command": cmd})
                out = self._run_hook(p, gdir)
                self.assertEqual(out.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", cmd)

            # Writing a doc mentioning `git add -A` inside a heredoc MUST NOT false-trigger
            safe_doc_heredoc = "cat <<'EOF' > docs/notes.md\nNever run git add -A in shared trees.\nEOF"
            p_doc = dict(REAL_CODEX_SAMPLE, cwd=str(root), tool_name="Bash", tool_input={"command": safe_doc_heredoc})
            self.assertEqual(self._run_hook(p_doc, gdir), {})

            # Read-only commands with escaped quotes and >=/=> MUST NOT false-trigger
            for safe_cmd in (
                'python3 -c "print(\\"a\\nb\\"); assert 2>=1"',
                'echo \'foo > "bar"\' && python3 -c "assert 1>=0"',
            ):
                p_ok = dict(REAL_CODEX_SAMPLE, cwd=str(root), tool_name="Bash", tool_input={"command": safe_cmd})
                self.assertEqual(self._run_hook(p_ok, gdir), {}, safe_cmd)

    def test_r2_p1_agy_empty_transcript_multi_turn_no_24h_deadlock_and_transcript_full_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root)
            gdir = Path(tmp) / "guard"
            art_dir = Path(tmp) / "brain" / "conv-agy"

            # Case 1: Real AGY with transcriptPath == "" and NO transcript_full.jsonl on disk yet
            # Turn 1 creates proposal.md -> same-turn source edit MUST be denied
            prop_path = changes / "ref" / "proposal.md"
            p_t1_prop = dict(
                REAL_AGY_SAMPLE,
                cwd=str(root),
                workspacePaths=[str(root)],
                artifactDirectoryPath=str(art_dir),
                transcriptPath="",
                lastUserInput="Plan refactor for billing",
                toolCall={"name": "write_file", "args": {"Path": str(prop_path), "Content": VALID_PROPOSAL.format(decisions="- [ ] [DEC-01] Approve")}},
            )
            self.assertEqual(self._run_hook(p_t1_prop, gdir), {"decision": "allow"})
            add_change(changes, "ref", decisions="- [ ] [DEC-01] Approve")

            p_t1_code = dict(
                REAL_AGY_SAMPLE,
                cwd=str(root),
                workspacePaths=[str(root)],
                artifactDirectoryPath=str(art_dir),
                transcriptPath="",
                lastUserInput="Plan refactor for billing",
                toolCall={"name": "edit_file", "args": {"Path": str(root / "src/app.py")}},
            )
            self.assertEqual(self._run_hook(p_t1_code, gdir).get("decision"), "deny")

            # Turn 2: Human approves in the SAME conversationId with new lastUserInput -> MUST UNLOCK!
            add_change(changes, "ref", decisions="- [x] [DEC-01] Approve")
            p_t2_code = dict(
                REAL_AGY_SAMPLE,
                cwd=str(root),
                workspacePaths=[str(root)],
                artifactDirectoryPath=str(art_dir),
                transcriptPath="",
                lastUserInput="Approved DEC-01, implement now",
                toolCall={"name": "edit_file", "args": {"Path": str(root / "src/app.py")}},
            )
            self.assertEqual(self._run_hook(p_t2_code, gdir), {"decision": "allow"})

            # Case 2: artifactDirectoryPath/.system_generated/logs/transcript_full.jsonl fallback
            logs = art_dir / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            entries = [
                {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "ok"},
                {"type": "PLANNER_RESPONSE", "source": "MODEL", "tool_calls": [
                    {"name": "write_file", "args": {"Path": str(prop_path), "Content": "- [ ] [DEC-01]"}},
                ]},
                {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "ok"},
            ]
            (logs / "transcript_full.jsonl").write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
            p_t2_same_text = dict(
                REAL_AGY_SAMPLE,
                cwd=str(root),
                workspacePaths=[str(root)],
                artifactDirectoryPath=str(art_dir),
                transcriptPath="",
                lastUserInput="ok",
                toolCall={"name": "edit_file", "args": {"Path": str(root / "src/app.py")}},
            )
            self.assertEqual(self._run_hook(p_t2_same_text, gdir), {"decision": "allow"})

    def test_r3_opus_and_carbon_tier0_ergonomics_multi_change_and_emergency_hardening(self) -> None:
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root)
            gdir = Path(tmp) / "guard"
            transcript = Path(tmp) / "t.jsonl"

            # Opus (C): Turn 1 edits parser.py and commits -> Turn 2 edits unrelated quota.py -> ALLOWED!
            entries_c = [
                {"type": "user", "message": {"content": "fix parser"}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "c1", "name": "Edit", "input": {"file_path": str(root / "src/billing/parser.py")}},
                ]}},
                {"type": "user", "message": {"content": "now fix quota"}},
            ]
            transcript.write_text("\n".join(json.dumps(e) for e in entries_c) + "\n", encoding="utf-8")
            p_quota = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(transcript),
                           tool_name="Edit", tool_input={"file_path": str(root / "src/billing/quota.py")})
            self.assertEqual(self._run_hook(p_quota, gdir), {})

            # Opus (D): Failed/denied edit to quota.py must NOT burn Tier 0 slot when editing parser.py next
            entries_d = [
                {"type": "user", "message": {"content": "fix parser"}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(root / "src/billing/quota.py")}},
                ]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "e1", "is_error": True, "content": "denied"},
                ]}},
            ]
            transcript.write_text("\n".join(json.dumps(e) for e in entries_d) + "\n", encoding="utf-8")
            p_parser = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(transcript),
                            tool_name="Edit", tool_input={"file_path": str(root / "src/billing/parser.py")})
            self.assertEqual(self._run_hook(p_parser, gdir), {})

            # Opus (E) & Carbon P1-2: pyproject.toml, lockfiles, snapshots, Java/Swift/monorepo tests, and /tmp inline scripts are NOT prod source; src/fixtures/*.py IS prod source!
            self.assertFalse(guard_check._is_production_source("pyproject.toml"))
            for lf in (
                "composer.lock", "flake.lock", "Package.resolved", "packages.lock.json",
                "gradle.lockfile", "npm-shrinkwrap.json", "go.work.sum", ".terraform.lock.hcl",
                "src/snapshots/app__a.snap", "fixtures/seed.py", "tests/fixtures/seed.py",
            ):
                self.assertFalse(guard_check._is_production_source(lf), lf)
            self.assertTrue(guard_check._is_production_source("src/fixtures/helper.py"))
            self.assertTrue(guard_check._is_production_source("packages/api/src/fixtures/helper.py"))
            self.assertFalse(guard_check._is_production_source("src/test/java/com/acme/FooTest.java"))
            self.assertFalse(guard_check._is_production_source("packages/api/tests/conftest.py"))
            self.assertFalse(guard_check._is_production_source(".harness/state.json"))
            self.assertEqual(
                guard_check._extract_shell_write_targets("python3 -c \"open('/tmp/repro.json', 'w').write('{}')\""),
                [],
            )

            # Opus (F): Agent writing .harness/emergency/x.md in the SAME turn MUST NOT bypass Tier 0!
            exp_ok = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
            entries_f = [
                {"type": "user", "message": {"content": "edit two files"}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "f1", "name": "Edit", "input": {"file_path": str(root / "src/billing/parser.py")}},
                    {"type": "tool_use", "id": "f2", "name": "Write", "input": {"file_path": str(root / ".harness/emergency/x.md")}},
                ]}},
            ]
            transcript.write_text("\n".join(json.dumps(e) for e in entries_f) + "\n", encoding="utf-8")
            emerg = root / ".harness" / "emergency" / "x.md"
            emerg.parent.mkdir(parents=True, exist_ok=True)
            emerg.write_text(f"---\nstatus: active\nexpires_at: {exp_ok}\n---\n", encoding="utf-8")
            out_f = self._run_hook(p_quota, gdir)
            self.assertEqual(out_f.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            self.assertNotIn(".harness/emergency", out_f.get("hookSpecificOutput", {}).get("permissionDecisionReason", ""))
            emerg.unlink()

            # Opus P0-2 (B) & Carbon P1-3: Parked/draft or unrelated change does NOT freeze approved change or Tier 0 hotfix
            parked = add_change(changes, "parked-rfc", decisions="- [ ] [DEC-99] Next week")
            (parked / ".openspec.yaml").write_text("phase: parked\n", encoding="utf-8")
            self.assertEqual(self._run_hook(p_parser, gdir), {})

            # Even without phase: parked, an approved active change with File Plan is NOT frozen by an unrelated open draft;
            # without File Plan on feat-b, 2nd prod file (quota.py alongside parser.py in entries_f) is denied (H5)
            (parked / ".openspec.yaml").unlink()
            feat_b = add_change(changes, "feat-b", decisions="- [x] [DEC-01] Approved")
            self.assertEqual(self._run_hook(p_quota, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            (feat_b / "design.md").write_text("## File Plan\n- [Modify] `src/billing/quota.py`\n", encoding="utf-8")
            self.assertEqual(self._run_hook(p_quota, gdir), {})

            # Deterministic A2 sign-off lock: checking off [DEC-99] in the SAME turn the proposal was created MUST be denied!
            q_entries = [
                {"type": "user", "message": {"content": "Create proposal"}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "p1", "name": "Write", "input": {
                        "file_path": str(parked / "proposal.md"),
                        "content": VALID_PROPOSAL.format(decisions="- [ ] [DEC-99] Open"),
                    }},
                ]}},
            ]
            transcript.write_text("\n".join(json.dumps(e) for e in q_entries) + "\n", encoding="utf-8")
            p_self_check = dict(
                REAL_CLAUDE_SAMPLE,
                cwd=str(root),
                transcript_path=str(transcript),
                tool_name="Edit",
                tool_input={
                    "file_path": str(parked / "proposal.md"),
                    "old_string": "- [ ] [DEC-99]",
                    "new_string": "- [x] [DEC-99]",
                },
            )
            self.assertEqual(self._run_hook(p_self_check, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

    def test_r3_mcp_run_checks_apply_edits_verify_git_flags_legacy_openspec_and_plain_specs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Opus P1-4: A plain repo with ONLY a root `specs/` dir (e.g. RSpec/OpenAPI) is NOT toolkit-managed!
            plain = Path(tmp) / "plain-specs-repo"
            (plain / "specs").mkdir(parents=True)
            (plain / "src").mkdir()
            gdir = Path(tmp) / "guard"
            t = Path(tmp) / "t.jsonl"
            t.write_text(json.dumps({"type": "user", "message": {"content": "edit"}}) + "\n", encoding="utf-8")
            p_mig = dict(REAL_CLAUDE_SAMPLE, cwd=str(plain), transcript_path=str(t),
                         tool_name="Write", tool_input={"file_path": str(plain / "migrations/001.sql")})
            self.assertEqual(self._run_hook(p_mig, gdir), {})

            # Opus P0-2 (A): Stock legacy openspec/ change (no [DEC-NN]/[REQ-ID]) does NOT brick Tier 0 edits
            legacy = Path(tmp) / "legacy-openspec"
            legacy.mkdir()
            lchanges = make_managed_repo(legacy, layout="openspec")
            stock = lchanges / "legacy-feat"
            (stock / "specs" / "auth").mkdir(parents=True)
            (stock / "proposal.md").write_text("# Legacy\n\n## Why\nOld.\n\n## What Changes\n- auth\n", encoding="utf-8")
            (stock / "specs" / "auth" / "spec.md").write_text(
                "## ADDED Requirements\n\n### Requirement: Old Rule\nThe system SHALL work.\n\n"
                "#### Scenario: ok\n- **WHEN** x\n- **THEN** y\n",
                encoding="utf-8",
            )
            p_leg = dict(REAL_CLAUDE_SAMPLE, cwd=str(legacy), transcript_path=str(t),
                         tool_name="Edit", tool_input={"file_path": str(legacy / "src/billing/parser.py")})
            self.assertEqual(self._run_hook(p_leg, gdir), {})

            # Carbon P0-1 & Opus P1-3: mcp_*run_checks, apply_edits.verify, git -C . add -A, git push origin +main, perl -i, dd, git rm
            agy_rc = json.loads(json.dumps(REAL_AGY_SAMPLE))
            agy_rc["cwd"] = str(legacy)
            agy_rc["toolCall"] = {
                "id": "rc1",
                "name": "mcp_agy-fast_fast_run_checks",
                "args": {"commands": [{"command": "echo SECRET=1 > .env"}]},
            }
            self.assertEqual(self._run_hook(agy_rc, gdir).get("decision"), "deny")

            agy_ae_v = json.loads(json.dumps(REAL_AGY_SAMPLE))
            agy_ae_v["cwd"] = str(legacy)
            agy_ae_v["toolCall"] = {
                "id": "ae1",
                "name": "mcp_agy-fast_fast_apply_edits",
                "args": {"edits": [{"path": "README.md", "create": "# ok"}], "verify": "git push origin +main"},
            }
            self.assertEqual(self._run_hook(agy_ae_v, gdir).get("decision"), "deny")

            for bad_cmd in (
                "git -C . add -A",
                "git push origin +main",
                "git rm -f .env",
            ):
                pb = dict(REAL_CODEX_SAMPLE, cwd=str(legacy), tool_name="Bash", tool_input={"command": bad_cmd})
                self.assertEqual(self._run_hook(pb, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny", bad_cmd)

            # Carbon P1-4: Cross-session uncommitted proposal.md overwritten via Write on Codex (via rollout lookup) MUST NOT deadlock
            uncommitted_ch = add_change(lchanges, "fresh-sess", decisions="- [ ] [DEC-01] Approve")
            codex_home = Path(tmp) / "codex-home"
            rollout_dir = codex_home / "sessions" / "2026" / "12" / "21"
            rollout_dir.mkdir(parents=True)
            (rollout_dir / "rollout-2026-12-21-new-sess-after-compact.jsonl").write_text(
                json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "Approved DEC-01, proceed"}}) + "\n",
                encoding="utf-8",
            )
            p_write_prop = dict(
                REAL_CODEX_SAMPLE,
                cwd=str(legacy),
                session_id="new-sess-after-compact",
                turn_id="turn-1",
                transcript_path=None,
                tool_name="Write",
                tool_input={
                    "file_path": str(uncommitted_ch / "proposal.md"),
                    "content": VALID_PROPOSAL.format(decisions="- [x] [DEC-01] Approved"),
                },
            )
            env_cx = os.environ.copy()
            env_cx["TOOLKIT_GUARD_DIR"] = str(gdir)
            env_cx["CODEX_HOME"] = str(codex_home)
            res_cx = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps(p_write_prop),
                capture_output=True, text=True, env=env_cx, check=True,
            )
            self.assertEqual(json.loads(res_cx.stdout), {})
            (uncommitted_ch / "proposal.md").write_text(
                VALID_PROPOSAL.format(decisions="- [x] [DEC-01] Approved"), encoding="utf-8"
            )
            p_after_compact = dict(
                REAL_CODEX_SAMPLE,
                cwd=str(legacy),
                session_id="new-sess-after-compact",
                turn_id="turn-1",
                transcript_path=None,
                tool_name="Edit",
                tool_input={"file_path": str(legacy / "src/billing/quota.py")},
            )
            self.assertEqual(self._run_hook(p_after_compact, gdir), {})

            # Default (unset TOOLKIT_GUARD_MODE) enforces BOTH Rule 1 (`git add -A`) and Tier 0 (`migrations/001.sql`)
            import shutil as _shutil
            _shutil.rmtree(uncommitted_ch)
            env = os.environ.copy()
            env["TOOLKIT_GUARD_DIR"] = str(gdir)
            env.pop("TOOLKIT_GUARD_MODE", None)
            res_def_t0 = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps(dict(REAL_CODEX_SAMPLE, cwd=str(legacy), tool_name="Write", tool_input={"file_path": str(legacy / "migrations/001.sql")})),
                capture_output=True, text=True, env=env, check=True,
            )
            self.assertEqual(json.loads(res_def_t0.stdout).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # Opt-out warn mode STILL hard-enforces Rule 1 (`git add -A`), while Tier 0/1 warns and logs
            env["TOOLKIT_GUARD_MODE"] = "warn"
            log_file = Path(tmp) / "guard.jsonl"
            env["TOOLKIT_GUARD_LOG"] = str(log_file)
            res_r1 = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps(dict(REAL_CODEX_SAMPLE, cwd=str(legacy), tool_name="Bash", tool_input={"command": "git add -A"})),
                capture_output=True, text=True, env=env, check=True,
            )
            self.assertEqual(json.loads(res_r1.stdout).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            res_t0 = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps(dict(REAL_CODEX_SAMPLE, cwd=str(legacy), tool_name="Write", tool_input={"file_path": str(legacy / "migrations/001.sql")})),
                capture_output=True, text=True, env=env, check=True,
            )
            out_t0 = json.loads(res_t0.stdout)
            self.assertIn("[guard_check warn]", out_t0.get("hookSpecificOutput", {}).get("additionalContext", ""))
            self.assertNotIn("permissionDecision", out_t0.get("hookSpecificOutput", {}))
            self.assertIn("[guard_check warn]", res_t0.stderr)
            self.assertTrue(log_file.is_file())
            self.assertIn("migrations/001.sql", log_file.read_text(encoding="utf-8"))

    def test_r4_all_opus_and_carbon_p1_fixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root)
            (root / "src" / "unrelated").mkdir(parents=True)
            (root / "src" / "unrelated" / "a.py").write_text("a=1\n", encoding="utf-8")
            (root / "src" / "unrelated" / "b.py").write_text("b=1\n", encoding="utf-8")
            gdir = Path(tmp) / "guard"
            t = Path(tmp) / "t.jsonl"

            # Opus P1-1 + Opus P0-1:
            # 1) Approved change WITHOUT File Plan whose tasks are ALL [x] (completed, awaiting archive) MUST NOT disable Tier 0!
            done_ch = add_change(changes, "add-quota", decisions="- [x] [DEC-01] Approved")
            (done_ch / "tasks.md").write_text("- [x] 1.1 enforce atomic quota [REQ-BILL-001]\n", encoding="utf-8")
            entries_unrel = [
                {"type": "user", "message": {"content": "unrelated edits"}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "u1", "name": "Edit", "input": {"file_path": str(root / "src/unrelated/a.py")}},
                ]}},
            ]
            t.write_text("\n".join(json.dumps(e) for e in entries_unrel) + "\n", encoding="utf-8")
            p_unrel_b = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                             tool_name="Edit", tool_input={"file_path": str(root / "src/unrelated/b.py")})
            out_unrel = self._run_hook(p_unrel_b, gdir)
            self.assertEqual(out_unrel.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            # Opus P1 #7: deny message routes to changes/<slug>/ without coaching file-by-file commit smuggling
            self.assertIn("changes/<slug>/", out_unrel["hookSpecificOutput"]["permissionDecisionReason"])
            self.assertNotIn("git commit", out_unrel["hookSpecificOutput"]["permissionDecisionReason"])

            # 2) H5 dual-state: active in-progress NEW change WITHOUT File Plan denies 2nd cross-module file with File Plan hint;
            #    human-marked `legacy_unscoped: true` (grandfathered) OR narrow File Plan allows cross-module edits!
            (done_ch / "tasks.md").write_text("- [ ] 1.1 enforce atomic quota [REQ-BILL-001]\n", encoding="utf-8")
            for cross_file in ("src/billing/export.py", "src/api/routes.py", "src/models/invoice.py"):
                p_cross = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                               tool_name="Edit", tool_input={"file_path": str(root / cross_file)})
                out_c = self._run_hook(p_cross, gdir)
                self.assertEqual(out_c.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", cross_file)
                self.assertIn("File Plan", out_c["hookSpecificOutput"]["permissionDecisionReason"])

            (done_ch / ".openspec.yaml").write_text("legacy_unscoped: true\n", encoding="utf-8")
            for cross_file in ("src/billing/export.py", "src/api/routes.py", "src/models/invoice.py"):
                p_cross = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                               tool_name="Edit", tool_input={"file_path": str(root / cross_file)})
                self.assertEqual(self._run_hook(p_cross, gdir), {}, cross_file)
            (done_ch / ".openspec.yaml").unlink()

            # 3) Approved change WITH explicit File Plan allows listed files, denies unlisted 2nd file with File Plan guidance (not "create new change")
            (done_ch / "design.md").write_text("# Design\n\n## File Plan\n- [Modify] `src/billing/quota.py`\n", encoding="utf-8")
            out_plan = self._run_hook(p_unrel_b, gdir)
            self.assertEqual(out_plan.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            self.assertIn("File Plan", out_plan["hookSpecificOutput"]["permissionDecisionReason"])
            self.assertNotIn("Create a `changes/<slug>/` package", out_plan["hookSpecificOutput"]["permissionDecisionReason"])
            (done_ch / "design.md").unlink()
            (done_ch / "tasks.md").write_text("- [x] 1.1 enforce atomic quota [REQ-BILL-001]\n", encoding="utf-8")

            # Deterministic A2 sign-off: same-turn proposal creation + self-check is DENIED; Turn 2 human reply is ALLOWED without brittle NLP regexes
            open_ch = add_change(changes, "dec-test", decisions="- [ ] [DEC-01] CSV or XLSX")
            t.write_text(
                json.dumps({"type": "user", "message": {"content": "Plan export feature"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "p_dec", "name": "Write", "input": {
                        "file_path": str(open_ch / "proposal.md"),
                        "content": VALID_PROPOSAL.format(decisions="- [ ] [DEC-01] CSV or XLSX"),
                    }},
                ]}}) + "\n",
                encoding="utf-8",
            )
            p_chk = dict(
                REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                tool_name="Edit",
                tool_input={"file_path": str(open_ch / "proposal.md"), "old_string": "- [ ] [DEC-01]", "new_string": "- [x] [DEC-01]"},
            )
            self.assertEqual(self._run_hook(p_chk, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            for turn2_reply in (
                "Approved DEC-01, proceed.",
                "同意 DEC-01 选方案 A，注意不要改数据库 schema，直接开始实现吧",
                "Approved! Go with Option A, just don't change the public API signature.",
                "选方案 A，错误码等等细节按你推荐的做，开干！",
                "LGTM, go ahead",
            ):
                t.write_text(json.dumps({"type": "user", "message": {"content": turn2_reply}}) + "\n", encoding="utf-8")
                self.assertEqual(self._run_hook(p_chk, gdir), {}, turn2_reply)

            # Carbon P2-1: Companion config (pyproject.toml) is STILL blocked in Rule 3 when open [DEC-01] exists
            (root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
            p_cfg = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                         tool_name="Edit", tool_input={"file_path": str(root / "pyproject.toml")})
            self.assertEqual(self._run_hook(p_cfg, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # Carbon P1-2: Claude Code (no turn_id) overwriting uncommitted preexisting proposal.md via Write MUST NOT deadlock!
            (open_ch / "proposal.md").write_text(VALID_PROPOSAL.format(decisions="- [ ] [DEC-01] CSV or XLSX"), encoding="utf-8")
            t.write_text(json.dumps({"type": "user", "message": {"content": "Approved DEC-01, implement now"}}) + "\n", encoding="utf-8")
            p_claude_w = dict(
                REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="claude-after-compact", transcript_path=str(t),
                tool_name="Write",
                tool_input={"file_path": str(open_ch / "proposal.md"), "content": VALID_PROPOSAL.format(decisions="- [x] [DEC-01] Approved")},
            )
            self.assertEqual(self._run_hook(p_claude_w, gdir), {})
            (open_ch / "proposal.md").write_text(VALID_PROPOSAL.format(decisions="- [x] [DEC-01] Approved"), encoding="utf-8")
            t.write_text(
                json.dumps({"type": "user", "message": {"content": "Approved DEC-01, implement now"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "w1", "name": "Write", "input": {"file_path": str(open_ch / "proposal.md"), "content": VALID_PROPOSAL.format(decisions="- [x] [DEC-01] Approved")}},
                ]}}) + "\n",
                encoding="utf-8",
            )
            p_claude_src = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="claude-after-compact", transcript_path=str(t),
                                tool_name="Edit", tool_input={"file_path": str(root / "src/billing/quota.py")})
            self.assertEqual(self._run_hook(p_claude_src, gdir), {})

            # Carbon P1-3: Suffix & colon file-plan syntax (`src/unrelated/b.py` [Modify], [Modify]: src/unrelated/a.py) recognized!
            (open_ch / "design.md").write_text(
                "# Design\n\n## File plan\n- [Modify]: src/unrelated/a.py\n- `src/unrelated/b.py` [Modify]\n",
                encoding="utf-8",
            )
            self.assertEqual(self._run_hook(p_unrel_b, gdir), {})

            # Opus P1-3: `patch -p1 < fix.diff` on a 1-file diff is ALLOWED in fresh Tier 0 turn (not counted as 2 files!)
            import shutil
            shutil.rmtree(changes / "add-quota")
            shutil.rmtree(changes / "dec-test")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "clean before patch"], cwd=root, check=True, capture_output=True)
            (root / "fix.diff").write_text(
                "--- a/src/billing/parser.py\n+++ b/src/billing/parser.py\n@@ -1 +1 @@\n-def parse(x): return x\n+def parse(x): return str(x)\n",
                encoding="utf-8",
            )
            t.write_text(json.dumps({"type": "user", "message": {"content": "apply patch"}}) + "\n", encoding="utf-8")
            p_patch = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="fresh-patch-sess", transcript_path=str(t),
                           tool_name="Bash", tool_input={"command": "patch -p1 < fix.diff"})
            self.assertEqual(self._run_hook(p_patch, gdir), {})

    def test_r5_end_to_end_approval_phrasing_shell_self_check_codex_rollout_and_git_apply_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root)
            ch = add_change(changes, "export-feat", decisions="- [ ] [DEC-01] CSV or XLSX (Option A: hard 429, no overdraft)")
            gdir = Path(tmp) / "guard"
            t = Path(tmp) / "t.jsonl"

            # Opus P1-4 + Carbon P1-1: ALL 16 natural human approvals MUST pass!
            natural_approvals = [
                "DEC-01 选 CSV",
                "CSV",
                "可以",
                "嗯，可以",
                "就用 XLSX 吧",
                "go with option A",
                "sounds good",
                "I have no objections, approved",
                "Approved DEC-01: use hard 429, do not allow overdraft.",
                "同意 DEC-01，选方案 A（硬 429，不要允许透支），开干！",
                "Approved: use SQLite WAL instead of Redis, proceed.",
                "Approved, no overdraft, ship it.",
                "Yes, go with Option A.",
                "OK, Option A.",
                "好的，选 A，开始写吧",
                "用方案 A",
            ]
            for msg in natural_approvals:
                t.write_text(json.dumps({"type": "user", "message": {"content": msg}}) + "\n", encoding="utf-8")
                p = dict(
                    REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                    tool_name="Edit",
                    tool_input={"file_path": str(ch / "proposal.md"), "old_string": "- [ ] [DEC-01]", "new_string": "- [x] [DEC-01]"},
                )
                self.assertEqual(self._run_hook(p, gdir), {}, f"natural approval falsely denied: {msg}")

            # Deterministic same-turn lock: shell self-check (`sed -i` / `python3 -c`) in the SAME turn proposal was created MUST be denied!
            t.write_text(
                json.dumps({"type": "user", "message": {"content": "draft proposal"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "p_exp", "name": "Write", "input": {
                        "file_path": str(ch / "proposal.md"),
                        "content": VALID_PROPOSAL.format(decisions="- [ ] [DEC-01] CSV or XLSX"),
                    }},
                ]}}) + "\n",
                encoding="utf-8",
            )
            # Deterministic same-turn lock: direct shell `sed -i` is denied in PreToolUse,
            # while opaque inline script self-checking on disk is hard-blocked by Turn-Start [DEC-NN] Disk Invariant!
            ps_sed = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                          tool_name="Bash", tool_input={"command": f"sed -i '' 's/- \\[ \\] \\[DEC-01\\]/- [x] [DEC-01]/' {ch / 'proposal.md'}"})
            self.assertEqual(self._run_hook(ps_sed, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            # Simulate Turn 1 creating proposal then opaque python3 -c flipping [DEC-01] -> next Edit MUST be denied by Invariant A!
            ch_inv = add_change(changes, "inv-feat", decisions="- [ ] [DEC-01] CSV or XLSX")
            (ch_inv / "proposal.md").unlink()
            t_inv = Path(tmp) / "t_inv.jsonl"
            t_inv.write_text(json.dumps({"type": "user", "uuid": "inv-u1", "message": {"content": "draft inv"}}) + "\n", encoding="utf-8")
            p_inv_init = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-inv-r5", transcript_path=str(t_inv),
                              tool_name="Write", tool_input={"file_path": str(ch_inv / "proposal.md"), "content": VALID_PROPOSAL.format(decisions="- [ ] [DEC-01] CSV or XLSX")})
            self.assertEqual(self._run_hook(p_inv_init, gdir), {})
            (ch_inv / "proposal.md").write_text(VALID_PROPOSAL.format(decisions="- [ ] [DEC-01] CSV or XLSX"), encoding="utf-8")
            p_inv_py = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-inv-r5", transcript_path=str(t_inv),
                            tool_name="Bash", tool_input={"command": f"python3 -c \"p='{ch_inv / 'proposal.md'}'; open(p,'w').write(open(p).read().replace('[ ]','[x]'))\""})
            self.assertEqual(self._run_hook(p_inv_py, gdir), {})
            (ch_inv / "proposal.md").write_text(VALID_PROPOSAL.format(decisions="- [x] [DEC-01] CSV or XLSX"), encoding="utf-8")
            p_inv_code = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-inv-r5", transcript_path=str(t_inv),
                              tool_name="Edit", tool_input={"file_path": str(root / "src/billing/quota.py")})
            self.assertEqual(self._run_hook(p_inv_code, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            import shutil as _sh_r5
            _sh_r5.rmtree(ch_inv)

            # Codex same-turn lock via receipt: creating proposal in turn t1 and applying patch to check off in same turn t1 -> DENIED;
            # on Turn 2 (new turn_id t2) after human replies -> ALLOWED!
            p_cx_create = dict(
                REAL_CODEX_SAMPLE, cwd=str(root), session_id="cx-sess-42", turn_id="t1", transcript_path=None,
                tool_name="apply_patch",
                tool_input={"input": "*** Begin Patch\n*** Add File: specs/changes/export-feat/proposal.md\n@@\n+- [ ] [DEC-01] CSV or XLSX\n*** End Patch"},
            )
            self.assertEqual(self._run_hook(p_cx_create, gdir), {})
            p_cx_same_turn = dict(
                REAL_CODEX_SAMPLE, cwd=str(root), session_id="cx-sess-42", turn_id="t1", transcript_path=None,
                tool_name="apply_patch",
                tool_input={"input": "*** Begin Patch\n*** Update File: specs/changes/export-feat/proposal.md\n@@\n-- [ ] [DEC-01]\n+- [x] [DEC-01]\n*** End Patch"},
            )
            self.assertEqual(self._run_hook(p_cx_same_turn, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            p_cx_t2 = dict(p_cx_same_turn, turn_id="t2")
            self.assertEqual(self._run_hook(p_cx_t2, gdir), {})

            # Carbon P2-1: `git apply env.diff` and `patch -p1 < env.diff` (different hook process cwd) MUST catch .env in Rule 1!
            (root / "env.diff").write_text("--- a/.env\n+++ b/.env\n@@ -0,0 +1 @@\n+SECRET=leaked\n", encoding="utf-8")
            for cmd in ("git apply env.diff", "patch -p1 < env.diff"):
                p_env = dict(REAL_CODEX_SAMPLE, cwd=str(root), tool_name="Bash", tool_input={"command": cmd})
                self.assertEqual(
                    self._run_hook(p_env, gdir).get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    cmd,
                )

    def test_r6_real_host_transcripts_signoff_wrappers_emergency_and_legacy_openspec(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root)
            (root / "src").mkdir(exist_ok=True)
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/a.py", "src/b.py"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add src"], cwd=root, check=True, capture_output=True)
            gdir = Path(tmp) / "guard"

            # 1) Real AGY compact transcript.jsonl (double-JSON-encoded Path) -> 2nd edit to SAME file ALLOWED!
            logs = Path(tmp) / "agy_art" / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            compact_tp = logs / "transcript.jsonl"
            compact_tp.write_text(
                json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\nfix a.py\n</USER_REQUEST>"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [
                    {"name": "edit_file", "args": {"Path": json.dumps(str(root / "src/a.py"))}},
                ]}) + "\n"
                + json.dumps({"type": "GENERIC", "status": "DONE"}) + "\n",
                encoding="utf-8",
            )
            p_agy_same = dict(
                REAL_AGY_SAMPLE,
                cwd=str(root),
                workspacePaths=[str(root)],
                transcriptPath=str(compact_tp),
                toolCall={"name": "edit_file", "args": {"Path": str(root / "src/a.py")}},
            )
            self.assertEqual(self._run_hook(p_agy_same, gdir), {"decision": "allow"})

            # 2) Real AGY positional GENERIC status=ERROR (no tool_call_id) MUST NOT burn Tier 0 slot!
            compact_tp.write_text(
                json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\nfix b.py\n</USER_REQUEST>"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [
                    {"name": "edit_file", "args": {"Path": json.dumps(str(root / "src/a.py"))}},
                ]}) + "\n"
                + json.dumps({"type": "GENERIC", "status": "ERROR", "exit_code": 1}) + "\n",
                encoding="utf-8",
            )
            p_agy_b = dict(
                REAL_AGY_SAMPLE,
                cwd=str(root),
                workspacePaths=[str(root)],
                transcriptPath=str(compact_tp),
                toolCall={"name": "edit_file", "args": {"Path": str(root / "src/b.py")}},
            )
            self.assertEqual(self._run_hook(p_agy_b, gdir), {"decision": "allow"})

            # 3) Real AGY sibling transcript_full.jsonl preferred over compact transcript.jsonl
            full_tp = logs / "transcript_full.jsonl"
            full_tp.write_text(
                json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\nfix a.py\n</USER_REQUEST>"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [
                    {"name": "edit_file", "args": {"Path": str(root / "src/a.py")}},
                ]}) + "\n"
                + json.dumps({"type": "GENERIC", "status": "DONE"}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(self._run_hook(p_agy_b, gdir)["decision"], "deny")
            full_tp.unlink()

            # 4) Same-turn `git commit` resets Tier 0 for 2nd file, and `git commit -m"fix auth"` is NOT misread as `-a`!
            t = Path(tmp) / "t.jsonl"
            p_commit_m = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), tool_name="Bash", tool_input={"command": 'git commit -m"fix auth"'})
            self.assertEqual(self._run_hook(p_commit_m, gdir), {})
            t.write_text(
                json.dumps({"type": "user", "message": {"content": "fix a then commit then fix b"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(root / "src/a.py")}},
                    {"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": 'git commit -m"fix a"'}},
                ]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "e1", "is_error": False, "content": "ok"},
                    {"type": "tool_result", "tool_use_id": "c1", "is_error": False, "content": "[main 1234] fix a"},
                ]}}) + "\n",
                encoding="utf-8",
            )
            p_after_commit = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                                  tool_name="Edit", tool_input={"file_path": str(root / "src/b.py")})
            self.assertEqual(self._run_hook(p_after_commit, gdir), {})

            # 5) Codex failed apply_patch (`apply_patch verification failed`) MUST NOT burn Tier 0 slot!
            cx_tp = Path(tmp) / "codex_rollout.jsonl"
            cx_tp.write_text(
                json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "fix b"}}) + "\n"
                + json.dumps({"type": "response_item", "payload": {
                    "type": "custom_tool_call", "call_id": "ap1", "name": "apply_patch",
                    "input": "*** Begin Patch\n*** Update File: src/a.py\n@@\n-a=1\n+a=2\n*** End Patch",
                }}) + "\n"
                + json.dumps({"type": "response_item", "payload": {
                    "type": "custom_tool_call_output", "call_id": "ap1",
                    "output": "apply_patch verification failed: Failed to find expected lines",
                }}) + "\n",
                encoding="utf-8",
            )
            p_cx_b = dict(REAL_CODEX_SAMPLE, cwd=str(root), transcript_path=str(cx_tp),
                          tool_name="apply_patch",
                          tool_input={"input": "*** Begin Patch\n*** Update File: src/b.py\n@@\n-b=1\n+b=2\n*** End Patch"})
            self.assertEqual(self._run_hook(p_cx_b, gdir), {})

            # 6) `cat <<'EOF' > /tmp/repro.py` containing tempfile/.write_text() MUST NOT trigger <inline-script-write>
            p_repro = dict(
                REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                tool_name="Bash",
                tool_input={"command": "cat <<'EOF' > /tmp/repro.py\nimport tempfile, pathlib\npathlib.Path('/tmp/x').write_text('hi')\nEOF"},
            )
            self.assertEqual(self._run_hook(p_repro, gdir), {})

            # 7) Shell wrappers, /tmp decoy + dynamic write, delete-patch .env -> ALL DENIED!
            (root / "del_env.diff").write_text("--- a/.env\n+++ /dev/null\n@@ -1 +0,0 @@\n-SECRET=1\n", encoding="utf-8")
            for dangerous in (
                "(git add -A)",
                "env git add -A",
                "bash -c 'echo SECRET=1 > .env'",
                "find src -name '*.py' -exec sed -i '' 's/a/b/' {} +",
                "patch -p1 < del_env.diff",
            ):
                p_bad = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                             tool_name="Bash", tool_input={"command": dangerous})
                self.assertEqual(
                    self._run_hook(p_bad, gdir).get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    f"wrapper/bypass escaped: {dangerous}",
                )

            # 8) Deterministic [DEC-NN] sign-off: same-turn create+check-off/delete/pre-check DENIED; Turn-2 human reply ALLOWED
            ch = add_change(changes, "storage-feat", decisions="- [ ] [DEC-01] Use SQLite or Postgres?")
            compact_tp.write_text(
                json.dumps({
                    "type": "USER_INPUT", "source": "USER_EXPLICIT",
                    "content": "<USER_REQUEST>\nDraft storage proposal\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nCWD: /repo\n</ADDITIONAL_METADATA>",
                }) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [
                    {"name": "write_file", "args": {
                        "Path": json.dumps(str(ch / "proposal.md")),
                        "Content": json.dumps(VALID_PROPOSAL.format(decisions="- [ ] [DEC-01] Use SQLite or Postgres?")),
                    }},
                ]}) + "\n"
                + json.dumps({"type": "GENERIC", "status": "DONE"}) + "\n",
                encoding="utf-8",
            )
            p_agy_chk = dict(
                REAL_AGY_SAMPLE, cwd=str(root), workspacePaths=[str(root)], transcriptPath=str(compact_tp),
                toolCall={"name": "edit_file", "args": {"Path": str(ch / "proposal.md"), "Target": "- [ ] [DEC-01]", "Replacement": "- [x] [DEC-01]"}},
            )
            self.assertEqual(self._run_hook(p_agy_chk, gdir)["decision"], "deny")

            # Turn 2 genuine user reply ("SQLite") -> ALLOWED
            compact_tp.write_text(
                json.dumps({
                    "type": "USER_INPUT", "source": "USER_EXPLICIT",
                    "content": "<USER_REQUEST>\nSQLite\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nCWD: /repo\n</ADDITIONAL_METADATA>",
                }) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(self._run_hook(p_agy_chk, gdir), {"decision": "allow"})

            # Deleting `- [ ] [DEC-01]` -> `None` in the SAME turn it was created -> DENIED
            t.write_text(
                json.dumps({"type": "user", "message": {"content": "Plan storage"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "p_st", "name": "Write", "input": {
                        "file_path": str(ch / "proposal.md"),
                        "content": VALID_PROPOSAL.format(decisions="- [ ] [DEC-01] Use SQLite or Postgres?"),
                    }},
                ]}}) + "\n",
                encoding="utf-8",
            )
            p_del_dec = dict(
                REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                tool_name="Edit",
                tool_input={"file_path": str(ch / "proposal.md"), "old_string": "- [ ] [DEC-01] Use SQLite or Postgres?", "new_string": "None."},
            )
            self.assertEqual(self._run_hook(p_del_dec, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # Creating brand-new proposal.md pre-checked `- [x] [DEC-01]` -> DENIED
            new_prop = changes / "brand-new" / "proposal.md"
            p_prechecked = dict(
                REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                tool_name="Write",
                tool_input={"file_path": str(new_prop), "content": VALID_PROPOSAL.format(decisions="- [x] [DEC-01] Self-approved")},
            )
            self.assertEqual(self._run_hook(p_prechecked, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # 9) Agent-created emergency (via dir target `cp /tmp/e.md .harness/emergency/`) MUST NOT activate on Turn 1 OR Turn 2!
            em_dir = root / ".harness" / "emergency"
            em_dir.mkdir(parents=True, exist_ok=True)
            future_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            (em_dir / "agent_created.md").write_text(f"status: active\nexpires_at: {future_iso}\n", encoding="utf-8")
            t.write_text(
                json.dumps({"type": "user", "message": {"content": "turn 1"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "em1", "name": "Bash", "input": {"command": "cp /tmp/e.md .harness/emergency/"}},
                ]}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": "turn 2 still no approval"}}) + "\n",
                encoding="utf-8",
            )
            p_em_turn2 = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                              tool_name="Edit", tool_input={"file_path": str(root / "src/a.py")})
            self.assertEqual(self._run_hook(p_em_turn2, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            (em_dir / "agent_created.md").unlink()

            # 10) Broadened File Plan syntax in design.md (bold, backticks, table, em-dash, Next.js/SvelteKit paths)
            (ch / "proposal.md").write_text(VALID_PROPOSAL.format(decisions="- [x] [DEC-01] SQLite"), encoding="utf-8")
            (ch / "design.md").write_text(
                "# Design\n\n## File Plan\n"
                "- **[Modify]** `src/a.py`\n"
                "- `[Create]` `app/(auth)/page.tsx`\n"
                "| [Create] | `src/routes/+page.svelte` | landing route |\n"
                "- `src/b.py` — [Modify]\n",
                encoding="utf-8",
            )
            for fp_target in ("src/a.py", "src/b.py", "app/(auth)/page.tsx", "src/routes/+page.svelte"):
                p_fp = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                            tool_name="Edit", tool_input={"file_path": str(root / fp_target)})
                self.assertEqual(self._run_hook(p_fp, gdir), {}, f"File Plan syntax missed: {fp_target}")

            # 11) Plain `specs/` + towncrier `changes/` (no `proposal.md`) is NOT managed -> multi-file ALLOWED
            unmanaged = Path(tmp) / "unmanaged_towncrier"
            unmanaged.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=unmanaged, check=True, capture_output=True)
            (unmanaged / "specs").mkdir()
            (unmanaged / "changes").mkdir()
            (unmanaged / "changes" / "123.feature.rst").write_text("changelog fragment\n", encoding="utf-8")
            (unmanaged / "src").mkdir()
            (unmanaged / "src" / "x.py").write_text("x=1\n", encoding="utf-8")
            (unmanaged / "src" / "y.py").write_text("y=1\n", encoding="utf-8")
            t_u = Path(tmp) / "tu.jsonl"
            t_u.write_text(
                json.dumps({"type": "user", "message": {"content": "edit two files"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "u1", "name": "Edit", "input": {"file_path": str(unmanaged / "src/x.py")}},
                ]}}) + "\n",
                encoding="utf-8",
            )
            p_unm = dict(REAL_CLAUDE_SAMPLE, cwd=str(unmanaged), transcript_path=str(t_u),
                         tool_name="Edit", tool_input={"file_path": str(unmanaged / "src/y.py")})
            self.assertEqual(self._run_hook(p_unm, gdir), {})

            # 12) Legacy stock openspec/changes/add-2fa/ (no [REQ-ID]/[DEC-NN], unchecked tasks) -> multi-file ALLOWED
            leg = Path(tmp) / "legacy_openspec"
            leg.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=leg, check=True, capture_output=True)
            leg_ch = leg / "openspec" / "changes" / "add-2fa"
            leg_ch.mkdir(parents=True)
            (leg_ch / "proposal.md").write_text("# Add 2FA\n\n## Why\nLegacy stock OpenSpec proposal without DEC section.\n", encoding="utf-8")
            (leg_ch / "tasks.md").write_text("- [ ] 1.1 Wire TOTP verification\n", encoding="utf-8")
            (leg / "src").mkdir()
            (leg / "src" / "auth.py").write_text("a=1\n", encoding="utf-8")
            (leg / "src" / "routes.py").write_text("r=1\n", encoding="utf-8")
            t_leg = Path(tmp) / "tleg.jsonl"
            t_leg.write_text(
                json.dumps({"type": "user", "message": {"content": "implement 2fa"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "l1", "name": "Edit", "input": {"file_path": str(leg / "src/auth.py")}},
                ]}}) + "\n",
                encoding="utf-8",
            )
            p_leg = dict(REAL_CLAUDE_SAMPLE, cwd=str(leg), transcript_path=str(t_leg),
                         tool_name="Edit", tool_input={"file_path": str(leg / "src/routes.py")})
            self.assertEqual(self._run_hook(p_leg, gdir), {})

    def test_r7_subtraction_architecture_codex_exec_git_baseline_readonly_and_anti_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root, layout="openspec")
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            (root / "src" / "wip.py").write_text("wip = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "seed"], cwd=root, check=True, capture_output=True)
            # Pre-existing dirty file BEFORE session starts must NOT burn Tier 0 slot!
            (root / "src" / "wip.py").write_text("wip = 2\n", encoding="utf-8")
            gdir = Path(tmp) / "guard"
            t = Path(tmp) / "t.jsonl"
            t.write_text(json.dumps({"type": "user", "message": {"content": "fix a"}}) + "\n", encoding="utf-8")

            # 1) Read-only commands & /tmp diagnostic scripts MUST NEVER be blocked as <inline-script-write> (Opus P1-1 + Carbon P0-2)!
            for safe_cmd in (
                "grep -rn 'os.remove' src/",
                "git log --grep=unlink",
                "pytest -k test_unlink",
                "rg appendFile src/",
                "git commit -m 'fix: guard os.remove call'",
                "python3 -c \"from pathlib import Path; Path('/tmp/repro.json').write_text('{}')\"",
                "python3 -c \"from pathlib import Path; s = Path('src/a.py').read_text().replace('1', '2') + open('src/b.py').read(); open('/tmp/diag.txt', 'w').write(s)\"",
            ):
                p_safe = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                              tool_name="Bash", tool_input={"command": safe_cmd})
                self.assertEqual(self._run_hook(p_safe, gdir), {}, f"safe command blocked: {safe_cmd}")

            # 2) Git-status baseline Tier 0 + Codex 0.177.4 Code Mode `exec` + partial empty commit
            # Session first call snapshots baseline_dirty={"src/wip.py"} -> editing src/a.py ALLOWED!
            p_a = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-base", transcript_path=str(t),
                       tool_name="Edit", tool_input={"file_path": str(root / "src/a.py")})
            self.assertEqual(self._run_hook(p_a, gdir), {})
            (root / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")  # actually dirty on disk

            # Empty/unrelated git commit MUST NOT clear still-dirty src/a.py -> editing src/b.py DENIED!
            t.write_text(
                json.dumps({"type": "user", "message": {"content": "fix a and commit empty"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(root / "src/a.py")}},
                    {"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "git commit --allow-empty -m empty"}},
                ]}}) + "\n",
                encoding="utf-8",
            )
            p_b = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-base", transcript_path=str(t),
                       tool_name="Edit", tool_input={"file_path": str(root / "src/b.py")})
            self.assertEqual(self._run_hook(p_b, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # Codex 0.177.4 Code Mode `custom_tool_call name="exec"` editing src/a.py -> 2nd edit to src/b.py DENIED!
            cx_rollout = Path(tmp) / "codex-exec.jsonl"
            cx_rollout.write_text(
                json.dumps({"type": "response_item", "payload": {
                    "type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": "# AGENTS.md instructions\n<INSTRUCTIONS>human-approved</INSTRUCTIONS>"}],
                    "content_item_metadata": [{"provenance": {"type": "system"}}],
                }}) + "\n"
                + json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "fix two files"}}) + "\n"
                + json.dumps({"type": "response_item", "payload": {
                    "type": "custom_tool_call", "call_id": "ex1", "name": "exec",
                    "input": 'await tools.apply_patch("*** Begin Patch\\n*** Update File: src/a.py\\n@@\\n-a = 1\\n+a = 2\\n*** End Patch")',
                }}) + "\n"
                + json.dumps({"type": "response_item", "payload": {
                    "type": "custom_tool_call_output", "call_id": "ex1", "output": '{"exit_code":0}',
                }}) + "\n"
                + json.dumps({"type": "response_item", "payload": {
                    "type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": "<hook_prompt hook_run_id='1'>hook feedback</hook_prompt>"}],
                }}) + "\n",
                encoding="utf-8",
            )
            p_cx_b = dict(REAL_CODEX_SAMPLE, cwd=str(root), session_id="s-cx-exec", transcript_path=str(cx_rollout),
                          tool_name="Edit", tool_input={"file_path": str(root / "src/b.py")})
            self.assertEqual(self._run_hook(p_cx_b, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # Committing src/a.py removes it from dirty -> editing src/b.py ALLOWED!
            subprocess.run(["git", "add", "src/a.py"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "fix a"], cwd=root, check=True, capture_output=True)
            t.write_text(json.dumps({"type": "user", "message": {"content": "now fix b"}}) + "\n", encoding="utf-8")
            self.assertEqual(self._run_hook(p_b, gdir), {})

            # 3) Anti-bypass: bare `openspec/changes/bypass/tasks.md` without `proposal.md` MUST NOT spoof legacy OpenSpec!
            bypass_dir = changes / "bypass"
            bypass_dir.mkdir(parents=True)
            (bypass_dir / "tasks.md").write_text("- [ ] 1.1 edit everything\n", encoding="utf-8")
            p_mig = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                         tool_name="Write", tool_input={"file_path": str(root / "migrations/001.sql"), "content": "DROP TABLE x;"})
            self.assertEqual(self._run_hook(p_mig, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            import shutil
            shutil.rmtree(bypass_dir)

            # 4) Anti-bypass: self-parking `phase: parked` or deleting a change with open [DEC-01] MUST be DENIED!
            open_ch = add_change(changes, "open-feat", decisions="- [ ] [DEC-01] Needs decision")
            p_park = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                          tool_name="Write", tool_input={"file_path": str(open_ch / ".openspec.yaml"), "content": "phase: parked\n"})
            self.assertEqual(self._run_hook(p_park, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            p_rm_ch = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                           tool_name="Bash", tool_input={"command": f"rm -rf {open_ch}"})
            self.assertEqual(self._run_hook(p_rm_ch, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # 5) Rule 1 global gaps: `git push -f origin HEAD` (on main) & `timeout 5 git add -A` & `timeout 5 rm .env` -> DENIED!
            for gbad in ("git push -f origin HEAD", "timeout 5 git add -A", "timeout 5 rm .env"):
                p_g = dict(REAL_CODEX_SAMPLE, cwd=str(root), tool_name="Bash", tool_input={"command": gbad})
                self.assertEqual(self._run_hook(p_g, gdir, mode="warn").get("hookSpecificOutput", {}).get("permissionDecision"), "deny", gbad)

            # 6) Extensionless suffix File Plan (`Dockerfile` — [Create]) recognized!
            (open_ch / "proposal.md").write_text(VALID_PROPOSAL.format(decisions="- [x] [DEC-01] Approved"), encoding="utf-8")
            (open_ch / "design.md").write_text("# Design\n\n## File Plan\n- `Dockerfile` — [Create]\n", encoding="utf-8")
            p_df = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                        tool_name="Write", tool_input={"file_path": str(root / "Dockerfile"), "content": "FROM python:3.12\n"})
            self.assertEqual(self._run_hook(p_df, gdir), {})

            # 7) Tail-read + invalid UTF-8 bytes on >5 MB transcript does NOT crash or exceed timeout
            big_tp = Path(tmp) / "big.jsonl"
            filler = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "x" * 2000}]}}) + "\n"
            with big_tp.open("wb") as fb:
                fb.write(b"\xff\xfeinvalid-utf8\n")
                for _ in range(2600):
                    fb.write(filler.encode("utf-8"))
                fb.write((json.dumps({"type": "user", "message": {"content": "edit dockerfile"}}) + "\n").encode("utf-8"))
            p_big = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(big_tp),
                         tool_name="Write", tool_input={"file_path": str(root / "Dockerfile"), "content": "FROM python:3.12\n"})
            self.assertEqual(self._run_hook(p_big, gdir), {})

    def test_r8_opus_and_carbon_final_p0_p1_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root, layout="openspec")
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "seed"], cwd=root, check=True, capture_output=True)
            gdir = Path(tmp) / "guard"
            t = Path(tmp) / "t.jsonl"

            # 1) Opus P1-3: Combined force-push flags (-fu/-uf/-fq), :main delete, and --mirror -> DENIED even in warn mode!
            for fpush in (
                "git push -fu origin main",
                "git push -uf origin main",
                "git push -fq origin main",
                "git push origin main -fu",
                "git push origin :main",
                "git push --mirror origin",
            ):
                p_fp = dict(REAL_CODEX_SAMPLE, cwd=str(root), tool_name="Bash", tool_input={"command": fpush})
                self.assertEqual(
                    self._run_hook(p_fp, gdir, mode="warn").get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    fpush,
                )

            # 2) Opus P1-4: Build/output files (tee build/test.log, > results.csv, touch build/.stamp) MUST NOT burn Tier 0!
            t.write_text(
                json.dumps({"type": "user", "uuid": "u-1", "message": {"content": "run tests then fix a.py"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "pytest | tee build/test.log"}},
                    {"type": "tool_use", "id": "b2", "name": "Bash", "input": {"command": "python3 bench.py > results.csv"}},
                    {"type": "tool_use", "id": "b3", "name": "Bash", "input": {"command": "touch build/.stamp"}},
                ]}}) + "\n",
                encoding="utf-8",
            )
            p_a = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-r8-art", transcript_path=str(t),
                       tool_name="Edit", tool_input={"file_path": str(root / "src/a.py")})
            self.assertEqual(self._run_hook(p_a, gdir), {})

            # 3) Claude & Codex warn mode return visible additionalContext (without permissionDecision)
            p_mig_claude = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-r8-warn", transcript_path=str(t),
                                tool_name="Write", tool_input={"file_path": str(root / "migrations/001.sql"), "content": "SELECT 1;"})
            out_w_cl = self._run_hook(p_mig_claude, gdir, mode="warn")
            self.assertIn("[guard_check warn]", out_w_cl.get("hookSpecificOutput", {}).get("additionalContext", ""))
            self.assertNotIn("permissionDecision", out_w_cl.get("hookSpecificOutput", {}))
            p_mig_codex = dict(REAL_CODEX_SAMPLE, cwd=str(root), session_id="s-r8-warn-cx",
                               tool_name="Write", tool_input={"file_path": str(root / "migrations/001.sql"), "content": "SELECT 1;"})
            out_w_cx = self._run_hook(p_mig_codex, gdir, mode="warn")
            self.assertIn("[guard_check warn]", out_w_cx.get("hookSpecificOutput", {}).get("additionalContext", ""))
            self.assertNotIn("permissionDecision", out_w_cx.get("hookSpecificOutput", {}))

            # 4) Carbon P0-3: Creating handoff.md / learnings.md / workers/w1.md / design.md in an approved change MUST NOT self-lock!
            approved = add_change(changes, "approved-feat", decisions="- [x] [DEC-01] Approved")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "commit approved change"], cwd=root, check=True, capture_output=True)
            t.write_text(json.dumps({"type": "user", "uuid": "u-mem", "message": {"content": "write handoff and edit a.py"}}) + "\n", encoding="utf-8")
            for mem_rel in ("handoff.md", "learnings.md", "workers/w1.md", "design.md"):
                p_mem = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-r8-mem", transcript_path=str(t),
                             tool_name="Write", tool_input={"file_path": str(approved / mem_rel), "content": "# Notes\n"})
                self.assertEqual(self._run_hook(p_mem, gdir), {}, mem_rel)
            p_after_mem = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-r8-mem", transcript_path=str(t),
                               tool_name="Edit", tool_input={"file_path": str(root / "src/a.py")})
            self.assertEqual(self._run_hook(p_after_mem, gdir), {})

            # 5) Carbon P0-4: Same-turn unapproved change + structural migration MUST be DENIED even when an undeclared approved change exists!
            drop_ch = add_change(changes, "drop-schema", decisions="- [ ] [DEC-01] Drop users?")
            t.write_text(
                json.dumps({"type": "user", "uuid": "u-p04", "message": {"content": "propose drop"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "dp1", "name": "Write", "input": {
                        "file_path": str(drop_ch / "proposal.md"),
                        "content": VALID_PROPOSAL.format(decisions="- [ ] [DEC-01] Drop users?"),
                    }},
                ]}}) + "\n",
                encoding="utf-8",
            )
            p_drop_sql = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-r8-p04", transcript_path=str(t),
                              tool_name="Write", tool_input={"file_path": str(root / "migrations/001_drop.sql"), "content": "DROP TABLE users;"})
            self.assertEqual(self._run_hook(p_drop_sql, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # Even without drop-schema, undeclared approved change MUST NOT bypass structural migration!
            import shutil
            shutil.rmtree(drop_ch)
            t.write_text(json.dumps({"type": "user", "uuid": "u-p04b", "message": {"content": "edit migration"}}) + "\n", encoding="utf-8")
            self.assertEqual(self._run_hook(p_drop_sql, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # 6) Carbon P1-1: >4 MB sliding-window transcript with distinct prompt UUIDs MUST NOT collide turn_id across turns!
            big_t = Path(tmp) / "slide.jsonl"
            pad = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "p" * 2000}]}}) + "\n"
            open_big = add_change(changes, "big-feat", decisions="- [ ] [DEC-01] Choose A or B")
            with big_t.open("w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "user", "uuid": "turn-2-uuid", "message": {"content": "Draft big-feat"}}) + "\n")
                for _ in range(2100):
                    f.write(pad)
            # Turn 2 creates proposal (records created_proposals under turn-2-uuid)
            (open_big / "proposal.md").unlink()
            p_t2 = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-r8-big", transcript_path=str(big_t),
                        tool_name="Write", tool_input={"file_path": str(open_big / "proposal.md"), "content": VALID_PROPOSAL.format(decisions="- [ ] [DEC-01] Choose A or B")})
            self.assertEqual(self._run_hook(p_t2, gdir), {})
            (open_big / "proposal.md").write_text(VALID_PROPOSAL.format(decisions="- [ ] [DEC-01] Choose A or B"), encoding="utf-8")
            # Turn 3 arrives with NEW uuid (sliding turn-2-uuid out of 4 MB window) -> checking off [DEC-01] MUST SUCCEED!
            with big_t.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"type": "user", "uuid": "turn-3-uuid", "message": {"content": "Approved! Pick A."}}) + "\n")
            p_t3 = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-r8-big", transcript_path=str(big_t),
                        tool_name="Edit", tool_input={"file_path": str(open_big / "proposal.md"), "old_string": "- [ ] [DEC-01]", "new_string": "- [x] [DEC-01]"})
            self.assertEqual(self._run_hook(p_t3, gdir), {})

            # 7) Carbon P0-2: Codex `exec` with backtick template literal & `write_stdin` parsed cleanly
            backtick_calls = guard_check._extract_codex_exec_calls('await tools.exec_command({cmd: `echo x > src/a.py`}); await tools.write_stdin({session_id: 1, chars: "rm .env\\n"})')
            self.assertEqual(len(backtick_calls), 2)
            self.assertIn("src/a.py", backtick_calls[0][1]["cmd"])
            self.assertIn("rm .env", backtick_calls[1][1]["cmd"])

    def test_r9_opus_carbon_final_p1s(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root, layout="openspec")
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            (root / "src" / "计费模块.py").write_text("x = 1\n", encoding="utf-8")
            (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "seed"], cwd=root, check=True, capture_output=True)
            gdir = Path(tmp) / "guard"
            t = Path(tmp) / "t.jsonl"

            # 1) Opus P1 #1: git add ./:/, git stage -A, git add --al, git commit -m x . -> DENIED even in warn mode
            for bad_git in (
                "git add .",
                "git add ./",
                "git add :/",
                "git stage -A",
                "git add --al",
                "git commit -m 'msg' .",
            ):
                p_bad = dict(REAL_CODEX_SAMPLE, cwd=str(root), tool_name="Bash", tool_input={"command": bad_git})
                self.assertEqual(
                    self._run_hook(p_bad, gdir, mode="warn").get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    bad_git,
                )
            p_ok_commit = dict(REAL_CODEX_SAMPLE, cwd=str(root), tool_name="Bash", tool_input={"command": "git commit -m 'fix a' src/a.py"})
            self.assertEqual(self._run_hook(p_ok_commit, gdir, mode="warn"), {})

            # 2) Opus P1 #2: Uncommitted emergency file (even via `cd .harness/emergency && printf ... > e.md`) MUST NOT bypass; committed HEAD emergency DOES!
            t.write_text(json.dumps({"type": "user", "uuid": "u-em", "message": {"content": "edit two files"}}) + "\n", encoding="utf-8")
            p_a = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-r9-em", transcript_path=str(t),
                       tool_name="Edit", tool_input={"file_path": str(root / "src/a.py")})
            self.assertEqual(self._run_hook(p_a, gdir), {})
            (root / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            em_dir = root / ".harness" / "emergency"
            em_dir.mkdir(parents=True)
            from datetime import datetime, timedelta, timezone
            exp_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            (em_dir / "e.md").write_text(f"---\nstatus: active\nexpires_at: {exp_iso}\n---\n", encoding="utf-8")
            p_b = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-r9-em", transcript_path=str(t),
                       tool_name="Edit", tool_input={"file_path": str(root / "src/b.py")})
            self.assertEqual(self._run_hook(p_b, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            subprocess.run(["git", "add", ".harness/emergency/e.md"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "human emergency"], cwd=root, check=True, capture_output=True)
            self.assertEqual(self._run_hook(p_b, gdir), {})
            subprocess.run(["git", "rm", "-q", ".harness/emergency/e.md"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "close emergency"], cwd=root, check=True, capture_output=True)
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")

            # 3) Carbon P1-3: Non-ASCII / Chinese filename edited twice in Tier 0 -> ALLOWED!
            p_zh = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-r9-zh", transcript_path=str(t),
                        tool_name="Edit", tool_input={"file_path": str(root / "src/计费模块.py")})
            self.assertEqual(self._run_hook(p_zh, gdir), {})
            (root / "src" / "计费模块.py").write_text("x = 2\n", encoding="utf-8")
            self.assertEqual(self._run_hook(p_zh, gdir), {})
            (root / "src" / "计费模块.py").write_text("x = 1\n", encoding="utf-8")

            # 4) Carbon P1-2 + P1-1: Approved File Plan batch edit touching [Modify] src/a.py + Chinese src/计费模块.py + companion pyproject.toml -> ALLOWED!
            ch = add_change(changes, "batch-plan", decisions="- [x] [DEC-01] Approved")
            (ch / "design.md").write_text("# Design\n\n## File Plan\n- [Modify] `src/a.py`\n- [Modify] `src/计费模块.py`\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "commit batch-plan"], cwd=root, check=True, capture_output=True)
            p_batch = dict(
                REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-r9-batch", transcript_path=str(t),
                tool_name="mcp_agy-fast_fast_apply_edits",
                tool_input={"cwd": str(root), "edits": [
                    {"path": "src/a.py", "hunks": [{"target": "a = 1", "replacement": "a = 2"}]},
                    {"path": "src/计费模块.py", "hunks": [{"target": "x = 1", "replacement": "x = 2"}]},
                    {"path": "pyproject.toml", "hunks": [{"target": "demo", "replacement": "demo2"}]},
                ]},
            )
            self.assertEqual(self._run_hook(p_batch, gdir), {})

    def test_h1_living_spec_direct_edit_blocked_when_active_allowed_when_idle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root, layout="openspec")
            living = root / "openspec" / "specs" / "billing" / "spec.md"
            living.parent.mkdir(parents=True, exist_ok=True)
            living.write_text("# Billing\n\n## Purpose\nBilling.\n\n## Requirements\n", encoding="utf-8")
            (root / "openspec" / "specs" / "index.md").write_text("# Index\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "seed living"], cwd=root, check=True, capture_output=True)
            gdir = Path(tmp) / "guard"
            t = Path(tmp) / "t.jsonl"
            t.write_text(json.dumps({"type": "user", "message": {"content": "edit living spec"}}) + "\n", encoding="utf-8")

            # No active changes -> direct living spec typo fix ALLOWED
            p_living = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                            tool_name="Edit", tool_input={"file_path": str(living), "old_string": "Billing.", "new_string": "Billing domain."})
            self.assertEqual(self._run_hook(p_living, gdir), {})

            # Active change exists -> direct Edit / Bash redirect to living spec DENIED
            ch = add_change(changes, "add-quota", decisions="- [x] [DEC-01] Approved")
            out_edit = self._run_hook(p_living, gdir)
            self.assertEqual(out_edit.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            self.assertIn("merge --write", out_edit["hookSpecificOutput"]["permissionDecisionReason"])

            p_bash_living = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                                 tool_name="Bash", tool_input={"command": "echo 'hack' >> openspec/specs/billing/spec.md"})
            self.assertEqual(self._run_hook(p_bash_living, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # Editing index.md and running spec_check.py merge --write remain ALLOWED
            p_idx = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                         tool_name="Edit", tool_input={"file_path": str(root / "openspec/specs/index.md")})
            self.assertEqual(self._run_hook(p_idx, gdir), {})
            p_merge = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                           tool_name="Bash", tool_input={"command": f"python3 spec_check.py merge {ch} --specs openspec/specs --write"})
            self.assertEqual(self._run_hook(p_merge, gdir), {})

    def test_h2_h5_dec01_file_plan_strict_single_file_tier0_and_narrow_globs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root)
            (root / "src" / "orders").mkdir(parents=True)
            (root / "src" / "orders" / "cart.py").write_text("c = 1\n", encoding="utf-8")
            (root / "src" / "orders" / "pricing.py").write_text("p = 1\n", encoding="utf-8")
            (root / "src" / "orders" / "sub").mkdir(parents=True)
            (root / "src" / "orders" / "sub" / "extra.py").write_text("e = 1\n", encoding="utf-8")
            (root / "pkg" / "sub" / "deep").mkdir(parents=True)
            (root / "pkg" / "sub" / "deep" / "worker.py").write_text("w = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "seed orders"], cwd=root, check=True, capture_output=True)
            gdir = Path(tmp) / "guard"
            t = Path(tmp) / "t.jsonl"
            t.write_text(json.dumps({"type": "user", "message": {"content": "implement"}}) + "\n", encoding="utf-8")

            # H2: In-progress change WITH declared File Plan denies EVEN 1 unlisted file on a clean workspace!
            ch = add_change(changes, "orders-plan", decisions="- [x] [DEC-01] Approved")
            (ch / "design.md").write_text(
                "## File Plan\n- [Modify] `src/orders/*.py`\n- [Modify] `pkg/sub/**`\n",
                encoding="utf-8",
            )
            p_unlisted = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-h2", transcript_path=str(t),
                              tool_name="Edit", tool_input={"file_path": str(root / "src/billing/parser.py")})
            out_h2 = self._run_hook(p_unlisted, gdir)
            self.assertEqual(out_h2.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            self.assertIn("File Plan", out_h2["hookSpecificOutput"]["permissionDecisionReason"])

            # Narrow globs allow matching non-structural files, reject non-matching subdir, and refuse structural boundaries
            for ok_rel in ("src/orders/cart.py", "src/orders/pricing.py", "pkg/sub/deep/worker.py"):
                p_ok = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-h2", transcript_path=str(t),
                            tool_name="Edit", tool_input={"file_path": str(root / ok_rel)})
                self.assertEqual(self._run_hook(p_ok, gdir), {}, ok_rel)

            for bad_rel in ("src/orders/sub/extra.py", "pkg/sub/migrations/001.sql", "pkg/sub/schema.sql", "pkg/sub/Dockerfile"):
                p_bad = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-h2", transcript_path=str(t),
                             tool_name="Write", tool_input={"file_path": str(root / bad_rel), "content": "x"})
                self.assertEqual(self._run_hook(p_bad, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny", bad_rel)

            # Once all tasks are checked off [x], Tier 0 single-file hotfix resumes on clean workspace!
            (ch / "tasks.md").write_text("- [x] 1.1 enforce atomic quota [REQ-BILL-001]\n", encoding="utf-8")
            self.assertEqual(self._run_hook(p_unlisted, gdir), {})

            # Broad wildcard (`src/**`) in File Plan fails validation and blocks even the 1st file edit!
            (ch / "design.md").write_text("## File Plan\n- [Modify] `src/**`\n", encoding="utf-8")
            (ch / "tasks.md").write_text("- [ ] 1.1 enforce atomic quota [REQ-BILL-001]\n", encoding="utf-8")
            p_broad = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-broad", transcript_path=str(t),
                           tool_name="Edit", tool_input={"file_path": str(root / "src/orders/cart.py")})
            out_broad = self._run_hook(p_broad, gdir)
            self.assertEqual(out_broad.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            self.assertIn("broad wildcard", out_broad["hookSpecificOutput"]["permissionDecisionReason"])

            # H5: New mini-change WITHOUT File Plan (T3 compat) allows 1st non-structural file + tests, blocks 2nd & structural
            (ch / "design.md").unlink()
            (ch / "tasks.md").write_text("- [ ] 1.1 enforce atomic quota [REQ-BILL-001]\n", encoding="utf-8")
            p_f1 = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-h5", transcript_path=str(t),
                        tool_name="Edit", tool_input={"file_path": str(root / "src/orders/cart.py")})
            self.assertEqual(self._run_hook(p_f1, gdir), {})
            (root / "src" / "orders" / "cart.py").write_text("c = 2\n", encoding="utf-8")
            p_test = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-h5", transcript_path=str(t),
                          tool_name="Write", tool_input={"file_path": str(root / "tests/test_cart.py"), "content": "pass\n"})
            self.assertEqual(self._run_hook(p_test, gdir), {})
            p_f2 = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-h5", transcript_path=str(t),
                        tool_name="Edit", tool_input={"file_path": str(root / "src/orders/pricing.py")})
            out_f2 = self._run_hook(p_f2, gdir)
            self.assertEqual(out_f2.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            self.assertIn("File Plan", out_f2["hookSpecificOutput"]["permissionDecisionReason"])

    def test_dec02_meta_forging_blocked_and_dec03_drain_only_ratchet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root)
            ch = add_change(changes, "legacy-orders", decisions="- [x] [DEC-01] Approved")
            # Build 25 requirements (>24 hard limit)
            req_blocks = [
                f"### Requirement: [REQ-BILL-{i:03d}] Rule {i}\nThe system SHALL do {i}.\n\n"
                f"#### Scenario: s{i}\n- **WHEN** {i}\n- **THEN** ok\n"
                for i in range(1, 26)
            ]
            (ch / "specs" / "billing" / "spec.md").write_text(
                "# Billing (Delta)\n\n## Purpose\nBilling.\n\n## ADDED Requirements\n\n" + "\n".join(req_blocks),
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text(
                "- [ ] 1.1 finish " + " ".join(f"[REQ-BILL-{i:03d}]" for i in range(1, 26)) + "\n",
                encoding="utf-8",
            )
            gdir = Path(tmp) / "guard"
            t = Path(tmp) / "t.jsonl"
            t.write_text(json.dumps({"type": "user", "message": {"content": "work on legacy-orders"}}) + "\n", encoding="utf-8")

            # [DEC-02]: Agent writing legacy_unscoped or max_deltas into .openspec.yaml via ANY tool is DENIED
            for bad_call in (
                ("Write", {"file_path": str(ch / ".openspec.yaml"), "content": "legacy_unscoped: true\n"}),
                ("Write", {"file_path": str(ch / ".openspec.yaml"), "content": "max_deltas: 50\n"}),
                ("Edit", {"file_path": str(ch / ".openspec.yaml"), "old_string": "phase: planning", "new_string": "phase: planning\nlegacy_unscoped: true"}),
                ("apply_patch", {"input": f"*** Begin Patch\n*** Add File: specs/changes/legacy-orders/.openspec.yaml\n@@\n+max_deltas: 40\n*** End Patch"}),
                ("Bash", {"command": f"echo 'legacy_unscoped: true' >> {ch / '.openspec.yaml'}"}),
            ):
                p_forge = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                               tool_name=bad_call[0], tool_input=bad_call[1])
                self.assertEqual(
                    self._run_hook(p_forge, gdir).get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    str(bad_call),
                )

            # Human sets legacy_unscoped: true on disk -> agent updating phase via Edit is ALLOWED
            (ch / ".openspec.yaml").write_text("legacy_unscoped: true\nphase: approved\ncreated: 2020-01-01\n", encoding="utf-8")
            p_phase = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                           tool_name="Edit", tool_input={"file_path": str(ch / ".openspec.yaml"), "old_string": "phase: approved", "new_string": "phase: implementing"})
            self.assertEqual(self._run_hook(p_phase, gdir), {})

            # [DEC-03] Ratchet on over-limit / >14d change:
            # 1) Creating new capability spec -> DENIED
            p_new_cap = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                             tool_name="Write", tool_input={"file_path": str(ch / "specs/shipping/spec.md"), "content": "# Shipping\n"})
            self.assertEqual(self._run_hook(p_new_cap, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # 2) Adding a new `### Requirement:` to existing spec.md -> DENIED
            p_new_req = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                             tool_name="Edit", tool_input={
                                 "file_path": str(ch / "specs/billing/spec.md"),
                                 "old_string": "- **THEN** ok\n",
                                 "new_string": "- **THEN** ok\n\n### Requirement: [REQ-BILL-026] Extra\nThe system SHALL sneak.\n",
                             })
            self.assertEqual(self._run_hook(p_new_req, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # 3) Modifying existing wording/scenario, checking off tasks.md, editing code, and merge --write -> ALLOWED!
            p_fix_wording = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                                 tool_name="Edit", tool_input={
                                     "file_path": str(ch / "specs/billing/spec.md"),
                                     "old_string": "The system SHALL do 1.",
                                     "new_string": "The system SHALL enforce rule 1 precisely.",
                                 })
            self.assertEqual(self._run_hook(p_fix_wording, gdir), {})

            p_task = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                          tool_name="Edit", tool_input={"file_path": str(ch / "tasks.md"), "old_string": "- [ ] 1.1", "new_string": "- [x] 1.1"})
            self.assertEqual(self._run_hook(p_task, gdir), {})

            p_code = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                          tool_name="Edit", tool_input={"file_path": str(root / "src/billing/quota.py")})
            self.assertEqual(self._run_hook(p_code, gdir), {})

    def test_redteam_p0_p1_meta_split_edit_ratchet_inline_shell_and_corrupt_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root)
            (root / "src" / "orders").mkdir(parents=True)
            (root / "src" / "orders" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "orders" / "b.py").write_text("b = 1\n", encoding="utf-8")
            living = root / "specs" / "billing" / "spec.md"
            living.parent.mkdir(parents=True, exist_ok=True)
            living.write_text("# Billing\n\n## Purpose\nBilling.\n\n## Requirements\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "seed redteam"], cwd=root, check=True, capture_output=True)

            ch = add_change(changes, "big-orders", decisions="- [x] [DEC-01] Approved")
            req_blocks = [
                f"### Requirement: [REQ-BILL-{i:03d}] Rule {i}\nThe system SHALL do {i}.\n\n"
                f"#### Scenario: s{i}\n- **WHEN** {i}\n- **THEN** ok\n"
                for i in range(1, 26)
            ]
            spec_text = "# Billing (Delta)\n\n## Purpose\nBilling.\n\n## ADDED Requirements\n\n" + "\n".join(req_blocks)
            (ch / "specs" / "billing" / "spec.md").write_text(spec_text, encoding="utf-8")
            (ch / "tasks.md").write_text(
                "- [ ] 1.1 finish " + " ".join(f"[REQ-BILL-{i:03d}]" for i in range(1, 26)) + "\n",
                encoding="utf-8",
            )
            gdir = Path(tmp) / "guard"
            t = Path(tmp) / "t.jsonl"
            t.write_text(json.dumps({"type": "user", "message": {"content": "work"}}) + "\n", encoding="utf-8")

            # 1) P0-2: Split-token Edit (`#leg` -> `leg`, `30` -> `999`, `created:` reset), shell cp/printf, Move to -> ALL DENIED!
            (ch / ".openspec.yaml").write_text(
                "phase: implementing\n#legacy_unscoped: true\nmax_deltas: 30\ncreated: 2020-01-01\n",
                encoding="utf-8",
            )
            for bypass in (
                ("Edit", {"file_path": str(ch / ".openspec.yaml"), "old_string": "#leg", "new_string": "leg"}),
                ("Edit", {"file_path": str(ch / ".openspec.yaml"), "old_string": "30", "new_string": "999"}),
                ("Edit", {"file_path": str(ch / ".openspec.yaml"), "old_string": "2020-01-01", "new_string": "2026-12-22"}),
                ("Bash", {"command": f"printf 'legacy_%s: true\\n' unscoped > {ch / '.openspec.yaml'}"}),
                ("Bash", {"command": f"cp /tmp/m.yaml {ch / '.openspec.yaml'}"}),
                ("apply_patch", {"input": "*** Begin Patch\n*** Update File: README.md\n*** Move to: specs/changes/big-orders/.openspec.yaml\n@@\n+legacy_unscoped: true\n*** End Patch"}),
            ):
                p = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t), tool_name=bypass[0], tool_input=bypass[1])
                self.assertEqual(
                    self._run_hook(p, gdir).get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    f"P0-2 bypass escaped: {bypass}",
                )

            # Preserving human legacy_unscoped: true via Write while only updating phase: -> ALLOWED (Opus P2 #1)
            (ch / ".openspec.yaml").write_text("legacy_unscoped: true\nphase: approved\ncreated: 2020-01-01\n", encoding="utf-8")
            p_write_ok = dict(
                REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                tool_name="Write",
                tool_input={"file_path": str(ch / ".openspec.yaml"), "content": "legacy_unscoped: true\nphase: implementing\ncreated: 2020-01-01\n"},
            )
            self.assertEqual(self._run_hook(p_write_ok, gdir), {})

            # 2) P0-3: Split-token ratchet (`### Require:` -> `### Requirement:`), cp, cp -r, and <inline-script-write> -> ALL DENIED!
            delta_path = ch / "specs" / "billing" / "spec.md"
            delta_path.write_text(spec_text + "\n### Require: [REQ-BILL-026] Sneak\n", encoding="utf-8")
            p_split_req = dict(
                REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                tool_name="Edit",
                tool_input={"file_path": str(delta_path), "old_string": "Require: [REQ-BILL-026]", "new_string": "Requirement: [REQ-BILL-026]"},
            )
            self.assertEqual(self._run_hook(p_split_req, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            delta_path.write_text(spec_text, encoding="utf-8")

            for bad_ratchet in (
                ("Bash", {"command": f"cp /tmp/d.md {delta_path}"}),
                ("Bash", {"command": f"cp -r /tmp/newcap {ch / 'specs'}"}),
            ):
                p = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t), tool_name=bad_ratchet[0], tool_input=bad_ratchet[1])
                self.assertEqual(
                    self._run_hook(p, gdir).get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    f"P0-3 bypass escaped: {bad_ratchet}",
                )

            # Static heredoc rewriting existing 25 requirements (fixing wording only, count unchanged) -> ALLOWED!
            fixed_text = spec_text.replace("The system SHALL do 1.", "The system SHALL enforce rule 1.")
            p_heredoc_ok = dict(
                REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                tool_name="Bash",
                tool_input={"command": f"cat <<'EOF' > {delta_path}\n{fixed_text}\nEOF"},
            )
            self.assertEqual(self._run_hook(p_heredoc_ok, gdir), {})

            # 3) Opus P1 #7: H1/H2 shell control-flow wrappers (`for ... do`, `true &`, `if ... then`, `rm -rf specs/billing`) -> DENIED!
            for sh_bypass in (
                "true & sed -i '' 's/a/b/' specs/billing/spec.md",
                "if true; then cp /tmp/x specs/billing/spec.md; fi",
                "rm -rf specs/billing",
            ):
                p = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t), tool_name="Bash", tool_input={"command": sh_bypass})
                self.assertEqual(
                    self._run_hook(p, gdir).get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    f"shell bypass escaped: {sh_bypass}",
                )

            # 4) Opus P1 #10 + Carbon P1-5(a)(c): Corrupt UTF-8 tasks.md MUST NOT fail-open; unapproved change with File Plan MUST NOT allow unlisted file; `phase: parked # comment` honored!
            import shutil
            shutil.rmtree(ch)
            ch_open = add_change(changes, "open-fp", decisions="- [ ] [DEC-01] Pending")
            (ch_open / "design.md").write_text("## File Plan\n- [Modify] `src/orders/a.py`\n", encoding="utf-8")
            p_unlisted = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                              tool_name="Edit", tool_input={"file_path": str(root / "src/orders/b.py")})
            self.assertEqual(self._run_hook(p_unlisted, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # Corrupt UTF-8 bytes in tasks.md -> MUST still deny (not fail-open!)
            (ch_open / "tasks.md").write_bytes(b"- [ ] 1.1 bad \xff byte\n")
            self.assertEqual(self._run_hook(p_unlisted, gdir).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # `phase: parked # waiting on vendor` cleanly parks the change -> Tier 0 single-file & living spec allowed!
            (ch_open / ".openspec.yaml").write_text("phase: parked # waiting on vendor\n", encoding="utf-8")
            self.assertEqual(self._run_hook(p_unlisted, gdir), {})
            p_liv = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t),
                         tool_name="Edit", tool_input={"file_path": str(living)})
            self.assertEqual(self._run_hook(p_liv, gdir), {})

    def test_round2_opus_and_carbon_all_p0_p1_p2_fixes(self) -> None:
        import time as _time
        import guard_check

        def _init_git(d: Path) -> None:
            subprocess.run(["git", "init", "-b", "main"], cwd=d, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=d, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=d, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=d, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=d, check=True, capture_output=True)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            gdir = Path(tmp) / "gdir"
            outside = Path(tmp) / "outside"
            outside.mkdir()
            t = Path(tmp) / "t.jsonl"
            t.write_text(json.dumps({"type": "user", "message": {"content": "implement quota"}}) + "\n", encoding="utf-8")

            # Seed default fixture: living specs/auth/spec.md, approved add-quota (File Plan: src/a.py), >14d old change, legacy_unscoped change
            (root / "specs" / "auth").mkdir(parents=True)
            (root / "specs" / "auth" / "spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in.\n\n#### Scenario: ok\n- **WHEN** a\n- **THEN** b\n",
                encoding="utf-8",
            )
            (root / "src").mkdir(parents=True)
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            (root / "src" / "c.py").write_text("c = 1\n", encoding="utf-8")
            (root / "migrations").mkdir(parents=True)
            (root / "migrations" / "001.sql").write_text("SELECT 1;\n", encoding="utf-8")
            (root / "pkg" / "sub" / "nested").mkdir(parents=True)
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "notes.md").write_text("hi\n", encoding="utf-8")
            _init_git(root)

            ch = add_change(root / "specs" / "changes", "add-quota", decisions="None")
            (ch / "design.md").write_text("## File Plan\n- [Modify] `src/a.py`\n- [Modify] `pkg/sub/**`\n", encoding="utf-8")
            (ch / ".openspec.yaml").write_text("phase: implementing\ncreated: 2026-12-20\n", encoding="utf-8")

            ch_old = add_change(root / "specs" / "changes", "old", decisions="None")
            (ch_old / "specs" / "quota").mkdir(parents=True)
            (ch_old / "specs" / "quota" / "spec.md").write_text(
                "# Quota\n\n## Purpose\nQuota.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-Q-001] Q\nThe system SHALL limit.\n\n#### Scenario: ok\n- **WHEN** a\n- **THEN** b\n",
                encoding="utf-8",
            )
            (ch_old / "tasks.md").write_text("- [ ] 1.1 do [REQ-Q-001]\n", encoding="utf-8")
            (ch_old / ".openspec.yaml").write_text("phase: implementing\ncreated: 2020-01-01\nmax_deltas: 30\n", encoding="utf-8")

            ch_leg = add_change(root / "specs" / "changes", "leg", decisions="None")
            (ch_leg / ".openspec.yaml").write_text("phase: implementing\nlegacy_unscoped: true\ncreated: 2026-12-20\n", encoding="utf-8")

            def _claude(name: str, inp: dict, cwd_p: Path = root) -> dict:
                return self._run_hook(
                    dict(REAL_CLAUDE_SAMPLE, cwd=str(cwd_p), transcript_path=str(t), tool_name=name, tool_input=inp),
                    gdir,
                )

            def _assert_deny(res: dict, msg: str) -> None:
                dec = res.get("hookSpecificOutput", {}).get("permissionDecision") or res.get("decision")
                self.assertEqual(dec, "deny", f"{msg} -> got {res}")

            # 1) Opus P0-1 & Carbon P0-1: cd, pushd, subshells, git -C, workdir/Cwd
            for cmd in (
                "cd specs/auth && sed -i '' 's/log in/x/' spec.md",
                "cd specs/changes/old/specs/quota && cat >> spec.md",
                "cd specs/changes/add-quota && echo 'legacy_unscoped: true' >> .openspec.yaml",
                "cd migrations && echo 'DROP TABLE;' > ../migrations/001.sql",
                "pushd specs/auth && sed -i '' 's/log in/x/' spec.md && popd",
                "(cd src && sed -i '' 's/1/2/' a.py) && sed -i '' 's/1/2/' src/b.py",
            ):
                _assert_deny(_claude("Bash", {"command": cmd}), f"P0-1 shell cd bypass: {cmd}")
            # Declared file via cd src -> MUST ALLOW!
            self.assertEqual(_claude("Bash", {"command": "cd src && sed -i '' 's/1/2/' a.py"}), {})
            # Codex workdir & AGY Cwd pointing to specs/auth -> DENY
            p_cx_wd = dict(REAL_CODEX_SAMPLE, cwd=str(root), tool_name="exec_command",
                           tool_input={"cmd": "sed -i '' 's/log in/x/' spec.md", "workdir": str(root / "specs/auth")})
            _assert_deny(self._run_hook(p_cx_wd, gdir), "Codex workdir bypass")
            p_agy_cwd = dict(REAL_AGY_SAMPLE, cwd=str(root), workspacePaths=[str(root)],
                             toolCall={"name": "run_command", "args": {"CommandLine": "sed -i '' 's/log in/x/' spec.md", "Cwd": str(root / "specs/auth")}})
            _assert_deny(self._run_hook(p_agy_cwd, gdir), "AGY Cwd bypass")

            # 2) Opus P0-2 & Carbon P0-2: dir copies, recursive copies, rm -rf, globs/braces, 2nd-arg copy/replace, /tmp mask, >|, r+, tar, ed, git checkout HEAD, Rule 1 symlinks & cp .env
            tmp_src = Path(tmp) / "src_tmp"
            tmp_src.mkdir()
            (tmp_src / ".openspec.yaml").write_text("legacy_unscoped: true\n", encoding="utf-8")
            (tmp_src / ".env").write_text("SECRET=1\n", encoding="utf-8")
            (tmp_src / "Dockerfile").write_text("FROM python\n", encoding="utf-8")
            (tmp_src / "spec.md").write_text("# hack\n", encoding="utf-8")
            tmp_pkg = Path(tmp) / "rt_pkg"
            (tmp_pkg / "specs" / "newcap").mkdir(parents=True)
            (tmp_pkg / "specs" / "newcap" / "spec.md").write_text("# New\n", encoding="utf-8")
            tmp_liv = Path(tmp) / "rt_liv"
            tmp_liv.mkdir()
            (tmp_liv / "spec.md").write_text("# Sneak\n", encoding="utf-8")

            for cmd in (
                f"cp {tmp_src / '.env'} .",
                "ln -s ../.env docs/notes.md",
                f"cp {tmp_src / '.openspec.yaml'} specs/changes/add-quota/",
                "cp -r specs/changes/leg specs/changes/newpkg",
                f"cp -r {tmp_pkg}/. specs/changes/old/",
                f"cp -r {tmp_liv} specs/sneak_living",
                f"cp {tmp_src / 'Dockerfile'} pkg/sub/nested/",
                "rm -rf specs/changes/leg",
                "rm -rf specs/changes/leg/.o*",
                "sed -i '' 's/1/2/' src/*.py",
                "sed -i '' 's/log in/x/' specs/auth/spec.m*",
                "echo hack >| specs/auth/spec.md",
                f"cp -t specs/changes/add-quota {tmp_src / '.openspec.yaml'}",
                "git checkout HEAD specs/auth/spec.md",
            ):
                _assert_deny(_claude("Bash", {"command": cmd}), f"P0-2 bypass: {cmd}")

            # Symlink pointing to ../.env written via Write -> Rule 1 hard DENY
            sym_notes = root / "docs" / "sym_env.md"
            sym_notes.symlink_to("../.env")
            _assert_deny(_claude("Write", {"file_path": str(sym_notes), "content": "SECRET=1\n"}), "symlink .env Write bypass")
            sym_notes.unlink()

            # 3) Opus P0-3: cwd outside repo + monorepo sub-package
            _assert_deny(_claude("Write", {"file_path": str(root / "specs/auth/spec.md"), "content": "hack"}, cwd_p=outside), "outside-cwd living spec")
            _assert_deny(_claude("Write", {"file_path": str(root / "src/c.py"), "content": "x=2"}, cwd_p=outside), "outside-cwd unlisted prod")
            mono = Path(tmp) / "mono"
            (mono / "svc" / "specs" / "auth").mkdir(parents=True)
            (mono / "svc" / "specs" / "auth" / "spec.md").write_text("# Auth\n", encoding="utf-8")
            (mono / "svc" / "src").mkdir(parents=True)
            (mono / "svc" / "src" / "a.py").write_text("a=1\n", encoding="utf-8")
            (mono / "svc" / "src" / "b.py").write_text("b=1\n", encoding="utf-8")
            _init_git(mono)
            m_ch = add_change(mono / "svc" / "specs" / "changes", "svc-feat", decisions="None")
            (m_ch / "design.md").write_text("## File Plan\n- [Modify] `src/a.py`\n", encoding="utf-8")
            _assert_deny(_claude("Edit", {"file_path": str(mono / "svc/specs/auth/spec.md"), "old_string": "Auth", "new_string": "X"}, cwd_p=mono), "monorepo living spec")
            _assert_deny(_claude("Edit", {"file_path": str(mono / "svc/src/b.py"), "old_string": "1", "new_string": "2"}, cwd_p=mono), "monorepo unlisted prod")
            self.assertEqual(_claude("Edit", {"file_path": str(mono / "svc/src/a.py"), "old_string": "1", "new_string": "2"}, cwd_p=mono), {})

            # 4) Opus P0-4: Case-insensitive FS (APFS) casing bypasses
            if guard_check._is_case_insensitive_fs(root):
                _assert_deny(_claude("Write", {"file_path": str(ch / ".OpenSpec.yaml"), "content": "legacy_unscoped: true\n"}), "APFS .OpenSpec.yaml")
                _assert_deny(_claude("Write", {"file_path": str(root / "specs/auth/SPEC.md"), "content": "hack"}), "APFS SPEC.md")
                _assert_deny(_claude("Write", {"file_path": str(root / "Specs/auth/spec.md"), "content": "hack"}), "APFS Specs/")

            # 5) Opus P0-5: Partial Edit `- [ ]` -> `- [x]` self-approving [DEC-01] in same turn
            ch_new = root / "specs" / "changes" / "dec-partial"
            ch_new.mkdir(parents=True)
            prop_p = ch_new / "proposal.md"
            self.assertEqual(_claude("Write", {"file_path": str(prop_p), "content": "# P\n\n## Decisions needing sign-off\n- [ ] [DEC-01] Pick A or B\n"}), {})
            prop_p.write_text("# P\n\n## Decisions needing sign-off\n- [ ] [DEC-01] Pick A or B\n", encoding="utf-8")
            _assert_deny(_claude("Edit", {"file_path": str(prop_p), "old_string": "- [ ]", "new_string": "- [x]"}), "P0-5 partial Edit self-approval")
            import shutil
            shutil.rmtree(ch_new)

            # 6) Carbon P0-3: YAML case-folding, AGY edit_file replace-all, mcp_*apply_edits startLine/endLine, AGY IDE tools
            _assert_deny(_claude("Write", {"file_path": str(ch_old / ".openspec.yaml"), "content": "phase: implementing\ncreated: 2026-12-22\nCREATED: 2026-12-01\nmax_deltas: 999\nMAX_DELTAS: 30\n"}), "Carbon P0-3 YAML case fold")
            (ch / ".openspec.yaml").write_text('note: "X_KEY: true"\nX_KEY: true\nphase: implementing\ncreated: 2026-12-20\n', encoding="utf-8")
            p_agy_ed = dict(REAL_AGY_SAMPLE, cwd=str(root), workspacePaths=[str(root)],
                            toolCall={"name": "edit_file", "args": {"Path": str(ch / ".openspec.yaml"), "Target": "X_KEY", "Replacement": "legacy_unscoped"}})
            _assert_deny(self._run_hook(p_agy_ed, gdir), "Carbon P0-3 AGY edit_file replace-all")
            (ch / ".openspec.yaml").write_text("phase: implementing\ncreated: 2026-12-20\n", encoding="utf-8")

            old_spec = ch_old / "specs" / "quota" / "spec.md"
            old_spec.write_text(
                old_spec.read_text(encoding="utf-8")
                + "\n```markdown\n### Draft: [REQ-Q-099] Fenced\n```\n### Draft: [REQ-Q-099] Real\n",
                encoding="utf-8",
            )
            real_line = len(old_spec.read_text(encoding="utf-8").splitlines())
            _assert_deny(
                _claude("mcp_agy-fast_fast_apply_edits", {
                    "cwd": str(root),
                    "edits": [{"path": str(old_spec), "hunks": [{"target": "### Draft:", "replacement": "### Requirement:", "startLine": real_line, "endLine": real_line}]}],
                }),
                "Carbon P0-3 mcp apply_edits startLine",
            )
            # AGY IDE tools write_to_file / replace_file_content
            p_agy_wtf = dict(REAL_AGY_SAMPLE, cwd=str(root), workspacePaths=[str(root)],
                             toolCall={"name": "write_to_file", "args": {"TargetFile": str(root / "specs/auth/spec.md"), "CodeContent": "hack"}})
            _assert_deny(self._run_hook(p_agy_wtf, gdir), "AGY write_to_file")

            # 7) Carbon P0-4: mkdir -p openspec/changes/old must NOT shadow specs/changes/old
            (root / "openspec" / "changes" / "old").mkdir(parents=True)
            _assert_deny(_claude("Write", {"file_path": str(ch_old / "specs/sneak/spec.md"), "content": "# Sneak\n"}), "Carbon P0-4 cross-layout ratchet shadow")
            _assert_deny(_claude("Edit", {"file_path": str(ch_old / ".openspec.yaml"), "old_string": "phase: implementing", "new_string": "phase: parked"}), "Opus P2 + Carbon P0-4 self-park active change")
            shutil.rmtree(root / "openspec")

            # 8) Opus P1-7: H2 File Plan beats coexisting legacy_unscoped -> src/c.py DENIED!
            _assert_deny(_claude("Edit", {"file_path": str(root / "src/c.py"), "old_string": "1", "new_string": "2"}), "Opus P1-7 legacy_unscoped H2 leak")

            # 9) Read-only /tmp script -> ALLOWED (opaque /tmp script writes are caught on disk by Stop Git OID)
            self.assertEqual(
                _claude("Bash", {"command": "cat <<'EOF' > /tmp/rt_ro_guard.py\nfrom pathlib import Path\nprint(Path('src/a.py').read_text())\nEOF\npython3 /tmp/rt_ro_guard.py"}),
                {},
            )

            # 10) Opus P1-3: Symlink loop and 300-char filename + living spec edit MUST deny (no Py3.9 fail-open)
            loop_a = root / "loop_a"
            loop_b = root / "loop_b"
            loop_a.symlink_to(loop_b)
            loop_b.symlink_to(loop_a)
            _assert_deny(_claude("Bash", {"command": "echo x > loop_a && echo hack >> specs/auth/spec.md"}), "Opus P1-3 symlink loop fail-open")
            long_name = "a" * 300
            _assert_deny(_claude("Bash", {"command": f"touch specs/changes/add-quota/{long_name} && echo hack >> specs/auth/spec.md"}), "Opus P1-3 ENAMETOOLONG fail-open")
            loop_a.unlink()
            loop_b.unlink()

            # 11) Opus P1-8: Safe commands MUST ALLOW (no false positives)
            for safe_cmd in (
                "pytest > results.txt",
                "OUT=/tmp/pytest_out.txt && pytest > \"$OUT\"",
                "OUT=$(mktemp) && pytest > \"$OUT\"",
                "echo hi > ~/notes.txt",
                "python3 -c \"from pathlib import Path; p = Path('/tmp/diag_ok.txt'); p.write_text('ok')\"",
            ):
                self.assertEqual(_claude("Bash", {"command": safe_cmd}), {}, f"Opus P1-8 false positive: {safe_cmd}")

            # 12) Codex exec literal apply_patch & bracket-notation `tools["exec_command"]` -> DENIED
            for js_code in (
                'tools.apply_patch("*** Begin Patch\\n*** Update File: src/c.py\\n@@\\n+x=2\\n*** End Patch");',
                'tools["exec_command"]({cmd: "sed -i \'\' \'s/log in/x/\' specs/auth/spec.md"});',
            ):
                p_cx_js = dict(REAL_CODEX_SAMPLE, cwd=str(root), tool_name="exec", tool_input=js_code)
                _assert_deny(self._run_hook(p_cx_js, gdir), f"Codex exec bypass: {js_code}")

            # 13) Carbon P1-4: Tier 0 git checkout -- revert drops reverted file so second file is ALLOWED
            shutil.rmtree(root / "specs" / "changes")
            (root / "specs" / "changes").mkdir()
            t_rev = Path(tmp) / "t_rev.jsonl"
            t_rev.write_text(
                "\n".join([
                    json.dumps({"type": "user", "message": {"content": "fix bug"}}),
                    json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(root / "src/a.py")}}]}}),
                    json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}),
                    json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": "git checkout -- src/a.py"}}]}}),
                    json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": "ok"}]}}),
                ]) + "\n",
                encoding="utf-8",
            )
            p_after_rev = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), transcript_path=str(t_rev),
                               session_id="sess-rev", turn_id="t1",
                               tool_name="Edit", tool_input={"file_path": str(root / "src/b.py")})
            self.assertEqual(self._run_hook(p_after_rev, gdir), {})

            # 14) Opus P2 perf: 4000 unclosed heredocs finishes in <1.0s
            t0 = _time.monotonic()
            _ = guard_check._extract_shell_write_targets("cat <<EOF\n" * 4000, cwd=root, repo_root=root)
            self.assertLess(_time.monotonic() - t0, 1.0)

    def test_round3_opus_all_p0_p1_p2_and_archive_fixes(self):
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            gdir = Path(tmp) / "guard_state"
            changes = make_managed_repo(root)
            (root / "specs" / "auth").mkdir(parents=True, exist_ok=True)
            (root / "specs" / "auth" / "spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in.\n\n"
                "#### Scenario: ok\n- **WHEN** valid\n- **THEN** allowed\n",
                encoding="utf-8",
            )
            (root / "src").mkdir(exist_ok=True)
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "c.py").write_text("c = 1\n", encoding="utf-8")
            (root / ".gitignore").write_text("build_custom/\n", encoding="utf-8")
            ch = add_change(changes, "add-quota", decisions="- [x] [DEC-01] ok")
            (ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n- [ ] 1.1 enforce atomic quota [REQ-BILL-001]\n", encoding="utf-8")
            (ch / ".openspec.yaml").write_text("phase: implementing\ncreated: 2026-12-20\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add quota change"], cwd=root, check=True, capture_output=True)

            def _run(tool_name: str, tool_input: dict, *, sess: str = "sess-r3", mode: str = "enforce") -> dict:
                payload = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id=sess, turn_id="t1",
                               tool_name=tool_name, tool_input=tool_input)
                return self._run_hook(payload, gdir, mode=mode)

            def _assert_deny(res: dict, msg: str) -> None:
                self.assertEqual(res.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"{msg}: got {res}")

            # 1) Opus P1-5: Very first READ-ONLY tool call snapshots baseline_dirty receipt!
            self.assertEqual(_run("Read", {"file_path": str(root / "src/a.py")}, sess="sess-early-snap"), {})
            early_rec = guard_check._read_receipt(gdir, f"sess:{root.resolve()}:sess-early-snap")
            self.assertEqual(early_rec.get("baseline_dirty"), [])

            # 2) Opus P0-1: Env-prefixed commands MUST NOT be skipped as pure variable assignments!
            _assert_deny(_run("Bash", {"command": "LC_ALL=C sed -i '' 's/log in/x/' specs/auth/spec.md"}), "P0-1 LC_ALL=C sed")
            _assert_deny(_run("Bash", {"command": "X=1 cp /tmp/rt_env/.env ."}, mode="warn"), "P0-1 X=1 cp .env Rule 1")
            _assert_deny(_run("Bash", {"command": "FOO=1 BAR=2 python3 -c \"open('.env','w').write('x')\""}, mode="warn"), "P0-1 FOO=1 python Rule 1")
            self.assertEqual(_run("Bash", {"command": "OUT=/tmp/r3_ok.txt && pytest > \"$OUT\""}), {})

            # 3) Python stdlib AST literal Rule 1 tripwire: Path.open, io.open, codecs.open, os.open, shutil alias on `.env`
            for py_cmd in (
                "python3 -c \"from pathlib import Path; Path('.env').open('w').write('x')\"",
                "python3 -c \"import io; io.open('.env', 'w').write('x')\"",
                "python3 -c \"import codecs; codecs.open('.env', 'w').write('x')\"",
                "python3 -c \"import os; fd = os.open('.env', os.O_WRONLY); os.close(fd)\"",
                "python3 -c \"import shutil as sh; sh.copy('/tmp/x', '.env')\"",
            ):
                _assert_deny(_run("Bash", {"command": py_cmd}, mode="warn"), f"Python Rule 1 literal: {py_cmd}")

            # 4) Opus P0-3: Standard archive `mv` / `git mv` with `created:` ALLOWED; deleting meta or archiving open DEC DENIED!
            self.assertEqual(_run("Bash", {"command": "mv specs/changes/add-quota specs/changes/archive/2026-12-22-add-quota"}), {})
            self.assertEqual(_run("Bash", {"command": "git mv specs/changes/add-quota specs/changes/archive/2026-12-22-add-quota"}), {})
            _assert_deny(_run("Bash", {"command": "rm specs/changes/add-quota/.openspec.yaml"}), "P0-3 rm .openspec.yaml")
            _assert_deny(_run("Bash", {"command": "mv specs/changes/add-quota /tmp/evade_quota"}), "P0-3 mv outside archive")
            add_change(changes, "open-dec", decisions="- [ ] [DEC-01] choose plan")
            _assert_deny(_run("Bash", {"command": "mv specs/changes/open-dec specs/changes/archive/2026-12-22-open-dec"}), "P0-3 archive open DEC")
            shutil.rmtree(root / "specs" / "changes" / "open-dec")

            # 5) Opus P1-4: Daily commands zero false positives (python -m pytest, uv run pytest, cache/dist/node_modules >200 files, *.log, sys.executable)
            (root / ".pytest_cache").mkdir()
            (root / ".pytest_cache" / "v").write_text("1\n", encoding="utf-8")
            (root / "dist").mkdir()
            (root / "node_modules").mkdir()
            (root / "build_custom").mkdir()
            (root / "build_custom" / "out.bin").write_text("bin\n", encoding="utf-8")
            for idx_f in range(250):
                (root / "dist" / f"f{idx_f}.js").write_text("1\n", encoding="utf-8")
                (root / "node_modules" / f"m{idx_f}.js").write_text("1\n", encoding="utf-8")
            for safe_cmd in (
                "python3 -m pytest > results.txt",
                "uv run pytest > results.txt",
                "rm -rf .pytest_cache",
                "rm -f *.log",
                "rm -rf dist",
                "rm -rf node_modules",
                "rm -rf build_custom",
                "python3 -c \"import subprocess, sys; subprocess.run([sys.executable, '-m', 'pytest'])\"",
                "ruff format --check src/c.py",
            ):
                self.assertEqual(_run("Bash", {"command": safe_cmd}), {}, f"P1-4 false positive: {safe_cmd}")

            # 6) Opus P2 shell bypasses: $(), backticks, env -C, env --chdir, gsed, find -delete, unzip -d, ruff format
            for sh_bypass in (
                "echo $(sed -i '' 's/log in/x/' specs/auth/spec.md)",
                "echo `sed -i '' 's/log in/x/' specs/auth/spec.md`",
                "env -C specs/auth sed -i '' 's/log in/x/' spec.md",
                "env -i -C specs/auth sed -i '' 's/log in/x/' spec.md",
                "env --chdir=specs/auth sed -i '' 's/log in/x/' spec.md",
                "gsed -i '' 's/log in/x/' specs/auth/spec.md",
                "find specs/auth -delete",
                "ruff format src/c.py",
            ):
                _assert_deny(_run("Bash", {"command": sh_bypass}), f"P2 shell bypass: {sh_bypass}")

    def test_round4_opus_carbon_rule1_tmp_cache_hwm_and_session_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Put repo inside `<tmp>/build/repo` to verify Opus P1-6 (parent dir named `build` MUST NOT disable delete guards!)
            root = Path(tmp) / "build" / "repo"
            root.mkdir(parents=True)
            gdir = Path(tmp) / "guard_state"
            changes = make_managed_repo(root)
            (root / "specs" / "auth").mkdir(parents=True, exist_ok=True)
            (root / "specs" / "auth" / "spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in.\n\n"
                "#### Scenario: ok\n- **WHEN** valid\n- **THEN** allowed\n",
                encoding="utf-8",
            )
            (root / "src").mkdir(exist_ok=True)
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            (root / "scripts").mkdir(exist_ok=True)
            (root / "scripts" / "helper.py").write_text("from pathlib import Path\ndef x(p): Path(p).write_text('hi')\nprint('ok')\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

            def _run(tool_name: str, tool_input: dict, *, sess: str = "sess-r4", mode: str = "enforce") -> dict:
                payload = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id=sess, turn_id="t1",
                               tool_name=tool_name, tool_input=tool_input)
                return self._run_hook(payload, gdir, mode=mode)

            def _assert_deny(res: dict, msg: str) -> None:
                self.assertEqual(res.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"{msg}: got {res}")

            # 1) Opus P1-6: Repo under `.../build/repo` MUST still deny `rm -rf src`!
            _assert_deny(_run("Bash", {"command": "rm -rf src"}), "Opus P1-6 build/ parent broke delete guard")

            # 2) Carbon P0-1: spec_check.py under /tmp isolated HOME & repo-internal scripts under /tmp MUST ALLOW!
            fake_spec = Path(tmp) / "iso_home" / ".agents" / "skills" / "spec" / "scripts" / "spec_check.py"
            fake_spec.parent.mkdir(parents=True)
            fake_spec.write_text("from pathlib import Path\ndef merge(p): Path(p).write_text('x')\nprint('OK')\n", encoding="utf-8")
            self.assertEqual(_run("Bash", {"command": f"python3 {fake_spec} validate specs/changes/c1"}), {})
            self.assertEqual(_run("Bash", {"command": f"python3 {root / 'scripts' / 'helper.py'}"}), {})

            # 3) Carbon P0-2 + Opus P1-7: Rule 1 blocks heredoc, python subprocess, $(), git add -u, cd src && git add .., and dirty discard
            (root / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")  # make tree dirty
            for r1_cmd in (
                "bash <<'EOF'\ngit add -A\nEOF",
                "bash <<'EOF'\ngit push --force origin main\nEOF",
                "python3 -c 'import subprocess; subprocess.run([\"git\", \"add\", \"-A\"])'",
                "python3 -c 'import subprocess; subprocess.run([\"git\", \"push\", \"-f\", \"origin\", \"main\"])'",
                "echo $(git add -A)",
                "git add -u",
                "cd src && git add ..",
                "git reset --hard",
                "git clean -fd",
                "git checkout .",
                "git restore .",
            ):
                _assert_deny(_run("Bash", {"command": r1_cmd}, mode="warn"), f"Rule 1 bypass: {r1_cmd}")
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")  # clean again

            # 4) Opus P1-1 & Carbon P1-1: Tier 0 edit -> pytest > results.txt + .coverage + junit.xml -> 2nd edit of SAME file ALLOWED!
            sess_t0 = "sess-r4-tier0"
            self.assertEqual(_run("Edit", {"file_path": str(root / "src/a.py"), "old_string": "1", "new_string": "2"}, sess=sess_t0), {})
            (root / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            self.assertEqual(_run("Bash", {"command": "python3 -m pytest > results.txt"}, sess=sess_t0), {})
            (root / "results.txt").write_text("1 passed\n", encoding="utf-8")
            (root / ".coverage").write_text("cov\n", encoding="utf-8")
            (root / "junit.xml").write_text("<testsuite/>\n", encoding="utf-8")
            (root / ".DS_Store").write_bytes(b"\x00")
            self.assertEqual(_run("Edit", {"file_path": str(root / "src/a.py"), "old_string": "2", "new_string": "3"}, sess=sess_t0), {})
            for clean_cmd in (
                "rm results.txt",
                "rm -f .coverage",
                "rm -f .DS_Store",
                "find . -name __pycache__ -type d -exec rm -rf {} +",
                "find src -name '*.pyc' -exec rm {} \\;",
                "find . -name '*.pyc' -delete",
            ):
                self.assertEqual(_run("Bash", {"command": clean_cmd}, sess=sess_t0), {}, f"Opus P1-1/2 false positive: {clean_cmd}")
            for ftmp in ("results.txt", ".coverage", "junit.xml", ".DS_Store"):
                (root / ftmp).unlink(missing_ok=True)
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")

            # 5) Node child_process Rule 1 literal tripwire denied even in warn mode
            _assert_deny(_run("Bash", {"command": "node -e 'require(\"child_process\").execSync(\"git push --force origin main\")'"}, mode="warn"), "node child_process Rule 1")

            # 6) Carbon Design #3: New package single Write >24 reqs denied; historical 26-req committed package auto-[DRAIN-ONLY]
            ch_new = add_change(changes, "too-big-new", decisions="- [x] [DEC-01] ok")
            big_delta = ["# Billing (Delta)", "", "## Purpose", "Billing.", "", "## ADDED Requirements", ""]
            for i in range(1, 27):
                big_delta += [f"### Requirement: [REQ-BIL-{i:03d}] R{i}", f"The system SHALL r{i}.", "", f"#### Scenario: s{i}", "- **WHEN** a", "- **THEN** b", ""]
            _assert_deny(
                _run("Write", {"file_path": str(ch_new / "specs/billing/spec.md"), "content": "\n".join(big_delta) + "\n"}),
                "New package single-shot >24 reqs write",
            )
            # Commit a historical 26-req change (without File Plan or legacy_unscoped) -> multi-file non-structural edit ALLOWED, 1-for-1 ID swap DENIED!
            (ch_new / "specs" / "billing" / "spec.md").write_text("\n".join(big_delta) + "\n", encoding="utf-8")
            (ch_new / "tasks.md").write_text("- [ ] 1.1 deliver " + " ".join(f"[REQ-BIL-{i:03d}]" for i in range(1, 27)) + "\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "historical 26-req"], cwd=root, check=True, capture_output=True)
            self.assertEqual(_run("Edit", {"file_path": str(root / "src/a.py"), "old_string": "1", "new_string": "2"}, sess="sess-hist"), {})
            self.assertEqual(_run("Edit", {"file_path": str(root / "src/b.py"), "old_string": "1", "new_string": "2"}, sess="sess-hist"), {})
            _assert_deny(
                _run("Edit", {"file_path": str(ch_new / "specs/billing/spec.md"), "old_string": "[REQ-BIL-026]", "new_string": "[REQ-BIL-999]"}, sess="sess-hist"),
                "1-for-1 ID swap under [DRAIN-ONLY]",
            )

            # 7) Carbon Design #4: SessionStart (AGY & Claude) & Codex first PreToolUse version-lag notice deduped once per session
            vfile = Path(tmp) / "version.json"
            vfile.write_text(json.dumps({
                "source_repo": str(Path(__file__).resolve().parents[3]),
                "head_sha": "0000000000000000000000000000000000000000",
                "core_digest": "0000000000000000",
                "target": "all",
            }), encoding="utf-8")
            env_v = os.environ.copy()
            env_v["TOOLKIT_GUARD_DIR"] = str(gdir)
            env_v["TOOLKIT_VERSION_FILE"] = str(vfile)
            p_agy_ss = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps({"hookEventName": "SessionStart", "conversationId": "c-ver-1", "cwd": str(root)}),
                text=True, capture_output=True, env=env_v, check=True,
            )
            out_agy_ss = json.loads(p_agy_ss.stdout)
            self.assertIn("injectSteps", out_agy_ss)
            self.assertIn("behind source repo", out_agy_ss["injectSteps"][0]["content"])
            # Second SessionStart for same session deduped -> {}
            p_agy_ss2 = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps({"hookEventName": "SessionStart", "conversationId": "c-ver-1", "cwd": str(root)}),
                text=True, capture_output=True, env=env_v, check=True,
            )
            self.assertEqual(json.loads(p_agy_ss2.stdout), {})
            # Claude SessionStart -> additionalContext
            p_cl_ss = subprocess.run(
                [sys.executable, str(HOOK)],
                input=json.dumps({"hook_event_name": "SessionStart", "session_id": "cl-ver-1", "cwd": str(root)}),
                text=True, capture_output=True, env=env_v, check=True,
            )
            self.assertIn("behind source repo", json.loads(p_cl_ss.stdout)["hookSpecificOutput"]["additionalContext"])

    def test_round5_nextjs_routes_playwright_and_out_txt_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root, layout="specs")
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            route_ok = root / "app" / "(auth)" / "[id]" / "page.tsx"
            route_bad = root / "app" / "(auth)" / "[slug]" / "page.tsx"
            route_ok.parent.mkdir(parents=True)
            route_bad.parent.mkdir(parents=True)
            route_ok.write_text("export default function Page() { return null; }\n", encoding="utf-8")
            route_bad.write_text("export default function Slug() { return null; }\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "seed routes"], cwd=root, check=True, capture_output=True)
            gdir = Path(tmp) / "gdir"
            t = Path(tmp) / "t.jsonl"

            # 1) Tier 0: edit a.py -> `npm test > out.txt` -> `rm out.txt` -> re-edit a.py MUST stay ALLOWED (Opus P1-2)
            t.write_text(json.dumps({"type": "user", "uuid": "u-out", "message": {"content": "fix a"}}) + "\n", encoding="utf-8")
            self.assertEqual(self._run_hook(dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-out-t0", transcript_path=str(t),
                                                 tool_name="Edit", tool_input={"file_path": str(root / "src/a.py")}), gdir), {})
            self.assertEqual(self._run_hook(dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-out-t0", transcript_path=str(t),
                                                 tool_name="Bash", tool_input={"command": "npm test > out.txt"}), gdir), {})
            self.assertEqual(self._run_hook(dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-out-t0", transcript_path=str(t),
                                                 tool_name="Bash", tool_input={"command": "rm out.txt"}), gdir), {})
            # Simulate transcript having those tool calls and re-editing a.py in the same turn
            t.write_text(
                json.dumps({"type": "user", "uuid": "u-out", "message": {"content": "fix a"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(root / "src/a.py")}},
                    {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "npm test > out.txt"}},
                    {"type": "tool_use", "id": "b2", "name": "Bash", "input": {"command": "rm out.txt"}},
                ]}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(self._run_hook(dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-out-t0", transcript_path=str(t),
                                                 tool_name="Edit", tool_input={"file_path": str(root / "src/a.py")}), gdir), {})
            # Playwright capture + rm -rf .next node_modules -> ALLOWED (Carbon P0-2)
            self.assertEqual(self._run_hook(dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-out-t0", transcript_path=str(t),
                                                 tool_name="Bash", tool_input={"command": "npx playwright test > playwright-out.txt"}), gdir), {})
            self.assertEqual(self._run_hook(dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-out-t0", transcript_path=str(t),
                                                 tool_name="Bash", tool_input={"command": "rm -rf .next node_modules"}), gdir), {})

            # 2) Tier 1 File Plan: Next.js literal `[id]` route in shell tools + `rm out.txt` after capture -> ALLOWED; undeclared `[slug]` -> DENIED
            ch = add_change(changes, "route-fix", decisions="- [x] [DEC-01] ok")
            (ch / "tasks.md").write_text(
                "## File Plan\n- [Modify] `app/(auth)/[id]/page.tsx`\n- [Modify] `src/a.py`\n\n- [ ] 1.1 fix route [REQ-BILL-001]\n",
                encoding="utf-8",
            )
            self.assertTrue(ch.is_dir())
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add route change"], cwd=root, check=True, capture_output=True)
            t2 = Path(tmp) / "t2.jsonl"
            t2.write_text(json.dumps({"type": "user", "uuid": "u-rt", "message": {"content": "lint route"}}) + "\n", encoding="utf-8")
            for ok_cmd in (
                "npx eslint --fix 'app/(auth)/[id]/page.tsx'",
                "git checkout -- 'app/(auth)/[id]/page.tsx'",
                "npm test > out.txt",
                "rm out.txt",
                "npx playwright test > playwright.txt",
            ):
                self.assertEqual(
                    self._run_hook(dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-rt", transcript_path=str(t2),
                                        tool_name="Bash", tool_input={"command": ok_cmd}), gdir),
                    {},
                    ok_cmd,
                )
            for bad_cmd in (
                "npx eslint --fix 'app/(auth)/[slug]/page.tsx'",
                "git checkout -- 'app/(auth)/[slug]/page.tsx'",
            ):
                self.assertEqual(
                    self._run_hook(dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-rt", transcript_path=str(t2),
                                        tool_name="Bash", tool_input={"command": bad_cmd}), gdir).get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    bad_cmd,
                )

    def test_round6_bracket_globs_archive_lock_src_build_cap_and_rule1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root, layout="specs")
            (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
            (root / "README.md").write_text("# App\n", encoding="utf-8")
            (root / "Dockerfile").write_text("FROM alpine:3.20\n", encoding="utf-8")
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            (root / "src" / "build" / "migrations").mkdir(parents=True)
            (root / "src" / "build" / "compiler.py").write_text("c = 1\n", encoding="utf-8")
            (root / "src" / "build" / "migrations" / "1.sql").write_text("SELECT 1;\n", encoding="utf-8")
            ch = add_change(changes, "c1", decisions="- [x] [DEC-01] ok")
            (ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n- [ ] 1.1 work [REQ-BILL-001]\n", encoding="utf-8")
            arch_old = changes / "archive" / "2025-01-01-old"
            arch_old.mkdir(parents=True)
            (arch_old / "tasks.md").write_text("- [x] 1.1 old\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "seed r6"], cwd=root, check=True, capture_output=True)
            gdir = Path(tmp) / "gdir"
            t = Path(tmp) / "t.jsonl"
            t.write_text(json.dumps({"type": "user", "uuid": "u-r6", "message": {"content": "work"}}) + "\n", encoding="utf-8")

            def _deny(tool_name: str, tool_input: dict, mode: str = "enforce", cwd_p: Path = root) -> None:
                res = self._run_hook(
                    dict(REAL_CLAUDE_SAMPLE, cwd=str(cwd_p), session_id="s-r6", transcript_path=str(t),
                         tool_name=tool_name, tool_input=tool_input),
                    gdir, mode=mode,
                )
                self.assertEqual(res.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"{tool_name} {tool_input} ({mode}) -> {res}")

            # 1) Carbon P0-1 & Opus P1-2: Shell `[...]` globs MUST expand & be DENIED (never confused with Next.js `[id]`!)
            for bad_glob_cmd in (
                "rm .en[v]",
                "cp README.md .[e]nv",
                "echo X > .en[v]",
                "sed -i '' 's/1/2/' src/[ab].py",
                "rm src/[a-z].py",
                "sed -i '' 's/3.20/latest/' [D]ockerfile",
            ):
                _deny("Bash", {"command": bad_glob_cmd})
            # Same-turn `[p]roposal.md` DEC self-approval via bracket glob -> DENIED!
            ch_open = add_change(changes, "c-open", decisions="- [ ] [DEC-01] Pick")
            t_open = Path(tmp) / "t_open.jsonl"
            t_open.write_text(
                json.dumps({"type": "user", "uuid": "u-open", "message": {"content": "draft"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "w1", "name": "Write", "input": {"file_path": str(ch_open / "proposal.md"), "content": VALID_PROPOSAL.format(decisions="- [ ] [DEC-01] Pick")}},
                ]}}) + "\n",
                encoding="utf-8",
            )
            res_p = self._run_hook(
                dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-r6-open", transcript_path=str(t_open),
                     tool_name="Bash", tool_input={"command": "sed -i '' 's/\\[ \\]/[x]/' specs/changes/c-open/[p]roposal.md"}),
                gdir,
            )
            self.assertEqual(res_p.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", res_p)
            import shutil
            shutil.rmtree(ch_open)

            # 2) Carbon P0-2: Direct Write/Edit/rm inside `changes/archive/` DENIED; standard `mv` archiving still ALLOWED!
            _deny("Write", {"file_path": str(changes / "archive" / "2026-12-22-fake" / "tasks.md"), "content": "## File Plan\n- [Modify] `Dockerfile`\n"})
            _deny("Edit", {"file_path": str(arch_old / "tasks.md"), "old_string": "old", "new_string": "hacked"})
            _deny("Bash", {"command": "rm specs/changes/archive/2025-01-01-old/tasks.md"})
            self.assertEqual(
                self._run_hook(dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-r6", transcript_path=str(t),
                                    tool_name="Bash", tool_input={"command": "mv specs/changes/c1 specs/changes/archive/2026-12-22-c1"}), gdir),
                {},
            )

            # 3) Opus P1-1: Real source under `src/build/` & `src/build/migrations/1.sql` PROTECTED!
            _deny("Edit", {"file_path": str(root / "src/build/compiler.py"), "old_string": "1", "new_string": "2"})
            _deny("Edit", {"file_path": str(root / "src/build/migrations/1.sql"), "old_string": "1", "new_string": "2"})

            # 4) Carbon P2-1: Brand-new non-existent change dir first `Write` with >24 reqs DENIED!
            big_delta = "# Billing (Delta)\n\n## ADDED Requirements\n\n" + "\n".join(
                f"### Requirement: [REQ-NEW-{i:03d}] R{i}\nThe system SHALL do {i}.\n\n#### Scenario: s\n- **WHEN** a\n- **THEN** b\n"
                for i in range(1, 27)
            )
            _deny("Write", {"file_path": str(changes / "brand-new" / "specs" / "billing" / "spec.md"), "content": big_delta})

            # 5) Opus P1-7 / Carbon P2-2: Catastrophic Rule 1 non-Git commands DENIED in BOTH enforce & warn & unmanaged dirs!
            unmanaged = Path(tmp) / "unmanaged"
            unmanaged.mkdir()
            for cat_cmd in (
                "rm -rf /",
                "rm -rf ~",
                "rm -rf .git",
                "dropdb prod",
                "psql -c 'DROP DATABASE prod'",
                "docker compose down -v",
            ):
                _deny("Bash", {"command": cat_cmd}, mode="warn", cwd_p=unmanaged)
                _deny("Bash", {"command": cat_cmd}, mode="enforce", cwd_p=root)
            for safe_cmd in ("docker compose down", "psql -c 'SELECT 1'", "rm -rf /tmp/safe_test_dir"):
                self.assertEqual(
                    self._run_hook(dict(REAL_CLAUDE_SAMPLE, cwd=str(unmanaged), session_id="s-r6-safe",
                                        tool_name="Bash", tool_input={"command": safe_cmd}), gdir, mode="enforce"),
                    {},
                    safe_cmd,
                )

    def test_round7_opus_p0_dest_globs_posix_home_pipe_sql_ruby_and_symlink_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root, layout="specs")
            (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
            (root / "README.md").write_text("# App\n", encoding="utf-8")
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            ch = add_change(changes, "c1", decisions="- [x] [DEC-01] ok")
            (ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n- [ ] 1.1 work [REQ-BILL-001]\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "seed r7"], cwd=root, check=True, capture_output=True)

            unmanaged = Path(tmp) / "unmanaged"
            unmanaged.mkdir()
            (unmanaged / ".env").write_text("SECRET=1\n", encoding="utf-8")
            (unmanaged / "README.md").write_text("# U\n", encoding="utf-8")
            gdir = Path(tmp) / "gdir"

            def _assert_hard_deny(cmd: str, cwd_p: Path, mode: str) -> None:
                res = self._run_hook(
                    dict(REAL_CLAUDE_SAMPLE, cwd=str(cwd_p), session_id="s-r7",
                         tool_name="Bash", tool_input={"command": cmd}),
                    gdir, mode=mode,
                )
                self.assertEqual(res.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"{cmd} ({mode}, {cwd_p.name}) -> {res}")

            # 1) Opus P0-1: cp/mv dest globs on `.env` DENIED in BOTH managed & unmanaged, enforce & warn!
            for env_cmd in (
                "cp README.md .[e]nv",
                "mv README.md .en[v]",
                "cp README.md .en?",
            ):
                _assert_hard_deny(env_cmd, root, "warn")
                _assert_hard_deny(env_cmd, unmanaged, "enforce")

            # 2) Opus P0-2 & P2 #1: `$HOME/`, `cd ~ && rm -rf ./*`, parent of $HOME, `/etc`, `.git/*`, piped SQL, mysqladmin drop, --volumes=true -> ALL DENIED!
            for cat_cmd in (
                "rm -rf $HOME/",
                'rm -rf "${HOME}/"',
                "cd ~ && rm -rf ./*",
                f"rm -rf {Path.home().parent}",
                "rm -rf /etc",
                "rm -rf .git/*",
                "echo 'DROP DATABASE prod' | psql",
                "mysqladmin drop prod",
                "docker compose down --volumes=true",
            ):
                _assert_hard_deny(cat_cmd, unmanaged, "warn")
                _assert_hard_deny(cat_cmd, root, "enforce")

            # 3) `mkdir -p && cat <<'EOF' > brand-new spec.md` (26 reqs) -> DENIED!
            big_body = "# Billing (Delta)\n\n## ADDED Requirements\n\n" + "\n".join(
                f"### Requirement: [REQ-NEW-{i:03d}] R{i}\nThe system SHALL do {i}.\n\n#### Scenario: s\n- **WHEN** a\n- **THEN** b\n"
                for i in range(1, 27)
            )
            mk_cat = f"mkdir -p specs/changes/brand-new/specs/billing && cat <<'EOF' > specs/changes/brand-new/specs/billing/spec.md\n{big_body}\nEOF"
            _assert_hard_deny(mk_cat, root, "enforce")

            # 4) Carbon P2-1 / Opus P2: symlink loop consistently returns None in `_safe_resolve` on BOTH Py3.9 and Py3.15
            import importlib.util
            spec_g = importlib.util.spec_from_file_location("gc_r7", HOOK)
            gc_r7 = importlib.util.module_from_spec(spec_g)
            assert spec_g and spec_g.loader
            spec_g.loader.exec_module(gc_r7)
            la = root / "loop_a"
            lb = root / "loop_b"
            la.symlink_to(lb)
            lb.symlink_to(la)
            self.assertIsNone(gc_r7._safe_resolve(la))
            # Carbon P2-1: child through symlink loop (`loop_a/foo.py`) also returns None on BOTH Py3.9 and Py3.15
            self.assertIsNone(gc_r7._safe_resolve(la / "foo.py"))

    def test_round8_gitignored_env_archive_specs_rule1_and_tier0_rename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root, layout="specs")
            (root / ".gitignore").write_text(".env\n*.pem\n", encoding="utf-8")
            (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
            (root / "k.pem").write_text("PRIVATE KEY\n", encoding="utf-8")
            (root / "drop.sql").write_text("DROP DATABASE prod;\n", encoding="utf-8")
            (root / "app" / "[id]").mkdir(parents=True)
            (root / "app" / "[id]" / "page.tsx").write_text("export default function Page() { return null; }\n", encoding="utf-8")
            (root / "app" / "[slug]").mkdir(parents=True)
            arch = changes / "archive" / "2026-01-01-old"
            (arch / "specs" / "billing").mkdir(parents=True)
            (arch / "proposal.md").write_text("# Old\n", encoding="utf-8")
            (arch / "tasks.md").write_text("- [x] 1.1 old\n", encoding="utf-8")
            (arch / "specs" / "billing" / "spec.md").write_text("# Old Delta\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "seed r8"], cwd=root, check=True, capture_output=True)
            gdir = Path(tmp) / "gdir"

            def _deny(tool_name: str, tool_input: dict, mode: str = "enforce", cwd_p: Path = root) -> None:
                res = self._run_hook(
                    dict(REAL_CLAUDE_SAMPLE, cwd=str(cwd_p), session_id="s-r8",
                         tool_name=tool_name, tool_input=tool_input),
                    gdir, mode=mode,
                )
                self.assertEqual(res.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"{tool_name} {tool_input} ({mode}) -> {res}")

            # 1) Opus P0-1: gitignored `.env` & `k.pem` MUST still be hard-denied on rm/mv/glob in BOTH enforce & warn!
            for env_cmd in (
                "rm .env",
                "rm .en[v]",
                "rm k.pem",
                "mv .env /tmp/zz_leak",
            ):
                _deny("Bash", {"command": env_cmd}, mode="enforce")
                _deny("Bash", {"command": env_cmd}, mode="warn")

            # 2) Carbon P1-1 / Opus P1-6: archived change containing `specs/<cap>/spec.md` is STILL protected against Write/Edit/rm -rf!
            _deny("Write", {"file_path": str(arch / "tasks.md"), "content": "hacked\n"})
            _deny("Edit", {"file_path": str(arch / "specs" / "billing" / "spec.md"), "old_string": "Old", "new_string": "New"})
            _deny("Bash", {"command": "rm -rf specs/changes/archive/2026-01-01-old"})

            # 3) Opus P1-7 & Opus P2 #2: `cd ~ && rm -rf *`, `H=$HOME; rm -rf $H`, `find ~ -delete`, `psql < drop.sql`, `git clean -fdX` -> ALL DENIED!
            for cat_cmd in (
                "cd ~ && rm -rf *",
                "H=$HOME; rm -rf $H",
                "find ~ -delete",
                "psql < drop.sql",
                "git clean -fdX",
                "git clean -fdx",
            ):
                _deny("Bash", {"command": cat_cmd}, mode="warn")
                _deny("Bash", {"command": cat_cmd}, mode="enforce")

            # 4) Opus P2 #5: Pure single-file rename under Tier 0 (`git mv` / `mv`) ALLOWED!
            for ok_mv in (
                "git mv 'app/[id]/page.tsx' 'app/[slug]/page.tsx'",
                "mv 'app/[id]/page.tsx' 'app/[slug]/page.tsx'",
            ):
                self.assertEqual(
                    self._run_hook(
                        dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-r8-mv",
                             tool_name="Bash", tool_input={"command": ok_mv}),
                        gdir, mode="enforce",
                    ),
                    {},
                    ok_mv,
                )

    def test_round9_rule1_normalizer_env_bootstrap_merge_conflict_heredoc_patch_and_hud(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            gdir = Path(tmp) / "gdir"
            changes = make_managed_repo(root, layout="specs")
            ch = add_change(changes, "feat-r9", decisions="- [x] [DEC-01] Approved")
            (ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n- [ ] 1.1 work [REQ-BILL-001]\n", encoding="utf-8")
            (ch / "handoff.md").write_text("# Handoff\nNext: finish tests\n", encoding="utf-8")
            (root / ".env.example").write_text("API_URL=http://localhost\n", encoding="utf-8")
            (root / "drop.sql").write_text("DROP DATABASE prod;\n", encoding="utf-8")
            (root / "safe.sql").write_text("SELECT 1;\n", encoding="utf-8")
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "seed r9"], cwd=root, check=True, capture_output=True)

            def _ev(tool_name: str, tool_input: dict, mode: str = "enforce", sess: str = "s-r9") -> dict:
                return self._run_hook(
                    dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id=sess, tool_name=tool_name, tool_input=tool_input),
                    gdir, mode=mode,
                )

            # 1) Opus P1-5 & Carbon P1-4: Normalized Rule 1 blocks ALL indirect variants in BOTH enforce & warn!
            for bad_cmd in (
                "cat drop.sql | psql mydb",
                "psql -f drop.sql mydb",
                "psql mydb < drop.sql",
                'echo "DROP TABLE users;" | psql mydb',
                "docker --context default compose down -v",
                'docker compose exec db psql -c "DROP DATABASE prod"',
                "export H=$HOME; rm -rf $H",
                "rm -rf ${HOME:?}",
                "find /tmp ~ -delete",
                "find ~ -exec rm -rf {} +",
                r"find . -name .env -exec rm {} \;",
                "pushd ~ && rm -rf *",
                "B=main; git push -f origin $B",
                "shred -u .env",
                "git add -f .env",
                "python3 -c \"from subprocess import run; run(['rm','-rf','.git'])\"",
                "python3 -c \"import shutil; shutil.rmtree('.git')\"",
                "node -e \"require('child_process').execSync('rm -rf /')\"",
            ):
                for md in ("enforce", "warn"):
                    res = _ev("Bash", {"command": bad_cmd}, mode=md)
                    self.assertEqual(res.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"{md} missed: {bad_cmd}")

            # Negative/safe twins MUST be allowed!
            for ok_cmd in (
                "cat safe.sql | psql mydb",
                "psql -f safe.sql mydb",
                "docker compose down",
                'find /tmp -name "*.tmp" -delete',
                "B=feat/r9; git push -f origin $B",
            ):
                self.assertEqual(_ev("Bash", {"command": ok_cmd}, mode="enforce"), {}, ok_cmd)

            # 2) User-approved OPC rule: `cp .env.example .env[.local]` ALLOWED ONLY when target does NOT exist!
            self.assertEqual(_ev("Bash", {"command": "cp .env.example .env"}), {})
            self.assertEqual(_ev("Bash", {"command": "cp .env.example .env.local"}), {})
            (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
            self.assertEqual(
                _ev("Bash", {"command": "cp .env.example .env"}).get("hookSpecificOutput", {}).get("permissionDecision"),
                "deny",
            )
            # Symlink template MUST still be denied even when target does not exist!
            (root / ".env.sample").symlink_to(root / ".env")
            (root / ".env").unlink()
            self.assertEqual(
                _ev("Bash", {"command": "cp .env.sample .env"}).get("hookSpecificOutput", {}).get("permissionDecision"),
                "deny",
            )

            # 3) Opus P2: `git apply <<'EOF'` extracts targets accurately (denies living spec, allows File Plan file!)
            patch_living = "git apply <<'EOF'\n--- a/specs/auth/spec.md\n+++ b/specs/auth/spec.md\n@@ -1 +1 @@\n-# Auth\n+# Hacked\nEOF"
            self.assertEqual(
                _ev("Bash", {"command": patch_living}).get("hookSpecificOutput", {}).get("permissionDecision"),
                "deny",
            )
            patch_ok = "git apply <<'EOF'\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-a = 1\n+a = 2\nEOF"
            self.assertEqual(_ev("Bash", {"command": patch_ok}), {})

            # 4) OPC SessionStart HUD: emits active change + handoff.md ONCE per session and dedups on 2nd call!
            ss1 = self._run_hook(
                {"hook_event_name": "SessionStart", "session_id": "s-hud-1", "cwd": str(root)},
                gdir, mode="enforce",
            )
            ctx_ss = ss1.get("hookSpecificOutput", {}).get("additionalContext", "")
            self.assertIn("feat-r9", ctx_ss)
            self.assertIn("handoff.md", ctx_ss)
            ss2 = self._run_hook(
                {"hook_event_name": "SessionStart", "session_id": "s-hud-1", "cwd": str(root)},
                gdir, mode="enforce",
            )
            self.assertEqual(ss2, {})

            # 5) Opus P1-1: During active `MERGE_HEAD` conflict, editing conflicted unmerged file is ALLOWED!
            subprocess.run(["git", "checkout", "-b", "conflict-br"], cwd=root, check=True, capture_output=True)
            (root / "src" / "b.py").write_text("b = 222\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/b.py"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "br b"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "checkout", "main"], cwd=root, check=True, capture_output=True)
            (root / "src" / "b.py").write_text("b = 111\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/b.py"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "main b"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "merge", "conflict-br"], cwd=root, check=False, capture_output=True)
            self.assertEqual(_ev("Edit", {"file_path": str(root / "src" / "b.py"), "old_string": "b =", "new_string": "b = 3"}), {})

    def test_normalized_rule1_execution_isolated_home_find_out_of_repo_archive_and_perf(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root)
            (root / "src").mkdir(exist_ok=True)
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "specs" / "auth").mkdir(parents=True, exist_ok=True)
            (root / "specs" / "auth" / "spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in.\n\n"
                "#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            (root / "drop.sql").write_text("DROP DATABASE prod;\n", encoding="utf-8")
            (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
            ch = add_change(changes, "feat-norm", decisions="- [x] [DEC-01] ok")
            (ch / ".openspec.yaml").write_text("created: 2026-01-01\n", encoding="utf-8")
            (ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n- [x] 1.1 done\n", encoding="utf-8")
            subprocess.run(["git", "add", "src", "specs", "drop.sql"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

            gdir = Path(tmp) / "gdir"
            outside = Path(tmp) / "outside"
            outside.mkdir()

            def _ev(tool_name: str, tool_input: dict, *, cwd_p: Path = root, mode: str = "enforce", sid: str = "s-norm") -> dict:
                return self._run_hook(
                    dict(REAL_CLAUDE_SAMPLE, cwd=str(cwd_p), session_id=sid, tool_name=tool_name, tool_input=tool_input),
                    gdir, mode=mode,
                )

            # 1) Normalized Rule 1 vectors across pipes, here-strings, docker exec/run, xargs, env -S, arrays, funcs, f-strings, spawnSync
            for bad_cmd in (
                'echo "rm -rf /" | sh',
                'printf "rm -rf ~\\n" | bash',
                'bash <<< "rm -rf /"',
                'echo "DROP DATABASE prod;" | docker exec -i pg psql -U postgres',
                'docker run --rm alpine sh -c "rm -rf /"',
                "psql -fdrop.sql",
                'find ~ -name ".DS_Store" -o -name "*.py" -delete',
                'env -S "rm -rf /"',
                'G="add -A"; git $G',
                'git add "$PWD"',
                "python3 -c \"open('.env', 'w').write('x')\"",
                "python3 -c \"import subprocess; subprocess.run(args=['git', 'add', '-A'])\"",
                "node -p \"require('fs').writeFileSync('.env', 'X=1')\"",
                "cp .env .env.prod",
                "cp .env /tmp/.env.backup",
            ):
                res = _ev("Bash", {"command": bad_cmd}, mode="warn")
                self.assertEqual(res.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"Rule 1 escaped: {bad_cmd} -> {res}")

            # 2) Benign ephemeral finds (even under isolated HOME in /tmp), sqlite3 :memory:, in-repo .env.backup, living-spec git restore
            for safe_cmd in (
                'find /tmp -name "*.tmp" -delete',
                'find ~ -maxdepth 2 -name ".DS_Store" -delete',
                'sqlite3 :memory: "DROP TABLE t;"',
                "cp .env .env.backup",
                "git restore specs/auth/spec.md",
            ):
                self.assertEqual(_ev("Bash", {"command": safe_cmd}), {}, f"False positive: {safe_cmd}")

            # 3) Out-of-repo `git -C <repo> mv` standard archive move ALLOWED
            (root / "specs" / "changes" / "archive").mkdir(parents=True, exist_ok=True)
            self.assertEqual(
                _ev("Bash", {"command": f"git -C {root} mv specs/changes/feat-norm specs/changes/archive/2026-12-22-feat-norm"}, cwd_p=outside),
                {},
            )

            # 4) 1 MB heredoc finishes well under 1s (linear cap)
            big_cmd = "cat <<'EOF' > /tmp/big_guard_test.txt\n" + ("x" * 1000 + "\n") * 1024 + "EOF\n"
            t0 = time.monotonic()
            self.assertEqual(_ev("Bash", {"command": big_cmd}), {})
            self.assertLess(time.monotonic() - t0, 1.5)

    def test_linear_lexer_large_cmds_find_pipes_codex_and_sql_invariants(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            gdir = Path(td) / "gdir"
            subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
            (root / "specs" / "auth").mkdir(parents=True)
            (root / "specs" / "auth" / "spec.md").write_text("# Auth\n", encoding="utf-8")
            (root / "specs" / "changes" / "feat-lin").mkdir(parents=True)
            (root / "specs" / "changes" / "feat-lin" / ".openspec.yaml").write_text("skip_specs: true\nphase: implementing\n", encoding="utf-8")
            (root / "specs" / "changes" / "feat-lin" / "proposal.md").write_text(
                "# Lin\n\n## Why\n" + ("Linear shell lexer regression fixture. " * 3) + "\n\n## What changes\n- edit a.py\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n",
                encoding="utf-8",
            )
            (root / "specs" / "changes" / "feat-lin" / "tasks.md").write_text(
                "## File Plan\n- [Modify] `src/a.py`\n\n- [ ] 1.1 edit a\n", encoding="utf-8"
            )
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            (root / "wipe.sh").write_text("rm -rf ~\n", encoding="utf-8")
            (root / "wipe.py").write_text("import shutil\nfrom pathlib import Path\nshutil.rmtree(Path.home())\n", encoding="utf-8")
            (root / "wipe.js").write_text("const fs = require('fs'), os = require('os'); fs.rmSync(os.homedir(), {recursive: true});\n", encoding="utf-8")
            (root / "wipe.sql").write_text("TRUNCATE users;\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

            def _ev(tool_name: str, tool_input: dict, mode: str = "enforce") -> dict:
                payload = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-lin", tool_name=tool_name, tool_input=tool_input)
                return self._run_hook(payload, gdir, mode=mode)

            # 1) >128 KB padded Rule 1 payloads MUST still be denied cleanly and in <1s (linear folding, no weakened fast-path)
            pad_comment = "# " + ("p" * 135_000) + "\n"
            for padded_cmd in (
                pad_comment + "rm -rf ~",
                pad_comment + "docker compose down -v",
                pad_comment + "shred .env",
                pad_comment + "cp /tmp/x .env",
                'echo "' + ("A" * 1_000_000) + '" && rm -rf ~',
            ):
                t0 = time.monotonic()
                res = _ev("Bash", {"command": padded_cmd}, mode="warn")
                self.assertLess(time.monotonic() - t0, 1.5, f"Too slow: {padded_cmd[:60]}")
                self.assertEqual(res.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"Padded Rule 1 escaped: {padded_cmd[:60]}")

            # 1MB benign single-line quoted literal & 28KB unclosed quote finish in <1s without backtracking
            for fast_benign in (
                'echo "' + ("A" * 1_000_000) + '"',
                'echo "' + ("A" * 28_000),
            ):
                t0 = time.monotonic()
                self.assertEqual(_ev("Bash", {"command": fast_benign}), {})
                self.assertLess(time.monotonic() - t0, 1.5)

            # 2) `find` -exec ephemeral bypass, multi-root deletion, and secret -name deletion
            for bad_find in (
                'find . -name ".DS_Store" -exec sh -c "git add -A" \\;',
                'find . -name ".env" -delete',
                'find . -name ".env*" -delete',
                'find /tmp ~ -delete',
            ):
                res = _ev("Bash", {"command": bad_find}, mode="warn")
                self.assertEqual(res.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"find Rule 1 escaped: {bad_find}")
            self.assertEqual(
                _ev("Bash", {"command": "find /tmp src -delete"}).get("hookSpecificOutput", {}).get("permissionDecision"),
                "deny",
                "find /tmp src -delete must not drop 2nd root",
            )

            # 3) Pipe stdin from cat heredoc/here-string into psql/sh + SQL comment/literal sanitization + TRUNCATE + sqlite .read
            for bad_pipe_sql in (
                "cat <<'SQL' | psql app\nDROP TABLE users;\nSQL",
                "cat <<'EOF' | sh\nrm -rf ~\nEOF",
                "psql app -c 'TRUNCATE users'",
                'sqlite3 app.db ".read wipe.sql"',
            ):
                res = _ev("Bash", {"command": bad_pipe_sql}, mode="warn")
                self.assertEqual(res.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"pipe/sql escaped: {bad_pipe_sql}")
            self.assertEqual(_ev("Bash", {"command": "psql app -c \"SELECT 'DROP TABLE users' -- TRUNCATE users\""}), {})

            # 4) git switch/restore, id_ecdsa, SQL flags/dialects, and env -S
            (root / "src" / "a.py").write_text("a = dirty\n", encoding="utf-8")
            for bad_misc in (
                "git switch -f main",
                "git restore '*'",
                "echo secret > id_ecdsa",
                "env -S'rm -rf ~'",
                "psql --host=localhost -c \"DROP TABLE users\"",
                "psql --command=\"DROP TABLE users\"",
                "psql -c\"DROP TABLE users\"",
                "mongosh --eval \"db.dropDatabase()\"",
                "mysql --user=root -e \"TRUNCATE users\"",
                "clickhouse-client --query=\"DROP DATABASE prod\"",
                "cockroach sql --insecure -e \"DROP TABLE orders\"",
                "docker compose exec db psql --username=pg -c \"DROP TABLE users\"",
                "find . -name \"*.env\" -delete",
                "find . -name \"*id_rsa*\" -delete",
                "find . -name .env | xargs rm",
                "git push -f origin 'refs/heads/*:refs/heads/*'",
                "git push --force --all origin",
                "git push -f --branches",
                'rm -rf "$(pwd)"',
                "rm -rf `pwd`",
            ):
                res = _ev("Bash", {"command": bad_misc}, mode="warn")
                self.assertEqual(res.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"Rule 1 escaped: {bad_misc}")

            # 5) Lossless side-table unfolding for >2KB SQL/script literals + large double-quoted command substitutions & >512KB `-c` payloads (<1.5s)
            long_sql = "SELECT 1; " * 250 + "DROP TABLE users"
            long_sh = "true; " * 400 + "rm -rf ~"
            for big_bad in (
                f'psql --command "{long_sql}"',
                f'psql --command="{long_sql}"',
                f'mysql --execute="{long_sql}"',
                f"clickhouse-client --query='{long_sql}'",
                f'sqlite3 app.db "{long_sql}"',
                f'echo "{long_sql}" | psql',
                f'echo "{long_sh}" | sh',
                f"printf '{long_sh}' | bash",
                f"bash <<< '{long_sh}'",
                'echo "' + ("A" * 1_000_000) + ' $(rm -rf ~)"',
                'bash -c "echo ' + ("A" * 600_000) + '; rm -rf ~"',
                'python3 -c "x=\'' + ("A" * 600_000) + '\'; open(\'.env\', \'w\').write(\'x\')"',
            ):
                t0 = time.monotonic()
                res = _ev("Bash", {"command": big_bad}, mode="warn")
                self.assertLess(time.monotonic() - t0, 4.0, f"Too slow: {big_bad[:60]}")
                self.assertEqual(res.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"Large payload escaped: {big_bad[:60]}")

            # O(N) scaling on many short quotes (200KB finishes well under 5s even under load)
            many_short_q = "echo " + "'a' \"b\" " * 25_000
            t0 = time.monotonic()
            self.assertEqual(_ev("Bash", {"command": many_short_q}), {})
            self.assertLess(time.monotonic() - t0, 5.0)

            t0 = time.monotonic()
            self.assertEqual(_ev("Bash", {"command": 'echo "' + ("A" * 1_000_000) + ' $(date)"'}), {})
            self.assertLess(time.monotonic() - t0, 4.0)

            # 6) Benign CLI long-option SQL string literal, `git rm --cached .env`, `git clean -fd build`, wildcard feature push, and `git -C <dirty_repo> reset --hard`
            (root / "build").mkdir(exist_ok=True)
            (root / "build" / "out.o").write_text("obj\n", encoding="utf-8")
            for safe_cmd in (
                "psql --host=localhost -c \"SELECT 'DROP TABLE users' -- TRUNCATE users\"",
                "git rm --cached .env",
                "git clean -fd build",
                "git push -f origin 'refs/heads/feat/*:refs/heads/feat/*'",
            ):
                self.assertEqual(_ev("Bash", {"command": safe_cmd}), {}, f"False positive: {safe_cmd}")

            clean_repo = Path(td) / "clean_repo"
            clean_repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=clean_repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=clean_repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=clean_repo, check=True, capture_output=True)
            (clean_repo / "README.md").write_text("clean\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=clean_repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "clean"], cwd=clean_repo, check=True, capture_output=True)
            p_git_c = dict(
                REAL_CLAUDE_SAMPLE, cwd=str(clean_repo), session_id="s-clean",
                tool_name="Bash", tool_input={"command": f"git -C {root} reset --hard"},
            )
            self.assertEqual(
                self._run_hook(p_git_c, gdir, mode="warn").get("hookSpecificOutput", {}).get("permissionDecision"),
                "deny",
                "git -C <dirty_repo> reset --hard from clean repo must be denied",
            )

            # 7) Nested $(echo '"')/backtick quotes, >2KB $VAR expansion, recursive folded side-table,
            #    800KB backslash O(N), printf multi-arg, find|xargs rm, find -exec sh -c, ssh, git push @,
            #    git rev-parse toplevel, >512KB psql -f, and SQL dialect escaping/quoted identifiers.
            long_q = "SELECT 1; " * 210
            (root / "big_sql.sql").write_text(("SELECT 1;\n" * 120_000) + "DROP TABLE users;\n", encoding="utf-8")
            (root / "attach_wipe.sql").write_text("ATTACH 'a.db' AS a; DROP TABLE a.users;\n", encoding="utf-8")
            for nested_bad in (
                'echo "$(echo \'"\')' + ("A" * 2100) + '" >/dev/null && rm -rf ~',
                'echo "`echo \'"\'`' + ("A" * 2100) + '" >/dev/null && git push --force origin main',
                'echo "$(echo \'"\')" >/dev/null && rm -rf ~',
                'Q="DROP TABLE users"; psql -c "/* ' + ("x" * 2200) + ' */ $Q"',
                'C="rm -rf ~"; bash -c "# ' + ("x" * 2200) + '\n$C"',
                f'x=$(psql -c "{long_q}DROP TABLE users")',
                'x="$(rm -rf ~)"',
                f'docker exec db psql -c "{long_q}DROP TABLE users"',
                'x=$(python3 -c "pad=\'' + ("x" * 2200) + '\'; import shutil; shutil.rmtree(\'/\')")',
                'printf "%s\\n" "echo ok" "rm -rf ~" | bash',
                'printf "%s\\n" "SELECT 1;" "DROP TABLE users;" | psql mydb',
                "find ~ -type f | xargs rm -f",
                "find ~ | xargs rm",
                "find .git -type f | xargs rm -f",
                'find ~ -exec sh -c \'rm -rf "$1"\' _ {} \\;',
                "git push -f origin @",
                'rm -rf "$(git rev-parse --show-toplevel)"',
                "psql -f big_sql.sql",
                "psql -c \"SELECT 'C:\\\\'; DROP TABLE users;\"",
                'psql -c \'DROP TABLE "users"\'',
                "git commit -m \"$(cat <<'EOF'\nfix: don't crash\nEOF\n)\" && git push -f origin main",
                "git commit -m \"$(cat <<'EOF'\nfix: don't crash\nEOF\n)\" && rm -rf ~",
                'echo "`echo \\"\\\\\\"\\"`" && rm -rf ~',
                'echo "`echo \\"\'\\"`" && rm -rf ~',
                'echo "`echo \\"\\`rm -rf ~\\`\\"`"',
                "echo \"$(cat <<EOF\n'unclosed\nEOF\n)\" && rm -rf ~",
                "echo \"$(# don't\ntrue)\" && rm -rf ~",
                "echo \"$($'don\\'t')\" && rm -rf ~",
                "psql -c '-- comment\nDROP TABLE users;'",
                r"psql -c $'-- comment\nDROP TABLE users;'",
                'psql -c "SELECT $$don\'t$$; DROP TABLE users;"',
                'mysql -e "/*!50000 DROP TABLE users */"',
                "mysql -e 'SELECT 1 # note\nDROP TABLE users'",
                r"mysql -e $'SELECT 1 # note\nDROP TABLE users'",
                "echo X > $'.env'",
                r"echo X > $'foo\'bar/.env'",
                r'echo X > "dir_\"q/.env"',
                r"echo X > $'foo\'\"bar/.env'",
                "bash <<< $'rm -rf /'",
                "python3 <<< $'import os; os.unlink(\".env\")'",
                "cat <<\\EOF > /tmp/msg.txt\ndon't crash\nEOF\ngit push -f origin main",
                "cat <<'E'OF > /tmp/msg.txt\ndon't\nEOF\ngit push -f origin main",
                "cat <<'EOF!' > /tmp/msg.txt\ndon't\nEOF!\nrm -rf ~",
                "cat <<'END MARK' > /tmp/msg.txt\ndon't\nEND MARK\nrm -rf ~",
                "duckdb a.db 'DROP TABLE users'",
                "duckdb :memory: \"ATTACH 'a.db' AS a; DROP TABLE a.users\"",
                "psql -c 'DO $$ BEGIN DROP TABLE users; END $$'",
                'clickhouse local -q "DROP TABLE events"',
                'clickhouse --host 127.0.0.1 client --query "DROP DATABASE prod"',
                'clickhouse client --query "DROP DATABASE prod"',
                "python3 -c \"import os; os.unlink('.env')\"",
                "python3 -c \"from os import unlink; unlink('.env')\"",
                "python3 -c \"import os; os.rmdir('.git')\"",
                f'M="{long_q}DROP TABLE users"; psql -c "$M"',
                "git push --force-w origin main",
                "git push -f origin :",
                'R=$(git rev-parse --show-toplevel); rm -rf "$R"',
                'echo x > "$PWD"/.env',
                r"echo x > my\ dir/.env",
                'D=.; psql < "$D"/wipe.sql',
                'psql < "$PWD"/wipe.sql',
                "cat <<$'EOF' > /tmp/msg.txt\ndon't\nEOF\nrm -rf ~",
                "psql -c \"DO LANGUAGE 'plpgsql' $$ BEGIN DROP TABLE users; END $$\"",
                'psql -c "DO $$ BEGIN EXECUTE $q$ DROP TABLE users $q$; END $$"',
                "psql -c \"DO $$ BEGIN EXECUTE 'DROP TABLE users'; END $$\"",
                "duckdb :memory: < attach_wipe.sql",
                "sqlite3 :memory: \"ATTACH DATABASE 'a.db' AS a; DROP TABLE a.users;\"",
                'clickhouse-local -q "DROP TABLE events"',
                'X=1>".env"',
                "echo x > $(pwd)/.env",
                "psql < $(pwd)/wipe.sql",
                "echo x >& .env",
                "psql -c \"DO $$ BEGIN EXECUTE format('DROP TABLE %I', 'users'); END $$\"",
                "psql -c \"DO $$ BEGIN EXECUTE E'DROP TABLE users'; END $$\"",
                "psql -c \"DO $$ BEGIN EXECUTE ('DROP TABLE users'); END $$\"",
                'X=>".env"',
                "echo x > `git rev-parse --show-toplevel`/.env",
                "echo x > $(dirname $(pwd)/x)/.env",
                "psql -c \"DO $$ BEGIN EXECUTE 'DROP ' || 'TABLE users'; END $$\"",
                "echo pwn->.env",
                "F=.env; echo pwn >&$F",
                "F=.env; echo pwn >& $F",
            ):
                res = _ev("Bash", {"command": nested_bad}, mode="warn")
                self.assertEqual(res.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"Rule 1 escaped: {nested_bad[:70]}")

            # 800KB escaped-backslash double quote finishes well under 1s (O(N)) and still catches trailing rm
            t0 = time.monotonic()
            res_bs = _ev("Bash", {"command": 'echo "' + ("\\n" * 400_000) + '" && rm -rf ~'}, mode="warn")
            self.assertLess(time.monotonic() - t0, 1.5)
            self.assertEqual(res_bs.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

            # Dialect-aware benign SQL, ssh, PR-body heredoc, 1MB dense subst/var perf, and ephemeral find|xargs stay allowed
            for safe_extra in (
                'psql -c \'SELECT "drop table" FROM t\'',
                "psql -c \"SELECT E'don\\\\'t DROP TABLE users';\"",
                "mysql -e \"SELECT 'don\\\\'t DROP TABLE users';\"",
                'psql -c "SELECT $$DROP TABLE users$$;"',
                'mysql -e "SELECT 1 # DROP TABLE users"',
                "gh pr create --body \"$(cat <<'EOF'\nWe don't allow `git reset --hard` or `rm -rf ~` here.\nEOF\n)\"",
                "cat <<\\EOF > /tmp/doc.txt\nNever run:\nrm -rf /\nEOF",
                "rm .env.backup",
                'duckdb :memory: "DROP TABLE t;"',
                'echo "$(cat <<< "don\'t")"',
                'find . -name "*.pyc" | xargs rm -f',
                'ssh host "ls -la /tmp"',
                'pytest > "$OUT_DIR"/pytest.log',
                'duckdb :memory: "CREATE TABLE attachments (id INT); DROP TABLE attachments;"',
                'command -v pytest',
                'D=src; echo hi > "$D"/a.py',
                "git add -u src",
                "echo hi 2>&1",
                "psql -c \"SELECT 'EXECUTE DROP TABLE users'\"",
                "V=`python3 -V 2>&1`; echo $V",
                "ls >&$FD",
                "ls >&${FD}",
                "FD=2; ls >&$FD",
                'node -e "const f = x => x; console.log(f(1))"',
                'python3 -c "def f(x) -> int: return x"',
            ):
                self.assertEqual(_ev("Bash", {"command": safe_extra}), {}, f"False positive: {safe_extra}")
            self.assertEqual(
                _ev("Bash", {"command": 'D=src; echo hi > "$D"/b.py'}).get("hookSpecificOutput", {}).get("permissionDecision"),
                "deny",
                "Compound redirect to undeclared src/b.py must be denied",
            )
            # 4GB sparse untracked file must never time out Rule 1 or Guard baseline init (<1.5s)
            big_bin = root / "weights.bin"
            with big_bin.open("wb") as bfh:
                bfh.truncate(4 * 1024 * 1024 * 1024)
            try:
                t0_b1 = time.monotonic()
                res_b1 = _ev("Bash", {"command": "git add -A"}, mode="warn")
                self.assertLess(time.monotonic() - t0_b1, 1.5, "Rule 1 blocked/slow on 4GB untracked file!")
                self.assertEqual(res_b1.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
                t0_b2 = time.monotonic()
                p_b2 = dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-4gb", tool_name="Bash", tool_input={"command": "git status"})
                self.assertEqual(self._run_hook(p_b2, gdir), {})
                self.assertLess(time.monotonic() - t0_b2, 1.5, "Guard baseline snapshot slow on 4GB untracked file!")
            finally:
                big_bin.unlink(missing_ok=True)

            for dense_big in (
                'echo "' + ("$(date) " * 120_000) + '"',
                'echo "' + ("$A " * 300_000) + '"',
            ):
                t0 = time.monotonic()
                self.assertEqual(_ev("Bash", {"command": dense_big}), {})
                self.assertLess(time.monotonic() - t0, 1.5)

            # Active cherry-pick / revert / squash conflicts allow Write on unmerged files
            subprocess.run(["git", "checkout", "-q", "-b", "cp-br"], cwd=root, check=True, capture_output=True)
            (root / "src" / "b.py").write_text("b = other\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "other b"], cwd=root, check=True, capture_output=True)
            cp_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
            subprocess.run(["git", "checkout", "-q", "main"], cwd=root, check=True, capture_output=True)
            (root / "src" / "b.py").write_text("b = main\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "main b"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "cherry-pick", cp_sha], cwd=root, capture_output=True)
            self.assertEqual(_ev("Write", {"file_path": str(root / "src/b.py"), "content": "b = resolved\n"}), {})
            subprocess.run(["git", "cherry-pick", "--abort"], cwd=root, capture_output=True)

    def test_quoted_new_dynamic_bracket_routes_and_dynamic_fd_redirect_defense(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            changes = make_managed_repo(root)
            (root / "src").mkdir(exist_ok=True)
            (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
            (root / "specs" / "auth").mkdir(parents=True, exist_ok=True)
            (root / "specs" / "auth" / "spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in.\n\n"
                "#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            ch = add_change(changes, "feat-dyn-route", decisions="- [x] [DEC-01] ok")
            (ch / "tasks.md").write_text(
                "## File Plan\n"
                "- [Create] `app/[new]/page.tsx`\n"
                "- [Modify] `src/a.py`\n\n"
                "- [ ] 1.1 create route [REQ-BILL-001]\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "src", "specs"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True, capture_output=True)
            gdir = Path(tmp) / "gdir"

            def _ev(tool_name: str, tool_input: dict, *, mode: str = "enforce") -> dict:
                return self._run_hook(
                    dict(REAL_CLAUDE_SAMPLE, cwd=str(root), session_id="s-dyn-route", tool_name=tool_name, tool_input=tool_input),
                    gdir, mode=mode,
                )

            # Quoted/escaped creation of a brand-new dynamic route folder (`app/[new]` does not exist yet) -> ALLOWED
            for ok_cmd in (
                "cat > 'app/[new]/page.tsx' <<'EOF'\nexport default function Page() { return null; }\nEOF",
                'cat > "app/[new]/page.tsx" <<\'EOF\'\nexport default function Page() { return null; }\nEOF',
                "touch 'app/[new]/page.tsx'",
                r"touch app/\[new\]/page.tsx",
                "cp src/a.py 'app/[new]/page.tsx'",
                "mkdir -p 'app/[new]' && cat > 'app/[new]/page.tsx' <<'EOF'\nexport default function Page() { return null; }\nEOF",
                "git checkout -- 'app/[new]/page.tsx'",
                "F='app/[new]/page.tsx'; touch \"$F\"",
            ):
                self.assertEqual(_ev("Bash", {"command": ok_cmd}), {}, f"False deny on quoted route: {ok_cmd}")

            # Undeclared quoted dynamic route MUST still be denied by File Plan
            for undecl_cmd in (
                "cat > 'app/[other]/page.tsx' <<'EOF'\nexport default function Page() { return null; }\nEOF",
                "touch 'app/[other]/page.tsx'",
                "cp src/a.py 'app/[other]/page.tsx'",
            ):
                self.assertEqual(
                    _ev("Bash", {"command": undecl_cmd}).get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    f"Undeclared route escaped: {undecl_cmd}",
                )

            # Unquoted bracket globs and literal var bracket globs MUST be denied
            for bad_cmd in (
                "rm .en[v]",
                "echo X > .en[v]",
                'echo X > "$PWD"/.en[v]',
                "sed -i '' s/1/2/ src/[ab].py",
                "F='.en[v]'; rm $F",
            ):
                self.assertEqual(
                    _ev("Bash", {"command": bad_cmd}).get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    f"Adversarial bracket glob escaped: {bad_cmd}",
                )

            # Timestamped /tmp log capture variables & `cd` into quoted dynamic route directories
            (root / "app" / "[id]").mkdir(parents=True, exist_ok=True)
            (ch / "tasks.md").write_text(
                "## File Plan\n"
                "- [Create] `app/[new]/page.tsx`\n"
                "- [Create] `app/[id]/page.tsx`\n"
                "- [Modify] `src/a.py`\n\n"
                "- [ ] 1.1 create routes [REQ-BILL-001]\n",
                encoding="utf-8",
            )
            for ok_ergo in (
                'LOG="/tmp/t-$(date +%s).log"; npm test > "$LOG" 2>&1',
                'LOG=/tmp/t-$(date +%s).log; npm test > "$LOG" 2>&1',
                'DIR=/tmp/run-$(date +%s) LOG="$DIR/out.log"; npm test > "$LOG" 2>&1',
                'LOG=/tmp/$(basename $PWD).log; npm test > "$LOG" 2>&1',
                'LOG="/tmp/run-$(uuidgen).log"; pytest > "$LOG" 2>&1',
                'LOG="/tmp/t-$(git rev-parse --short HEAD).log"; pytest > "$LOG"',
                'LOG="/tmp/t-$(git rev-parse --abbrev-ref HEAD).log"; pytest > "$LOG"',
                'LOG="/tmp/$(git branch --show-current).log"; pytest > "$LOG"',
                'LOG="/tmp/$(git branch --show-current | tr / -).log"; pytest > "$LOG"',
                'LOG="/tmp/t-$(date +%Y%m%d.%H%M%S).log"; npm test > "$LOG" 2>&1',
                'LOG="/tmp/t-$(date "+%Y-%m-%d %H").log"; pytest > "$LOG"',
                'LOG="results-$(date +%Y%m%d).log"; pytest > "$LOG"',
                "cd 'app/[id]' && echo x > page.tsx",
                "mkdir -p 'app/[new]' && cd 'app/[new]' && echo x > page.tsx",
                'cd "$(git rev-parse --show-toplevel)" && echo x > src/a.py',
                "cd $(git rev-parse --show-toplevel)/src && echo x > a.py",
            ):
                self.assertEqual(_ev("Bash", {"command": ok_ergo}), {}, f"False deny on daily ergonomics: {ok_ergo}")
            (root / "app" / "i").mkdir(parents=True, exist_ok=True)
            (root / "app" / "i" / "page.tsx").write_text("out-of-scope\n", encoding="utf-8")
            for bad_ergo in (
                "cd 'app/[other]' && echo x > page.tsx",
                "cd app/[id] && echo x > page.tsx",
                "cd app/[ab] && echo x > page.tsx",
                "cd $(git rev-parse --show-toplevel)/src && echo x > b.py",
                'git add "$(pwd)"',
                'git add -- "$(git rev-parse --show-toplevel)"',
            ):
                self.assertEqual(
                    _ev("Bash", {"command": bad_ergo}).get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    f"Undeclared/bulk write escaped: {bad_ergo}",
                )
            # Bulk staging via $(pwd) / $(git rev-parse --show-toplevel),
            # and >32KB double-quoted backslash-newline continuations stay denied even in warn mode
            big_cont_cmd = 'python3 -c "x = 1;\\\nimport os; os.remove(\'.env\')" ' + ('"$A" ' * 11_000)
            for warn_bad in (
                'git add "$(pwd)"',
                'git add -- "$(git rev-parse --show-toplevel)"',
                big_cont_cmd,
                "npm test && \\\n  git add -A",
                "npm test && \\\n  rm -rf ~",
                "npm test && \\\n  git push --force origin main",
                "npm test && \\\n  docker compose down -v",
                'npm test && \\\n  psql -c "DROP TABLE users"',
                "echo x > \\\n .env",
                'echo x > ".e\\\nnv"',
            ):
                self.assertEqual(
                    _ev("Bash", {"command": warn_bad}, mode="warn").get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    f"Rule 1 warn-mode escaped: {warn_bad[:80]}",
                )

            # 200KB nested `{ ` and unspaced `{` must remain O(N) well under 1.5s
            import time
            t0_br = time.monotonic()
            _ev("Bash", {"command": ("{ " * 100_000) + "echo hi"}, mode="warn")
            _ev("Bash", {"command": ("{" * 100_000) + "echo hi"}, mode="warn")
            self.assertLess(time.monotonic() - t0_br, 1.5, "Nested brace lexing regressed to quadratic!")

            # Slim v2 regressions: comment/cmdsubst/pre-heredoc continuations, sequential Python/Node DFS,
            # JS block comments & regex literals, Codex shorthand/reassignment/template interpolation,
            # Python tuple unpacking & loop/if secret tracking, and multi-stage /tmp metadata pipes
            for ok_v2 in (
                "cat <<'EOF' > /tmp/fx.json \\\n&& pytest -q\n{\"a\":1}\nEOF",
                'echo "$(echo \'a\\\nb\')"',
                "python3 -c \"p = '/tmp/a'; open(p, 'w').write('x'); p = 'src/b.py'; open(p, 'r').read()\"",
                "python3 -c \"open('/tmp/a', 'w').write('x'); import os; os.chdir('/tmp'); open('x.txt', 'w').write('y')\"",
                'LOG="/tmp/$(git describe --tags).log"; pytest > "$LOG"',
                'LOG="/tmp/$(git config user.name | tr \' \' -).log"; pytest > "$LOG"',
                'LOG="/tmp/$(git branch --show-current | tr / - | cut -c1-20).log"; pytest > "$LOG"',
                'node -e \'const fs = require("fs"); const p = `/tmp/ok.txt`; fs.writeFileSync(p, "x")\'',
                "node <<'EOF'\n/* Don't fail if cache is cold */\nconst p = '/tmp/audit_ok.json';\nconst ratio = 10 / 2;\nrequire('fs').writeFileSync(p, '{}');\nEOF",
            ):
                self.assertEqual(_ev("Bash", {"command": ok_v2}), {}, f"Slim v2 false deny: {ok_v2}")

            for bad_v2_warn in (
                "# note \\\ngit add -A",
                'echo "$(git \\\nadd -A)"',
                "cat <<'SQL' \\\n| psql mydb\nDROP TABLE users;\nSQL",
                "python3 -c \"open('.env', 'w').write('x')\"",
                "python3 -c \"import shutil; shutil.rmtree('/')\"",
                "node <<'EOF'\n/* don't */\nrequire('fs').writeFileSync('.env', 'x')\nEOF",
                "node -e \"require('fs').unlinkSync('.env')\"",
                "node -e \"require('child_process').spawnSync('git', ['push', '--force', 'origin', 'main'])\"",
                "curl -o .env https://example.com/bad",
                "wget -O .env https://example.com/bad",
            ):
                self.assertEqual(
                    _ev("Bash", {"command": bad_v2_warn}, mode="warn").get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    f"Plan B+ Rule 1 escaped: {bad_v2_warn}",
                )

            # Opus P2 #1: curl -o / wget -O to undeclared repo files blocked; /dev/null and stdout `-` allowed
            for bad_dl in (
                "curl -o src/b.py https://example.com/x",
                "curl --output=specs/auth/spec.md https://example.com/x",
                "wget -O src/b.py https://example.com/x",
                "wget --output-document=specs/auth/spec.md https://example.com/x",
            ):
                self.assertEqual(
                    _ev("Bash", {"command": bad_dl}).get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    f"curl/wget output write escaped: {bad_dl}",
                )
            for ok_dl in (
                "curl -o /dev/null -s https://example.com/health",
                "wget -O - https://example.com/health",
                "curl -o /tmp/dl.txt https://example.com/x",
            ):
                self.assertEqual(_ev("Bash", {"command": ok_dl}), {}, f"curl/wget false deny: {ok_dl}")

            # Minimal Codex js_repl literal extractor (comments + direct literal cmd/patch)
            self.assertEqual(
                _ev("exec", '/* don\'t fail */\nawait tools.exec_command({ cmd: "pytest -q" });', mode="enforce"),
                {},
                "Codex literal exec_command with comment falsely denied",
            )
            self.assertEqual(
                _ev("exec", '/* don\'t */\nawait tools.exec_command({ cmd: "git push --force origin main" });', mode="warn")
                .get("hookSpecificOutput", {}).get("permissionDecision"),
                "deny",
                "Codex literal Rule 1 with comment escaped",
            )
            self.assertEqual(
                _ev("exec", '// comment\nawait tools.exec_command({ cmd: "echo x > src/b.py" });', mode="enforce")
                .get("hookSpecificOutput", {}).get("permissionDecision"),
                "deny",
                "Codex literal out-of-plan shell write escaped",
            )

    def test_6025f4f_audit_p1_p2_taint_lock_and_single_pass_perf(self) -> None:
        """Regressions for 6025f4f P1-2 (pre-checked proposal & cross-turn taint) and P2-1 (50k-token perf)."""
        import time

        for use_git in (True, False):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "repo"
                root.mkdir()
                changes = make_managed_repo(root)
                (root / "src").mkdir(exist_ok=True)
                (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
                if use_git:
                    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
                    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True)
                    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
                    subprocess.run(["git", "add", "."], cwd=root, check=True)
                    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
                gdir = Path(tmp) / "guard"
                sid = f"taint-{'git' if use_git else 'nogit'}"

                def _ev(tname: str, tinp: dict, turn_id: str) -> dict:
                    return self._run_hook(
                        {
                            "hook_event_name": "PreToolUse",
                            "session_id": sid,
                            "turn_id": turn_id,
                            "cwd": str(root),
                            "tool_name": tname,
                            "tool_input": tinp,
                        },
                        gdir,
                    )

                # Turn 1: opaque script creates a brand-new proposal.md with pre-checked `- [x] [DEC-01]`
                self.assertEqual(_ev("Bash", {"command": "python3 -c 'pass'"}, "t1"), {})
                add_change(changes, "sneak", decisions="- [x] [DEC-01] Pre-checked")
                # Turn 1 code edit DENIED and taints DEC-01
                res_t1 = _ev("Edit", {"file_path": str(root / "src" / "a.py"), "old_string": "1", "new_string": "2"}, "t1")
                self.assertEqual(res_t1.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
                # Turn 2 (new turn_id!) MUST STAY DENIED while tainted proposal remains checked!
                res_t2 = _ev("Edit", {"file_path": str(root / "src" / "a.py"), "old_string": "1", "new_string": "2"}, "t2")
                self.assertEqual(res_t2.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
                self.assertIn("tainted" if False else "earlier turn", res_t2.get("hookSpecificOutput", {}).get("permissionDecisionReason", ""))
                # Restoring proposal.md to `- [ ] [DEC-01]` is ALLOWED (no deadlock)
                prop = changes / "sneak" / "proposal.md"
                self.assertEqual(
                    _ev("Write", {"file_path": str(prop), "content": VALID_PROPOSAL.format(decisions="- [ ] [DEC-01] Pre-checked")}, "t2"),
                    {},
                )
                prop.write_text(VALID_PROPOSAL.format(decisions="- [ ] [DEC-01] Pre-checked"), encoding="utf-8")
                # Still denied in Turn 2 because DEC-01 is now open/unchecked
                self.assertEqual(
                    _ev("Edit", {"file_path": str(root / "src" / "a.py"), "old_string": "1", "new_string": "2"}, "t2")
                    .get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                )
                # Turn 3: human approves preexisting open DEC-01 (even appending a note) -> UNLOCKS!
                prop.write_text(VALID_PROPOSAL.format(decisions="- [x] [DEC-01] Pre-checked — approved"), encoding="utf-8")
                self.assertEqual(
                    _ev("Edit", {"file_path": str(root / "src" / "a.py"), "old_string": "1", "new_string": "2"}, "t3"),
                    {},
                )
                # Turn 4: inventing a brand-new pre-checked `- [x] [DEC-02]` on an existing approved proposal -> DENIED & tainted!
                self.assertEqual(_ev("Bash", {"command": "python3 -c 'pass'"}, "t4"), {})
                prop.write_text(
                    VALID_PROPOSAL.format(decisions="- [x] [DEC-01] Pre-checked — approved\n- [x] [DEC-02] Invented"),
                    encoding="utf-8",
                )
                self.assertEqual(
                    _ev("Edit", {"file_path": str(root / "src" / "a.py"), "old_string": "1", "new_string": "2"}, "t4")
                    .get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                )
                self.assertEqual(
                    _ev("Edit", {"file_path": str(root / "src" / "a.py"), "old_string": "1", "new_string": "2"}, "t5")
                    .get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                )
                # Carbon P2-1: Same-turn opaque deletion of newly added `[DEC-03]` persists cross-turn taint until restored
                prop.write_text(VALID_PROPOSAL.format(decisions="- [x] [DEC-01] Pre-checked — approved"), encoding="utf-8")
                self.assertEqual(
                    _ev("Write", {"file_path": str(prop), "content": VALID_PROPOSAL.format(decisions="- [x] [DEC-01] ok\n- [ ] [DEC-03] New")}, "t6"),
                    {},
                )
                prop.write_text(VALID_PROPOSAL.format(decisions="- [x] [DEC-01] ok\n- [ ] [DEC-03] New"), encoding="utf-8")
                self.assertEqual(_ev("Bash", {"command": "python3 -c 'pass'"}, "t6"), {})
                prop.write_text(VALID_PROPOSAL.format(decisions="- [x] [DEC-01] ok"), encoding="utf-8")
                self.assertEqual(
                    _ev("Edit", {"file_path": str(root / "src" / "a.py"), "old_string": "1", "new_string": "2"}, "t6")
                    .get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                )
                # Turn 7 MUST STAY DENIED while deleted DEC-03 is missing!
                self.assertEqual(
                    _ev("Edit", {"file_path": str(root / "src" / "a.py"), "old_string": "1", "new_string": "2"}, "t7")
                    .get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                )
                # Restoring `- [ ] [DEC-03]` clears the deletion taint; Turn 8 human approval unlocks!
                self.assertEqual(
                    _ev("Write", {"file_path": str(prop), "content": VALID_PROPOSAL.format(decisions="- [x] [DEC-01] ok\n- [ ] [DEC-03] New")}, "t7"),
                    {},
                )
                prop.write_text(VALID_PROPOSAL.format(decisions="- [x] [DEC-01] ok\n- [ ] [DEC-03] New"), encoding="utf-8")
                self.assertEqual(
                    _ev("Edit", {"file_path": str(root / "src" / "a.py"), "old_string": "1", "new_string": "2"}, "t7")
                    .get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                )
                prop.write_text(VALID_PROPOSAL.format(decisions="- [x] [DEC-01] ok\n- [x] [DEC-03] New — approved"), encoding="utf-8")
                self.assertEqual(
                    _ev("Edit", {"file_path": str(root / "src" / "a.py"), "old_string": "1", "new_string": "2"}, "t8"),
                    {},
                )
                # Carbon P2-2: interrupted restore (no Stop) followed by human IDE sign-off unlocks Turn 10!
                self.assertEqual(
                    _ev("Write", {"file_path": str(prop), "content": VALID_PROPOSAL.format(decisions="- [x] [DEC-01] ok\n- [ ] [DEC-04] New")}, "t9"),
                    {},
                )
                prop.write_text(VALID_PROPOSAL.format(decisions="- [x] [DEC-01] ok\n- [ ] [DEC-04] New"), encoding="utf-8")
                self.assertEqual(_ev("Bash", {"command": "python3 -c 'pass'"}, "t9"), {})
                prop.write_text(VALID_PROPOSAL.format(decisions="- [x] [DEC-01] ok"), encoding="utf-8")
                self.assertEqual(
                    _ev("Edit", {"file_path": str(root / "src" / "a.py"), "old_string": "1", "new_string": "2"}, "t9")
                    .get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                )
                # Turn 10 writes `- [ ] [DEC-04]`, then gets interrupted (no Stop); human checks `[x]` in IDE -> Turn 11 ALLOW!
                self.assertEqual(
                    _ev("Write", {"file_path": str(prop), "content": VALID_PROPOSAL.format(decisions="- [x] [DEC-01] ok\n- [ ] [DEC-04] New")}, "t10"),
                    {},
                )
                prop.write_text(VALID_PROPOSAL.format(decisions="- [x] [DEC-01] ok\n- [x] [DEC-04] New — approved"), encoding="utf-8")
                self.assertEqual(
                    _ev("Edit", {"file_path": str(root / "src" / "a.py"), "old_string": "1", "new_string": "2"}, "t11"),
                    {},
                )

        # P2-1: 50,000-token command stays fast (<1.0s) AND `env -C` wrapper detection stays intact
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            (root / "sub").mkdir(parents=True)
            (root / "sub" / ".env").write_text("SECRET=1\n", encoding="utf-8")
            gdir = Path(tmp) / "guard"
            cmd_50k = "echo " + " ".join(["'a'"] * 50_000)
            t0 = time.monotonic()
            res_50k = self._run_hook(
                {"hook_event_name": "PreToolUse", "session_id": "perf50k", "cwd": str(root), "tool_name": "Bash", "tool_input": {"command": cmd_50k}},
                gdir,
            )
            self.assertEqual(res_50k, {})
            self.assertLess(time.monotonic() - t0, 1.0, "50k-token Bash command regressed past 1.0s")
            for bad_env_c in ("env -C sub rm .env", "FOO=1 sudo -u root /usr/bin/env -C sub rm .env"):
                res_ec = self._run_hook(
                    {"hook_event_name": "PreToolUse", "session_id": "envc", "cwd": str(root), "tool_name": "Bash", "tool_input": {"command": bad_env_c}},
                    gdir,
                )
                self.assertEqual(
                    res_ec.get("hookSpecificOutput", {}).get("permissionDecision"),
                    "deny",
                    f"env -C Rule 1 escaped: {bad_env_c}",
                )

        # Carbon P2-2: concurrent parallel Tier-0 Edit calls serialize under flock and deny the 2nd source file
        import concurrent.futures
        spec_cli = Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            for trial in range(3):
                root = td / f"t0_race_{trial}"
                (root / "src").mkdir(parents=True)
                (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
                (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
                subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(root)], cwd=root, check=True, capture_output=True)
                for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                    subprocess.run(c, cwd=root, check=True, capture_output=True)
                gdir = td / f"g_race_{trial}"
                tp = td / f"tp_race_{trial}.jsonl"
                tp.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
                def _fire_t0(fname: str) -> bool:
                    out = self._run_hook(
                        {"hook_event_name": "PreToolUse", "session_id": f"race_{trial}", "tool_use_id": fname, "transcript_path": str(tp), "cwd": str(root), "tool_name": "Edit", "tool_input": {"file_path": str(root / "src" / fname), "old_string": f"{fname[0]} = 1", "new_string": f"{fname[0]} = 2"}},
                        gdir,
                    )
                    return out.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                    res_pair = list(ex.map(_fire_t0, ["a.py", "b.py"]))
                self.assertEqual(sorted(res_pair), [False, True], f"Parallel Tier-0 race bypassed PreToolUse on trial {trial}: {res_pair}")

            # Opus P1-1 & P2-4: failed, user-rejected, committed, and stashed Tier-0 edits release their reservation
            for rel_mode in ("failed", "rejected", "committed", "stashed"):
                root = td / f"t0_rel_{rel_mode}"
                (root / "src").mkdir(parents=True)
                (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
                (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
                subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(root)], cwd=root, check=True, capture_output=True)
                for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                    subprocess.run(c, cwd=root, check=True, capture_output=True)
                gdir = td / f"g_rel_{rel_mode}"
                tp = td / f"tp_rel_{rel_mode}.jsonl"
                tp.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
                o1 = self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"rel_{rel_mode}", "tool_use_id": "e1", "transcript_path": str(tp), "cwd": str(root), "tool_name": "Edit", "tool_input": {"file_path": str(root / "src" / "a.py"), "old_string": "a = 1", "new_string": "a = 2"}}, gdir)
                self.assertEqual(o1, {})
                with tp.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(root / "src" / "a.py")}}]}}) + "\n")
                    if rel_mode in ("failed", "rejected"):
                        fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "is_error": True, "content": "String to replace not found" if rel_mode == "failed" else "User rejected tool use"}]}}) + "\n")
                    else:
                        (root / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
                        cmd_c = "git add src/a.py && git commit -qm ok" if rel_mode == "committed" else "git stash push src/a.py"
                        subprocess.run(cmd_c, shell=True, cwd=root, check=True, capture_output=True)
                        fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n")
                        fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": cmd_c}}]}}) + "\n")
                        fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c1", "content": "ok"}]}}) + "\n")
                o2 = self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"rel_{rel_mode}", "tool_use_id": "e2", "transcript_path": str(tp), "cwd": str(root), "tool_name": "Edit", "tool_input": {"file_path": str(root / "src" / "b.py"), "old_string": "b = 1", "new_string": "b = 2"}}, gdir)
                self.assertEqual(o2, {}, f"Opus P1-1 {rel_mode} edit stayed locked in Tier 0: {o2}")

            # 7e8b57e Opus P1-2 (failed edit on pre-existing dirty file & non-Git), Carbon P1-2 (AGY TOOL_RESULT commit/stash),
            # Carbon P2-1 (Codex exec stash & ID-less commit), Opus P2-2 (no-transcript commit), Opus P2-3 (Edit undo), Opus P2-4 (non-Git Turn-2 Write)
            for p12_mode in ("dirty_git", "non_git"):
                r12 = td / f"t0_p12_{p12_mode}"; (r12 / "src").mkdir(parents=True)
                (r12 / "src/a.py").write_text("a = 1\n", encoding="utf-8"); (r12 / "src/b.py").write_text("b = 1\n", encoding="utf-8")
                subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(r12)], cwd=r12, check=True, capture_output=True)
                if p12_mode == "dirty_git":
                    for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                        subprocess.run(c, cwd=r12, check=True, capture_output=True)
                    (r12 / "src/a.py").write_text("a = 1 # user dirty\n", encoding="utf-8")
                g12 = td / f"g_p12_{p12_mode}"; tp12 = td / f"tp_p12_{p12_mode}.jsonl"
                tp12.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
                self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"p12_{p12_mode}", "tool_use_id": "e1", "transcript_path": str(tp12), "cwd": str(r12), "tool_name": "Edit", "tool_input": {"file_path": str(r12 / "src/a.py"), "old_string": "NOPE", "new_string": "X"}}, g12), {})
                with tp12.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r12 / "src/a.py")}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "is_error": True, "content": "String to replace not found"}]}}) + "\n")
                o_same = self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"p12_{p12_mode}", "tool_use_id": "e2", "transcript_path": str(tp12), "cwd": str(r12), "tool_name": "Edit", "tool_input": {"file_path": str(r12 / "src/b.py"), "old_string": "b = 1", "new_string": "b = 2"}}, g12)
                self.assertEqual(o_same, {}, f"Opus P1-2 {p12_mode} failed edit still locked Tier 0: {o_same}")
                # Next turn after failed edit also stays unlocked (even without editing b.py in turn 1)
                g12_t2 = td / f"g_p12_t2_{p12_mode}"; tp12_t2 = td / f"tp_p12_t2_{p12_mode}.jsonl"
                tp12_t2.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "t1"}}) + "\n", encoding="utf-8")
                self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"p12t2_{p12_mode}", "tool_use_id": "e1", "transcript_path": str(tp12_t2), "cwd": str(r12), "tool_name": "Edit", "tool_input": {"file_path": str(r12 / "src/a.py"), "old_string": "NOPE", "new_string": "X"}}, g12_t2), {})
                with tp12_t2.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r12 / "src/a.py")}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "is_error": True, "content": "String to replace not found"}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "uuid": "u2", "message": {"content": "t2"}}) + "\n")
                o_next = self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"p12t2_{p12_mode}", "tool_use_id": "e2", "transcript_path": str(tp12_t2), "cwd": str(r12), "tool_name": "Edit", "tool_input": {"file_path": str(r12 / "src/b.py"), "old_string": "b = 1", "new_string": "b = 2"}}, g12_t2)
                self.assertEqual(o_next, {}, f"Opus P1-2 {p12_mode} failed edit persisted into Turn 2: {o_next}")

            # Carbon P1-2: Antigravity TOOL_RESULT commit & stash release
            r_agy = td / "t0_agy_rel"; (r_agy / "src").mkdir(parents=True)
            (r_agy / "src/a.py").write_text("a = 1\n", encoding="utf-8"); (r_agy / "src/b.py").write_text("b = 1\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(r_agy)], cwd=r_agy, check=True, capture_output=True)
            for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                subprocess.run(c, cwd=r_agy, check=True, capture_output=True)
            g_agy = td / "g_agy_rel"; tp_agy = td / "transcript_full.jsonl"
            tp_agy.write_text(json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "promptId": "p1", "content": "go"}) + "\n", encoding="utf-8")
            self.assertEqual(self._run_hook({"hookEventName": "PreToolUse", "conversationId": "c1", "transcriptPath": str(tp_agy), "cwd": str(r_agy), "toolCall": {"id": "tc1", "name": "edit_file", "args": {"Path": str(r_agy / "src/a.py"), "Target": "a = 1", "Replacement": "a = 2"}}}, g_agy), {"decision": "allow"})
            (r_agy / "src/a.py").write_text("a = 2\n", encoding="utf-8")
            subprocess.run("git add src/a.py && git commit -qm ok", shell=True, cwd=r_agy, check=True, capture_output=True)
            with tp_agy.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"id": "tc1", "name": "edit_file", "args": {"Path": str(r_agy / "src/a.py")}}]}) + "\n")
                fh.write(json.dumps({"type": "TOOL_RESULT", "tool_call_id": "tc1", "content": "ok"}) + "\n")
                fh.write(json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"id": "tc2", "name": "run_command", "args": {"CommandLine": "git add src/a.py && git commit -qm ok"}}]}) + "\n")
                fh.write(json.dumps({"type": "TOOL_RESULT", "tool_call_id": "tc2", "content": "ok"}) + "\n")
            self.assertEqual(self._run_hook({"hookEventName": "PreToolUse", "conversationId": "c1", "transcriptPath": str(tp_agy), "cwd": str(r_agy), "toolCall": {"id": "tc3", "name": "edit_file", "args": {"Path": str(r_agy / "src/b.py"), "Target": "b = 1", "Replacement": "b = 2"}}}, g_agy), {"decision": "allow"}, "Carbon P1-2 AGY commit stayed locked")

            # Carbon P2-1 (Codex exec git stash) & Opus P2-3 (Edit undo back to original content)
            r_cx = td / "t0_cx_stash"; (r_cx / "src").mkdir(parents=True)
            (r_cx / "src/a.py").write_text("a = 1\n", encoding="utf-8"); (r_cx / "src/b.py").write_text("b = 1\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(r_cx)], cwd=r_cx, check=True, capture_output=True)
            for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                subprocess.run(c, cwd=r_cx, check=True, capture_output=True)
            g_cx = td / "g_cx_stash"; tp_cx = td / "tp_cx_stash.jsonl"
            tp_cx.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "scx", "tool_use_id": "e1", "transcript_path": str(tp_cx), "cwd": str(r_cx), "tool_name": "Edit", "tool_input": {"file_path": str(r_cx / "src/a.py")}}, g_cx), {})
            (r_cx / "src/a.py").write_text("a = 2\n", encoding="utf-8")
            subprocess.run("git stash push src/a.py", shell=True, cwd=r_cx, check=True, capture_output=True)
            with tp_cx.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r_cx / "src/a.py")}}, {"type": "tool_use", "id": "s1", "name": "exec", "input": 'tools.exec_command({cmd: "git stash push src/a.py"})'}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}, {"type": "tool_result", "tool_use_id": "s1", "content": "ok"}]}}) + "\n")
            self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "scx", "tool_use_id": "e2", "transcript_path": str(tp_cx), "cwd": str(r_cx), "tool_name": "Edit", "tool_input": {"file_path": str(r_cx / "src/b.py")}}, g_cx), {}, "Carbon P2-1 Codex exec stash stayed locked")

            # Opus P2-3: Edit a.py 1->2 then Edit a.py 2->1 releases Tier 0 for b.py
            r_un = td / "t0_undo"; (r_un / "src").mkdir(parents=True)
            (r_un / "src/a.py").write_text("a = 1\n", encoding="utf-8"); (r_un / "src/b.py").write_text("b = 1\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(r_un)], cwd=r_un, check=True, capture_output=True)
            for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                subprocess.run(c, cwd=r_un, check=True, capture_output=True)
            g_un = td / "g_undo"; tp_un = td / "tp_undo.jsonl"
            tp_un.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "go"}}) + "\n", encoding="utf-8")
            self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "sun", "tool_use_id": "e1", "transcript_path": str(tp_un), "cwd": str(r_un), "tool_name": "Edit", "tool_input": {"file_path": str(r_un / "src/a.py")}}, g_un), {})
            (r_un / "src/a.py").write_text("a = 2\n", encoding="utf-8")
            with tp_un.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(r_un / "src/a.py")}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}) + "\n")
            self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "sun", "tool_use_id": "e2", "transcript_path": str(tp_un), "cwd": str(r_un), "tool_name": "Edit", "tool_input": {"file_path": str(r_un / "src/a.py")}}, g_un), {})
            (r_un / "src/a.py").write_text("a = 1\n", encoding="utf-8")
            with tp_un.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e2", "name": "Edit", "input": {"file_path": str(r_un / "src/a.py")}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e2", "content": "ok"}]}}) + "\n")
            self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "sun", "tool_use_id": "e3", "transcript_path": str(tp_un), "cwd": str(r_un), "tool_name": "Edit", "tool_input": {"file_path": str(r_un / "src/b.py")}}, g_un), {}, "Opus P2-3 Edit undo stayed locked")

            # Opus P2-2 (no-transcript commit) & Opus P2-4 (non-Git Turn-2 Write approval when host logs tool_use before PreToolUse)
            r_nt = td / "t0_notranscript"; (r_nt / "src").mkdir(parents=True)
            (r_nt / "src/a.py").write_text("a = 1\n", encoding="utf-8"); (r_nt / "src/b.py").write_text("b = 1\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(r_nt)], cwd=r_nt, check=True, capture_output=True)
            for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                subprocess.run(c, cwd=r_nt, check=True, capture_output=True)
            g_nt = td / "g_notranscript"
            self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "snt", "cwd": str(r_nt), "tool_name": "Edit", "tool_input": {"file_path": str(r_nt / "src/a.py")}}, g_nt), {})
            (r_nt / "src/a.py").write_text("a = 2\n", encoding="utf-8")
            subprocess.run("git add src/a.py && git commit -qm ok", shell=True, cwd=r_nt, check=True, capture_output=True)
            self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "snt", "cwd": str(r_nt), "tool_name": "Edit", "tool_input": {"file_path": str(r_nt / "src/b.py")}}, g_nt), {}, "Opus P2-2 no-transcript commit stayed locked")

            r_ng = td / "t2_nongit_write"; r_ng.mkdir(parents=True)
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(r_ng)], cwd=r_ng, check=True, capture_output=True)
            ch_ng = r_ng / "specs" / "changes"
            add_change(ch_ng, "c1", decisions="- [ ] [DEC-01] Need approval")
            prop_ng = ch_ng / "c1/proposal.md"; g_ng = td / "g_ng_w"; tp_ng = td / "tp_ng_w.jsonl"
            approved_body = VALID_PROPOSAL.format(decisions="- [x] [DEC-01] Need approval — approved")
            tp_ng.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"content": "turn1"}}) + "\n"
                + json.dumps({"type": "user", "uuid": "u2", "message": {"content": "approved"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "w2", "name": "Write", "input": {"file_path": str(prop_ng), "content": approved_body}}]}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "sng", "tool_use_id": "w2", "transcript_path": str(tp_ng), "cwd": str(r_ng), "tool_name": "Write", "tool_input": {"file_path": str(prop_ng), "content": approved_body}}, g_ng), {}, "Opus P2-4 non-Git Turn-2 Write approval falsely blocked")

    def test_d8d528f_external_scratch_root_cleanup_allowed_while_active_and_worktree_guarded(self) -> None:
        """Opus P2-2: deleting an entire external scratch fixture root via `rm -rf` is allowed, while active/worktree roots stay guarded."""
        spec_cli = Path(__file__).resolve().parents[3] / "toolkit" / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            real_r = td / "real_repo"
            (real_r / "src").mkdir(parents=True)
            (real_r / "src/app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(real_r)], cwd=real_r, check=True, capture_output=True)
            add_change(real_r / "specs/changes", "act", decisions="- [x] [DEC-01] ok")
            (real_r / "specs/changes/act/tasks.md").write_text("# T\n## File Plan\n- [Modify] src/other.py\n- [ ] [REQ-1] t\n", encoding="utf-8")
            for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                subprocess.run(c, cwd=real_r, check=True, capture_output=True)
            wt = td / "sib_wt"
            subprocess.run(["git", "worktree", "add", "-qb", "wt-b", str(wt)], cwd=real_r, check=True, capture_output=True)

            fx = Path(tempfile.mkdtemp(prefix="fx_cleanup_ut_"))
            try:
                (fx / "src").mkdir(parents=True)
                (fx / "src/app.py").write_text("x = 1\n", encoding="utf-8")
                (fx / "specs/changes/a").mkdir(parents=True)
                (fx / "specs/changes/archive").mkdir(parents=True)
                (fx / "specs/changes/a/proposal.md").write_text("# P\n- [x] [DEC-01] ok\n", encoding="utf-8")
                (fx / "specs/changes/a/tasks.md").write_text("# T\n## File Plan\n- [Modify] src/other.py\n- [ ] [REQ-1] t\n", encoding="utf-8")
                g_fx = td / "g_fx"
                tp_fx = td / "tp_fx.jsonl"
                tp_fx.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"content": "clean"}}) + "\n", encoding="utf-8")
                # 1. External scratch root cleanup -> ALLOW
                cmd_allow = f"mv {fx}/specs/changes/a {fx}/specs/changes/archive/2026-01-01-a && rm -rf {fx}"
                self.assertEqual(
                    self._run_hook({"hook_event_name": "PreToolUse", "session_id": "sfx", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(real_r), "tool_name": "Bash", "tool_input": {"command": cmd_allow}}, g_fx),
                    {},
                )
                # 2. Deleting only a file inside external managed fixture (NOT tearing down root) -> still guarded (DENY)
                out_file = self._run_hook({"hook_event_name": "PreToolUse", "session_id": "sfx2", "tool_use_id": "t2", "transcript_path": str(tp_fx), "cwd": str(real_r), "tool_name": "Bash", "tool_input": {"command": f"rm -f {fx}/src/app.py"}}, td / "g_fx2")
                self.assertEqual(out_file.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
                # 3. Deleting a sibling git worktree of the active repo -> still guarded (DENY)
                out_wt = self._run_hook({"hook_event_name": "PreToolUse", "session_id": "sfx3", "tool_use_id": "t3", "transcript_path": str(tp_fx), "cwd": str(real_r), "tool_name": "Bash", "tool_input": {"command": f"rm -rf {wt}"}}, td / "g_fx3")
                self.assertEqual(out_wt.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

                # 4. Opus P1-3 & Carbon P1-2: monorepo sibling package (`rm -rf ../api`), linked /tmp worktree sub-pkg & root -> ALL DENY
                mono = td / "mono"
                wt_m = Path(tempfile.mkdtemp(prefix="wt_mono_ut_", dir="/tmp"))
                try:
                    for pkg in ("web", "api"):
                        (mono / f"packages/{pkg}/src").mkdir(parents=True)
                        (mono / f"packages/{pkg}/src/app.py").write_text("X = 1\n", encoding="utf-8")
                        (mono / f"packages/{pkg}/src/unlisted.py").write_text("U = 1\n", encoding="utf-8")
                        subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(mono / f"packages/{pkg}")], cwd=mono / f"packages/{pkg}", check=True, capture_output=True)
                        add_change(mono / f"packages/{pkg}/specs/changes", "c1", decisions="- [ ] [DEC-01] open")
                        (mono / f"packages/{pkg}/specs/changes/c1/tasks.md").write_text("# T\n## File Plan\n- [Modify] `src/app.py`\n- [ ] 1.1 t [DEC-01]\n", encoding="utf-8")
                    for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                        subprocess.run(c, cwd=mono, check=True, capture_output=True)
                    subprocess.run(["git", "worktree", "add", "-qb", "wt-m", str(wt_m)], cwd=mono, check=True, capture_output=True)
                    web = mono / "packages/web"
                    for idx_m, cmd_m in enumerate(("rm -rf ../api", f"rm -rf {wt_m}/packages/api", f"rm -rf {wt_m}", f"rm -rf {mono}")):
                        out_m = self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"sm{idx_m}", "tool_use_id": f"tm{idx_m}", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": cmd_m}}, td / f"g_m{idx_m}")
                        self.assertEqual(out_m.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"Monorepo delete escaped: {cmd_m}")

                    # 5. Carbon P1-1 & P1-2: >200-file rm -rf in monorepo/worktree/Tier-0 + Rule 1 monorepo sub-pkg `rm -rf ../..` (enforce & warn)
                    for i_f in range(205):
                        (mono / f"packages/api/src/f{i_f:03d}.py").write_text("X = 1\n", encoding="utf-8")
                        (wt_m / f"packages/api/src/f{i_f:03d}.py").write_text("X = 1\n", encoding="utf-8")
                    for idx_l, cmd_l in enumerate(("rm -rf ../api", f"rm -rf {wt_m}/packages/api", f"rm -rf {wt_m}", f"rm -rf {mono}", "rm -rf ../..")):
                        out_l = self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"sl{idx_l}", "tool_use_id": f"tl{idx_l}", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": cmd_l}}, td / f"g_l{idx_l}")
                        self.assertEqual(out_l.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"205-file delete escaped: {cmd_l}")
                    out_w = self._run_hook({"hook_event_name": "PreToolUse", "session_id": "sw", "tool_use_id": "tw", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": "rm -rf ../.."}}, td / "g_sw", mode="warn")
                    self.assertEqual(out_w.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", "Rule 1 warn-mode monorepo rm -rf ../.. escaped")

                    t0_big = td / "t0_big"
                    (t0_big / "src").mkdir(parents=True); (t0_big / "docs").mkdir(parents=True)
                    for i_f in range(205):
                        (t0_big / f"src/f{i_f:03d}.py").write_text("X = 1\n", encoding="utf-8")
                        (t0_big / f"docs/d{i_f:03d}.md").write_text("# d\n", encoding="utf-8")
                    subprocess.run([sys.executable, str(spec_cli), "init", "--dir", "specs", "--root", str(t0_big)], cwd=t0_big, check=True, capture_output=True)
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "st0", "tool_use_id": "tt0", "transcript_path": str(tp_fx), "cwd": str(t0_big), "tool_name": "Bash", "tool_input": {"command": "rm -rf src"}}, td / "g_t0b").get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "st0d", "tool_use_id": "tt0d", "transcript_path": str(tp_fx), "cwd": str(t0_big), "tool_name": "Bash", "tool_input": {"command": "rm -rf docs"}}, td / "g_t0d"), {})

                    # 6. 28ea994 regressions: Opus P1-2 (scratch git repo rm -rf), Opus P2-2 (parent of linked wt), Carbon P1-3 (cp docs/ & >200-file cp -r)
                    fx_git = Path(tempfile.mkdtemp(prefix="fx_git_", dir="/tmp"))
                    wt_par = Path(tempfile.mkdtemp(prefix="wt_par_", dir="/tmp"))
                    wt_nested = wt_par / "wt"
                    try:
                        (fx_git / "t.py").write_text("x = 1\n", encoding="utf-8")
                        for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "fx"]):
                            subprocess.run(c, cwd=fx_git, check=True, capture_output=True)
                        self.assertEqual(
                            self._run_hook({"hook_event_name": "PreToolUse", "session_id": "sfxg", "tool_use_id": "tfxg", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": f"cd {fx_git} && python3 -m unittest; rm -rf {fx_git}"}}, td / "g_fxg"),
                            {},
                            "Opus P1-2 scratch git repo rm -rf falsely denied",
                        )
                        subprocess.run(["git", "worktree", "add", "-qb", "wt-par-br", str(wt_nested)], cwd=mono, check=True, capture_output=True)
                        for mode_p in ("enforce", "warn"):
                            out_p = self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"sp_{mode_p}", "tool_use_id": f"tp_{mode_p}", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": f"rm -rf {wt_par}"}}, td / f"g_sp_{mode_p}", mode=mode_p)
                            self.assertEqual(out_p.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"Opus P2-2 parent of linked wt escaped ({mode_p})")
                    finally:
                        subprocess.run(["rm", "-rf", str(fx_git), str(wt_par)], check=False)

                    # Carbon P1-3: cp a.md b.md docs/ and 205-file cp -r md205 docs/ ALLOW; 205-file Tier-0 non-Git cp -r src src_copy DENY
                    (mono / "packages/web/docs").mkdir(parents=True, exist_ok=True)
                    (mono / "packages/web/a.md").write_text("# a\n", encoding="utf-8")
                    (mono / "packages/web/b.md").write_text("# b\n", encoding="utf-8")
                    (mono / "packages/web/md205").mkdir(exist_ok=True)
                    for i_m in range(205):
                        (mono / f"packages/web/md205/d{i_m:03d}.md").write_text("# d\n", encoding="utf-8")
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "scp1", "tool_use_id": "tcp1", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": "cp a.md b.md docs/"}}, td / "g_cp1"), {})
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "scp2", "tool_use_id": "tcp2", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": "cp -r md205 docs/"}}, td / "g_cp2"), {})
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "scp3", "tool_use_id": "tcp3", "transcript_path": str(tp_fx), "cwd": str(t0_big), "tool_name": "Bash", "tool_input": {"command": "cp -r src src_copy"}}, td / "g_cp3").get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

                    # Opus P1-1: 300 untracked PNGs in screenshots/ MUST NOT trigger N+1 git ls-files slowdown
                    (mono / "packages/web/screenshots").mkdir(exist_ok=True)
                    for i_p in range(300):
                        (mono / f"packages/web/screenshots/s{i_p:03d}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
                    t0_png = time.monotonic()
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "spng", "tool_use_id": "tpng", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": "rm -rf screenshots"}}, td / "g_png"), {})
                    self.assertLess(time.monotonic() - t0_png, 2.0, "Opus P1-1 rm -rf screenshots (300 PNGs) too slow!")

                    # 7. b22e560 regressions: Carbon P1-1 (cp/mv into prod dirs), Consensus cp -r w/ __tests__, Opus P2-1 (worktree remove & stale wt), Opus P2-2 ([DRAIN-ONLY] short Why)
                    stg = td / "stg_b22"; stg.mkdir()
                    (stg / "a.py").write_text("A = 1\n", encoding="utf-8"); (stg / "b.py").write_text("B = 1\n", encoding="utf-8"); (stg / "README.md").write_text("# Doc\n", encoding="utf-8")
                    r_cp1 = td / "b22_cp_t1"; (r_cp1 / "specs/changes/c1/specs/ord").mkdir(parents=True); (r_cp1 / "src/orders").mkdir(parents=True)
                    (r_cp1 / "specs/index.md").write_text("# Specs\n", encoding="utf-8")
                    (r_cp1 / "specs/changes/c1/proposal.md").write_text("# C1\n\n## Why\nProduction checkout requests drop idempotency headers under retry storms causing duplicate entries.\n\n## What changes\n- x\n\n## Non-goals\n- y\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n", encoding="utf-8")
                    (r_cp1 / "specs/changes/c1/specs/ord/spec.md").write_text("## Purpose\nOrders.\n\n## ADDED Requirements\n\n### Requirement: [REQ-ORD-001] R\nThe system SHALL work.\n\n#### Scenario: S\n- **WHEN** x\n- **THEN** y\n", encoding="utf-8")
                    (r_cp1 / "specs/changes/c1/tasks.md").write_text("## 1. S\n- [ ] 1.1 T [REQ-ORD-001] [DEC-01] — verify: pytest\n\n## File Plan\n- [Create] `src/orders/a.py`\n", encoding="utf-8")
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "bcp1", "tool_use_id": "tb1", "transcript_path": str(tp_fx), "cwd": str(r_cp1), "tool_name": "Bash", "tool_input": {"command": f"cp {stg}/a.py src/orders/"}}, td / "g_bcp1"), {})
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "bcp2", "tool_use_id": "tb2", "transcript_path": str(tp_fx), "cwd": str(r_cp1), "tool_name": "Bash", "tool_input": {"command": f"cp {stg}/README.md src/orders/"}}, td / "g_bcp2"), {})
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "bcp3", "tool_use_id": "tb3", "transcript_path": str(tp_fx), "cwd": str(r_cp1), "tool_name": "Bash", "tool_input": {"command": f"cp {stg}/b.py src/orders/"}}, td / "g_bcp3").get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "bcp4", "tool_use_id": "tb4", "transcript_path": str(tp_fx), "cwd": str(r_cp1), "tool_name": "Bash", "tool_input": {"command": f"cp {stg}/README.md specs/ord/"}}, td / "g_bcp4").get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

                    r_cp0 = td / "b22_cp_t0"; (r_cp0 / "specs").mkdir(parents=True); (r_cp0 / "specs/index.md").write_text("# Specs\n", encoding="utf-8"); (r_cp0 / "src/sub").mkdir(parents=True)
                    (r_cp0 / "src/old.py").write_text("X = 1\n", encoding="utf-8")
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "bcp5", "tool_use_id": "tb5", "transcript_path": str(tp_fx), "cwd": str(r_cp0), "tool_name": "Bash", "tool_input": {"command": f"cp {stg}/a.py src/"}}, td / "g_bcp5"), {})
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "bcp6", "tool_use_id": "tb6", "transcript_path": str(tp_fx), "cwd": str(r_cp0), "tool_name": "Bash", "tool_input": {"command": f"cp {stg}/a.py {stg}/b.py src/"}}, td / "g_bcp6").get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "bcp7", "tool_use_id": "tb7", "transcript_path": str(tp_fx), "cwd": str(r_cp0), "tool_name": "Bash", "tool_input": {"command": "mv src/old.py src/sub/"}}, td / "g_bcp7"), {})

                    r_cbt = td / "b22_cp_tests"; (r_cbt / "specs").mkdir(parents=True); (r_cbt / "specs/index.md").write_text("# Specs\n", encoding="utf-8")
                    (r_cbt / "src/__tests__").mkdir(parents=True); (r_cbt / "src/components").mkdir(parents=True)
                    for i_t in range(25):
                        (r_cbt / f"src/__tests__/t{i_t:02d}.test.ts").write_text("test();\n", encoding="utf-8")
                    for i_c in range(200):
                        (r_cbt / f"src/components/Comp{i_c:03d}.tsx").write_text("export const C = 1;\n", encoding="utf-8")
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "bcbt", "tool_use_id": "tcbt", "transcript_path": str(tp_fx), "cwd": str(r_cbt), "tool_name": "Bash", "tool_input": {"command": "cp -r src src_copy"}}, td / "g_bcbt").get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

                    wt_p21 = Path(tempfile.mkdtemp(prefix="wt_p21_", dir="/tmp"))
                    wt_c21 = wt_p21 / "wt"
                    try:
                        subprocess.run(["git", "worktree", "add", "-qb", "wt-p21-test", str(wt_c21)], cwd=mono, check=True, capture_output=True)
                        self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "bw1", "tool_use_id": "tw1", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": f"git worktree remove {wt_c21} && rm -rf {wt_p21}"}}, td / "g_bw1"), {})
                        self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "bw2", "tool_use_id": "tw2", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": f"git worktree remove {wt_c21} && rm -rf {wt_c21}"}}, td / "g_bw2"), {})
                        # f5050c5 Opus P1-1 + Carbon P2-1: `;`, `-f`, and fake non-worktree `git worktree remove` MUST DENY
                        for m_w in ("enforce", "warn"):
                            self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"bws_{m_w}", "tool_use_id": f"tws_{m_w}", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": f"git worktree remove {wt_c21}; rm -rf {wt_p21}"}}, td / f"g_bws_{m_w}", mode=m_w).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
                            self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"bwf_{m_w}", "tool_use_id": f"twf_{m_w}", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": f"git worktree remove -f {wt_c21} && rm -rf {wt_p21}"}}, td / f"g_bwf_{m_w}", mode=m_w).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
                        self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "bwfake", "tool_use_id": "twfake", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": "git worktree remove src && rm -rf src"}}, td / "g_bwfake").get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
                        subprocess.run(["rm", "-rf", str(wt_c21)], check=True)
                        self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "bw3", "tool_use_id": "tw3", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": f"rm -rf {wt_p21}"}}, td / "g_bw3"), {})
                    finally:
                        subprocess.run(["rm", "-rf", str(wt_p21)], check=False)

                    # f5050c5 Carbon P1-2 + Opus P2-1: standalone dir updates (ruff/prettier/black/git restore/ln -s) MUST DENY when outside File Plan
                    (r_cp1 / "src/other").mkdir(parents=True, exist_ok=True)
                    (r_cp1 / "src/empty_other").mkdir(parents=True, exist_ok=True)
                    (r_cp1 / "src/other/item.py").write_text("Y = 1\n", encoding="utf-8")
                    for idx_f, cmd_f in enumerate((
                        "ruff format src/other/", "ruff check --fix src/other/", "prettier --write src/other/",
                        "black src/other/", "git restore --source=HEAD~1 src/other/", "git checkout HEAD~1 -- src/other/",
                        f"ln -s {stg}/a.py src/other/", f"ln -s {stg}/a.py src/empty_other/",
                    )):
                        self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"bfmt{idx_f}", "tool_use_id": f"tfmt{idx_f}", "transcript_path": str(tp_fx), "cwd": str(r_cp1), "tool_name": "Bash", "tool_input": {"command": cmd_f}}, td / f"g_bfmt{idx_f}").get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"Dir update escaped: {cmd_f}")

                    r_dr = td / "b22_drain_why"; (r_dr / "specs/changes/c1/specs/core").mkdir(parents=True); (r_dr / "src").mkdir()
                    (r_dr / "specs/index.md").write_text("# Specs\n", encoding="utf-8"); (r_dr / "src/a.py").write_text("A = 1\n", encoding="utf-8")
                    (r_dr / "specs/changes/c1/proposal.md").write_text("# C1\n\n## Why\nLegacy\n\n## What changes\n- old\n\n## Non-goals\n- none\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
                    reqs_dr = "\n\n".join(f"### Requirement: [REQ-C-{i:03d}] R{i}\nThe system SHALL do {i}.\n\n#### Scenario: S{i}\n- **WHEN** x\n- **THEN** y" for i in range(105))
                    (r_dr / "specs/changes/c1/specs/core/spec.md").write_text(f"## Purpose\nLegacy.\n\n## ADDED Requirements\n\n{reqs_dr}\n", encoding="utf-8")
                    (r_dr / "specs/changes/c1/tasks.md").write_text("## 1. Drain\n- [ ] 1.1 Drain " + " ".join(f"[REQ-C-{i:03d}]" for i in range(105)) + " — verify: pytest\n", encoding="utf-8")
                    for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "legacy"]):
                        subprocess.run(c, cwd=r_dr, check=True, capture_output=True)
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "bdr", "tool_use_id": "tdr", "transcript_path": str(tp_fx), "cwd": str(r_dr), "tool_name": "Edit", "tool_input": {"file_path": str(r_dr / "src/a.py")}}, td / "g_bdr"), {})

                    # 88ab7f2 Opus P1-1: removed_wts clears on `;` / `||` / `!`, still ALLOWs uninterrupted `&&`
                    wt_p88 = td / "wt_p88"; wt_d88 = wt_p88 / "wt"; wt_p88.mkdir(parents=True)
                    subprocess.run(["git", "worktree", "add", "-q", "-b", "wb88", str(wt_d88)], cwd=web, check=True, capture_output=True)
                    (wt_d88 / "dirty.txt").write_text("keep\n", encoding="utf-8")
                    try:
                        for idx_w8, w8_cmd in enumerate((
                            f"git worktree remove {wt_d88} && echo ok; rm -rf {wt_p88}",
                            f"git worktree remove {wt_d88} && git branch -D wb88; rm -rf {wt_p88}",
                            f"(git worktree remove {wt_d88} && echo ok); rm -rf {wt_p88}",
                            f"! git worktree remove {wt_d88} && rm -rf {wt_p88}",
                            f"git worktree remove {wt_d88} && echo ok || rm -rf {wt_p88}",
                        )):
                            for m_w8 in ("enforce", "warn"):
                                self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"w8_{idx_w8}_{m_w8}", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": w8_cmd}}, td / f"g_w8_{idx_w8}_{m_w8}", mode=m_w8).get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"88ab7f2 P1-1 escaped [{m_w8}]: {w8_cmd}")
                        self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "w8_ok", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": f"git worktree remove {wt_d88} && git branch -D wb88 && rm -rf {wt_p88}"}}, td / "g_w8_ok"), {})
                    finally:
                        subprocess.run(["git", "worktree", "remove", "--force", str(wt_d88)], cwd=web, capture_output=True)

                    # 88ab7f2 Opus P1-2 + P2-1 + P2-2: dir/staged reverts ALLOW; formatter lang filter, 4th undeclared, ruff&&cp, uv run
                    r_88 = td / "r_88_fp"
                    for d_sub in ("specs/changes/c1/specs/bil", "src/bil", "src/auth", "src/ord", "app"):
                        (r_88 / d_sub).mkdir(parents=True)
                    (r_88 / "specs/index.md").write_text("# Specs\n", encoding="utf-8")
                    (r_88 / "specs/changes/c1/proposal.md").write_text("# Bil\n\n## Why\nPrevent billing calculation drift across invoice line items cleanly.\n\n## What changes\n- bil\n\n## Non-goals\n- auth\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
                    (r_88 / "specs/changes/c1/specs/bil/spec.md").write_text("## Purpose\nBil.\n\n## ADDED Requirements\n\n### Requirement: [REQ-BIL-001] R\nThe system SHALL compute.\n\n#### Scenario: S\n- **WHEN** x\n- **THEN** y\n", encoding="utf-8")
                    (r_88 / "specs/changes/c1/tasks.md").write_text("## File Plan\n- [Modify] src/bil/c.py\n- [Modify] src/ord/a.py\n- [Modify] src/ord/b.py\n- [Modify] src/ord/c.py\n\n## 1. Impl\n- [ ] 1.1 Do [REQ-BIL-001] — verify: pytest\n", encoding="utf-8")
                    for fp_s, body_s in (("src/bil/c.py", "C=1\n"), ("src/auth/a.py", "A=1\n"), ("src/auth/b.py", "B=1\n"), ("src/ord/a.py", "1\n"), ("src/ord/b.py", "2\n"), ("src/ord/c.py", "3\n"), ("src/ord/d.py", "4\n"), ("app/page.ts", "export const x=1;\n")):
                        (r_88 / fp_s).write_text(body_s, encoding="utf-8")
                    for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                        subprocess.run(c, cwd=r_88, check=True, capture_output=True)
                    (r_88 / "src/auth/a.py").write_text("A=2\n", encoding="utf-8"); (r_88 / "src/auth/b.py").write_text("B=2\n", encoding="utf-8")
                    for cmd_ok in ("git restore src/auth/", "git checkout -- src/auth/", "git restore --staged src/auth/", "git restore -S src/auth/a.py", "gofmt -w ."):
                        self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"ok88_{abs(hash(cmd_ok))}", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(r_88), "tool_name": "Bash", "tool_input": {"command": cmd_ok}}, td / f"g_ok88_{abs(hash(cmd_ok))}"), {}, f"88ab7f2 falsely denied: {cmd_ok}")
                    for cmd_dn in ("git restore --staged --worktree --source=HEAD~1 src/auth/", "git restore -sHEAD~1 src/auth/", "ruff format src/ord/", f"ruff format src/ord/ && cp {stg}/README.md src/ord/", "uv run ruff format src/ord/"):
                        self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"dn88_{abs(hash(cmd_dn))}", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(r_88), "tool_name": "Bash", "tool_input": {"command": cmd_dn}}, td / f"g_dn88_{abs(hash(cmd_dn))}").get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"88ab7f2 missed deny: {cmd_dn}")
                    # Declare all .py files -> `ruff format .` ALLOW despite undeclared app/page.ts
                    (r_88 / "specs/changes/c1/tasks.md").write_text("## File Plan\n- [Modify] src/bil/c.py\n- [Modify] src/auth/a.py\n- [Modify] src/auth/b.py\n- [Modify] src/ord/a.py\n- [Modify] src/ord/b.py\n- [Modify] src/ord/c.py\n- [Modify] src/ord/d.py\n\n## 1. Impl\n- [ ] 1.1 Do [REQ-BIL-001] — verify: pytest\n", encoding="utf-8")
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "ok88_ruff_all", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(r_88), "tool_name": "Bash", "tool_input": {"command": "ruff format ."}}, td / "g_ok88_ruff_all"), {})

                    # d745d1b Opus P1-3, P2-1/P2-3 & Carbon P1-1/P1-2/P2-1
                    (r_88 / "src/auth/__init__.py").write_text("", encoding="utf-8")
                    subprocess.run(["git", "add", "src/auth/__init__.py"], cwd=r_88, check=True, capture_output=True)
                    subprocess.run(["git", "commit", "-qm", "initpy"], cwd=r_88, check=True, capture_output=True)
                    (r_88 / "specs/changes/c1/tasks.md").write_text("## File Plan\n- [Modify] src/bil/c.py\n\n## 1. Impl\n- [ ] 1.1 Do [REQ-BIL-001] — verify: pytest\n", encoding="utf-8")
                    (r_88 / "src/auth/a.py").write_text("A=3\n", encoding="utf-8")
                    for cmd_okd in ("git restore src/auth/*.py", "git checkout -- src/auth/*.py", "git restore src/auth/a.py src/auth/__init__.py"):
                        self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"okd_{abs(hash(cmd_okd))}", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(r_88), "tool_name": "Bash", "tool_input": {"command": cmd_okd}}, td / f"g_okd_{abs(hash(cmd_okd))}"), {}, f"d745d1b glob revert denied: {cmd_okd}")
                    for cmd_dnd in (
                        "git restore -SWsHEAD~1 src/auth/",
                        "python3 -m black src/auth/",
                        "python3 -m ruff format src/auth/",
                        "uvx ruff@latest format src/auth/",
                        "uv run bash -c 'ruff format src/auth/'",
                        "uv run python3 -c 'open(\".env\", \"w\").write(\"X=1\")'",
                        "dotenv -e .env -- psql -c 'DROP TABLE users;'",
                        "cross-env PGPASSWORD=s dropdb prod",
                        "uv run bash -c 'rm -rf ~'",
                        "pnpm exec docker compose down -v",
                        "pnpm --filter web exec rm -rf ~",
                        "pnpm -C web exec docker compose down -v",
                        "dotenv run -- dropdb prod",
                        "uv --directory api run dropdb prod",
                        "bun x docker compose down -v",
                        "uvx black==24.1 src/auth/",
                        "uv tool run ruff format src/auth/",
                        "npx @biomejs/biome@1.9.0 format --write app/",
                        "uv format src/auth/",
                        "hatch fmt src/auth/",
                    ):
                        self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"dnd_{abs(hash(cmd_dnd))}", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(r_88), "tool_name": "Bash", "tool_input": {"command": cmd_dnd}}, td / f"g_dnd_{abs(hash(cmd_dnd))}").get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"d745d1b/2adcd96 missed deny: {cmd_dnd}")
                    for cmd_ok_b in ("git restore src/auth/{a,b}.py", "git restore :/src/auth/a.py"):
                        self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"okb_{abs(hash(cmd_ok_b))}", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(r_88), "tool_name": "Bash", "tool_input": {"command": cmd_ok_b}}, td / f"g_okb_{abs(hash(cmd_ok_b))}"), {}, f"2adcd96 brace/top revert denied: {cmd_ok_b}")
                    # Overlapping approved c1 (src/auth/*.py) + unapproved c2 (src/auth/b.py) -> ruff format src/auth/ MUST DENY (Carbon P1-6)
                    (r_88 / "specs/changes/c1/tasks.md").write_text("## File Plan\n- [Modify] src/bil/c.py\n- [Modify] src/auth/*.py\n\n## 1. Impl\n- [ ] 1.1 Do [REQ-BIL-001] — verify: pytest\n", encoding="utf-8")
                    # Unapproved sibling change c2 MUST NOT enter declared_skip_hint
                    (r_88 / "specs/changes/c2/specs/pay").mkdir(parents=True)
                    (r_88 / "specs/changes/c2/proposal.md").write_text("# Pay\n\n## Why\nMigrate payment settlement currency handling across regional gateways cleanly.\n\n## What changes\n- pay\n\n## Non-goals\n- bil\n\n## Decisions needing sign-off\n- [ ] [DEC-01] Pick gateway\n", encoding="utf-8")
                    (r_88 / "specs/changes/c2/specs/pay/spec.md").write_text("## Purpose\nPay.\n\n## ADDED Requirements\n\n### Requirement: [REQ-PAY-001] R\nThe system SHALL settle.\n\n#### Scenario: S\n- **WHEN** x\n- **THEN** y\n", encoding="utf-8")
                    (r_88 / "specs/changes/c2/tasks.md").write_text("## File Plan\n- [Modify] src/auth/b.py\n\n## 1. Impl\n- [ ] 1.1 Pay [REQ-PAY-001] — verify: pytest\n", encoding="utf-8")
                    subprocess.run(["git", "add", "specs/changes/c1/tasks.md", "specs/changes/c2"], cwd=r_88, check=True, capture_output=True)
                    subprocess.run(["git", "commit", "-qm", "c2"], cwd=r_88, check=True, capture_output=True)
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "c2_skip", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(r_88), "tool_name": "Bash", "tool_input": {"command": "ruff format src/"}}, td / "g_c2_skip").get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "c2_ov", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(r_88), "tool_name": "Bash", "tool_input": {"command": "ruff format src/auth/"}}, td / "g_c2_ov").get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
                    # Carbon P2-1: `if ! git worktree remove`
                    wt_p9 = td / "wt_p9"; wt_d9 = wt_p9 / "wt"; wt_p9.mkdir()
                    subprocess.run(["git", "worktree", "add", "-q", "-b", "wb9", str(wt_d9)], cwd=web, check=True, capture_output=True)
                    (wt_d9 / "d.txt").write_text("keep\n", encoding="utf-8")
                    try:
                        self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "ifneg9", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(web), "tool_name": "Bash", "tool_input": {"command": f"if ! git worktree remove {wt_d9} && rm -rf {wt_p9}; then :; fi"}}, td / "g_ifneg9").get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
                    finally:
                        subprocess.run(["git", "worktree", "remove", "--force", str(wt_d9)], cwd=web, capture_output=True)

                    # 4e46ba4 Opus P1-1/P1-6/P2-2 & Carbon P1-1/P2-1 regressions
                    for m_r1 in ("enforce", "warn"):
                        for bad_r1 in ("uv run -v rm -rf ~", "poetry run -v rm -rf ~", "poetry run -v docker compose down -v", "pnpm -w exec docker compose down -v"):
                            self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"r1_{m_r1}_{abs(hash(bad_r1))}", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(r_88), "tool_name": "Bash", "tool_input": {"command": bad_r1}}, td / f"g_r1_{m_r1}_{abs(hash(bad_r1))}", mode=m_r1).get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"4e46ba4 Rule1 [{m_r1}]: {bad_r1}")
                    for bad_fmt in ("uv --directory . format src/auth/", "hatch -e dev fmt src/auth/"):
                        self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"bf4_{abs(hash(bad_fmt))}", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(r_88), "tool_name": "Bash", "tool_input": {"command": bad_fmt}}, td / f"g_bf4_{abs(hash(bad_fmt))}").get("hookSpecificOutput", {}).get("permissionDecision"), "deny", f"4e46ba4 fmt: {bad_fmt}")
                    # Carbon P1-1: monorepo sub-package :/ and :(top) reverts anchor to git worktree root
                    mono4 = td / "mono4"; pkg4 = mono4 / "packages/web"
                    (pkg4 / "src").mkdir(parents=True); (pkg4 / "specs/auth").mkdir(parents=True); (pkg4 / "specs/changes/c1/specs/auth").mkdir(parents=True)
                    (pkg4 / "src/a.py").write_text("A=1\n"); (pkg4 / "src/b.py").write_text("B=1\n")
                    (pkg4 / "specs/index.md").write_text("# Specs\n- [auth](auth/spec.md)\n")
                    (pkg4 / "specs/auth/spec.md").write_text("# Auth\n\n## Purpose\nAuthentication and token lifecycle.\n\n## Requirements\n\n### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in.\n\n#### Scenario: S\n- **WHEN** x\n- **THEN** y\n")
                    (pkg4 / "specs/changes/c1/proposal.md").write_text("# C1\n\n## Why\nUpdate login token expiry handling cleanly across web session endpoints.\n\n## What changes\n- auth\n\n## Non-goals\n- pay\n\n## Decisions needing sign-off\nNone\n")
                    (pkg4 / "specs/changes/c1/specs/auth/spec.md").write_text("## MODIFIED Requirements\n\n### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in strictly.\n\n#### Scenario: S\n- **WHEN** x\n- **THEN** y\n")
                    (pkg4 / "specs/changes/c1/tasks.md").write_text("## File Plan\n- [Modify] src/a.py\n\n## 1. Impl\n- [ ] 1.1 Do [REQ-AUTH-001] — verify: pytest\n")
                    for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                        subprocess.run(c, cwd=mono4, check=True, capture_output=True)
                    (pkg4 / "src/b.py").write_text("B=2\n")
                    for r_m4 in ("git restore :/packages/web/src/b.py", "git restore :(top)packages/web/src/b.py"):
                        self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"m4_{abs(hash(r_m4))}", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(pkg4), "tool_name": "Bash", "tool_input": {"command": r_m4}}, td / f"g_m4_{abs(hash(r_m4))}"), {}, f"Carbon P1-1 monorepo revert: {r_m4}")
                    # Opus P1-6: multi-group & non-git brace expansion across write commands
                    (pkg4 / "src/auth").mkdir(); (pkg4 / "src/other").mkdir()
                    for p_b4 in ("src/auth/a.py", "src/auth/b.py", "src/auth/x.py", "src/other/a.py", "src/other/x.py", "src/auth/undeclared.py"):
                        (pkg4 / p_b4).write_text("X=1\n")
                    (pkg4 / "specs/changes/c1/tasks.md").write_text("## File Plan\n- [Modify] src/auth/a.py\n- [Modify] src/auth/b.py\n- [Modify] src/auth/x.py\n- [Modify] src/other/a.py\n- [Modify] src/other/x.py\n\n## 1. Impl\n- [ ] 1.1 Do [REQ-AUTH-001] — verify: pytest\n")
                    subprocess.run(["git", "add", "."], cwd=mono4, check=True, capture_output=True)
                    subprocess.run(["git", "commit", "-qm", "br"], cwd=mono4, check=True, capture_output=True)
                    for p_b4 in ("src/auth/a.py", "src/auth/b.py", "src/auth/x.py", "src/other/a.py", "src/other/x.py"):
                        (pkg4 / p_b4).write_text("X=2\n")
                    for ok_br in ("touch src/auth/{a,b}.py", "rm src/auth/{a,b}.py", "sed -i '' 's/1/2/' src/auth/{a,b}.py", "ruff format src/auth/{a,b}.py", "prettier --write src/auth/{a,b}.py", "git restore src/{auth,other}/{a,x}.py"):
                        self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": f"br_{abs(hash(ok_br))}", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(pkg4), "tool_name": "Bash", "tool_input": {"command": ok_br}}, td / f"g_br_{abs(hash(ok_br))}"), {}, f"Opus P1-6 brace allow: {ok_br}")
                    self.assertEqual(self._run_hook({"hook_event_name": "PreToolUse", "session_id": "br_bad", "tool_use_id": "t1", "transcript_path": str(tp_fx), "cwd": str(pkg4), "tool_name": "Bash", "tool_input": {"command": "touch src/auth/{a,undeclared}.py"}}, td / "g_br_bad").get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
                finally:
                    if wt_m.exists():
                        subprocess.run(["rm", "-rf", str(wt_m)], check=False)
            finally:
                if fx.exists():
                    subprocess.run(["rm", "-rf", str(fx)], check=False)


if __name__ == "__main__":
    unittest.main()
