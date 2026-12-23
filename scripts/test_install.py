#!/usr/bin/env python3
"""End-to-end tests for install.sh, update.sh, and external.yaml hygiene using isolated HOME."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check  # noqa: E402


def _run(cmd: list[str], home: Path, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["HOME"] = str(home)
    return subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True)


class InstallAndUpdateTests(unittest.TestCase):
    def test_install_all_three_hosts_and_traps_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            # Simulate stale trap skill left in ~/.agents/skills by an older version
            stale_trap = home / ".agents" / "skills" / "python-traps"
            stale_trap.mkdir(parents=True)
            (stale_trap / "SKILL.md").write_text("---\nname: python-traps\n---\nold\n", encoding="utf-8")

            res = _run(["./install.sh", "all", "--apply", "--no-external"], home)
            self.assertEqual(res.returncode, 0, res.stdout + "\n" + res.stderr)

            # Shared store has skills, ZERO *-traps
            agents_skills = home / ".agents" / "skills"
            self.assertTrue((agents_skills / "debugging" / "SKILL.md").is_file())
            self.assertEqual(list(agents_skills.glob("*-traps")), [])

            # Codex owns *-traps in ~/.codex/skills and records them in ~/.codex/.toolkit-manifest.json
            codex_trap = home / ".codex" / "skills" / "python-traps" / "SKILL.md"
            self.assertTrue(codex_trap.is_file())
            codex_manifest = json.loads((home / ".codex" / ".toolkit-manifest.json").read_text(encoding="utf-8"))
            tracked = codex_manifest["skills"] if isinstance(codex_manifest, dict) else codex_manifest
            self.assertIn("python-traps", tracked)

            # Claude & AGY have symlinks to skills, ZERO *-traps
            self.assertTrue((home / ".claude" / "skills" / "debugging").is_symlink())
            self.assertEqual(list((home / ".claude" / "skills").glob("*-traps")), [])
            self.assertTrue((home / ".gemini" / "config" / "skills" / "debugging").is_symlink())
            self.assertEqual(list((home / ".gemini" / "config" / "skills").glob("*-traps")), [])

            # Hooks registered in all three hosts (Stop + PreToolUse)
            claude_settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertTrue(
                any("claim_check.py" in h.get("command", "") for e in claude_settings["hooks"]["Stop"] for h in e.get("hooks", []))
            )
            self.assertTrue(
                any("guard_check.py" in h.get("command", "") for e in claude_settings["hooks"]["PreToolUse"] for h in e.get("hooks", []))
            )
            codex_hooks = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
            self.assertTrue(
                any("claim_check.py" in h.get("command", "") for e in codex_hooks["hooks"]["Stop"] for h in e.get("hooks", []))
            )
            self.assertTrue(
                any("guard_check.py" in h.get("command", "") for e in codex_hooks["hooks"]["PreToolUse"] for h in e.get("hooks", []))
            )
            agy_hooks = json.loads((home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("toolkit-claim-check", agy_hooks)
            self.assertIn("toolkit-guard-check", agy_hooks)
            # Codex trust note emitted when config.toml lacks trust entries
            self.assertIn("Review hooks -> Trust", res.stdout)

            # Fresh install defaults to enforce (no TOOLKIT_GUARD_MODE=warn prefix)
            default_pre_cmds = [h.get("command", "") for e in claude_settings["hooks"]["PreToolUse"] for h in e.get("hooks", [])]
            self.assertFalse(any("TOOLKIT_GUARD_MODE=warn" in c for c in default_pre_cmds))

            # --guard-mode warn updates guard_check command in-place (no duplicate entries)
            res_warn = _run(["./install.sh", "all", "--apply", "--no-external", "--guard-mode", "warn"], home)
            self.assertEqual(res_warn.returncode, 0, res_warn.stdout + "\n" + res_warn.stderr)
            claude_warn = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            pre_cmds = [h.get("command", "") for e in claude_warn["hooks"]["PreToolUse"] for h in e.get("hooks", [])]
            self.assertEqual(len([c for c in pre_cmds if "guard_check.py" in c]), 1)
            self.assertTrue(any("TOOLKIT_GUARD_MODE=warn" in c for c in pre_cmds))

            # Plain reinstall without --guard-mode MUST preserve warn across all 3 hosts!
            res_re = _run(["./install.sh", "all", "--apply", "--no-external"], home)
            self.assertEqual(res_re.returncode, 0, res_re.stdout + "\n" + res_re.stderr)
            claude_re = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertTrue(any("TOOLKIT_GUARD_MODE=warn" in h.get("command", "") for e in claude_re["hooks"]["PreToolUse"] for h in e.get("hooks", [])))
            codex_re = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
            self.assertTrue(any("TOOLKIT_GUARD_MODE=warn" in h.get("command", "") for e in codex_re["hooks"]["PreToolUse"] for h in e.get("hooks", [])))
            agy_re = json.loads((home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
            self.assertTrue(any("TOOLKIT_GUARD_MODE=warn" in h.get("command", "") for e in agy_re["toolkit-guard-check"]["PreToolUse"] for h in e.get("hooks", [])))

            # Switching back to --guard-mode enforce removes TOOLKIT_GUARD_MODE=warn across all 3 hosts
            res_enf = _run(["./install.sh", "all", "--apply", "--no-external", "--guard-mode", "enforce"], home)
            self.assertEqual(res_enf.returncode, 0, res_enf.stdout + "\n" + res_enf.stderr)
            claude_enf = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertFalse(any("TOOLKIT_GUARD_MODE=warn" in h.get("command", "") for e in claude_enf["hooks"]["PreToolUse"] for h in e.get("hooks", [])))

            # Opus P1-1 / Carbon P1-3: Pre-existing untracked / locked skill dir is backed up before overwrite!
            with tempfile.TemporaryDirectory() as tmp2:
                home2 = Path(tmp2)
                existing_skill = home2 / ".agents" / "skills" / "negotiation"
                existing_skill.mkdir(parents=True)
                (existing_skill / "SKILL.md").write_text("user custom negotiation skill\n", encoding="utf-8")
                (home2 / ".agents" / ".skill-lock.json").write_text(
                    json.dumps({"skills": {"negotiation": {"source": "user"}}}), encoding="utf-8"
                )
                res_b = _run(["./install.sh", "claude", "--apply", "--no-external"], home2)
                self.assertEqual(res_b.returncode, 0, res_b.stdout + "\n" + res_b.stderr)
                backups = list((home2 / ".toolkit-backup").glob("*/.agents/skills/negotiation/SKILL.md"))
                self.assertEqual(len(backups), 1)
                self.assertIn("user custom negotiation skill", backups[0].read_text(encoding="utf-8"))

    def test_hooks_lossless_incremental_merge_codex_and_agy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            # Pre-existing Codex hooks.json + config.toml
            codex_dir = home / ".codex"
            codex_dir.mkdir(parents=True)
            (codex_dir / "hooks.json").write_text(
                json.dumps(
                    {
                        "hooks": {
                            "PostToolUse": [{"hooks": [{"type": "command", "command": "impeccable-detect"}]}],
                            "Stop": [{"hooks": [{"type": "command", "command": "other-stop-hook"}]}],
                        }
                    }
                ),
                encoding="utf-8",
            )
            original_toml = "[hooks.state]\n\"impeccable-detect\" = \"trusted\"\n"
            (codex_dir / "config.toml").write_text(original_toml, encoding="utf-8")

            # Pre-existing AGY hooks.json
            agy_dir = home / ".gemini" / "config"
            agy_dir.mkdir(parents=True)
            (agy_dir / "hooks.json").write_text(
                json.dumps({"cmux-antigravity-hook-v2": {"Stop": [{"type": "command", "command": "cmux-notify"}]}}),
                encoding="utf-8",
            )

            res1 = _run(["./install.sh", "all", "--apply", "--no-external"], home)
            self.assertEqual(res1.returncode, 0, res1.stdout + "\n" + res1.stderr)
            res2 = _run(["./install.sh", "all", "--apply", "--no-external"], home)
            self.assertEqual(res2.returncode, 0, res2.stdout + "\n" + res2.stderr)

            # Codex hooks preserved + toolkit added once + config.toml untouched
            codex_hooks = json.loads((codex_dir / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("PostToolUse", codex_hooks["hooks"])
            stop_cmds = [h.get("command", "") for e in codex_hooks["hooks"]["Stop"] for h in e.get("hooks", [])]
            self.assertIn("other-stop-hook", stop_cmds)
            self.assertEqual(sum("claim_check.py" in c for c in stop_cmds), 1)
            pre_cmds = [h.get("command", "") for e in codex_hooks["hooks"].get("PreToolUse", []) for h in e.get("hooks", [])]
            self.assertEqual(sum("guard_check.py" in c for c in pre_cmds), 1)
            self.assertEqual((codex_dir / "config.toml").read_text(encoding="utf-8"), original_toml)

            # AGY hooks preserved + toolkit added
            agy_hooks = json.loads((agy_dir / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("cmux-antigravity-hook-v2", agy_hooks)
            self.assertIn("toolkit-claim-check", agy_hooks)
            self.assertIn("toolkit-guard-check", agy_hooks)

    def test_shared_external_skills_scoped_and_dead_symlinks_pruned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            store = home / ".agents" / "skills"
            for name in ("stray-unregistered", "locked-ext", "last30days"):
                d = store / name
                d.mkdir(parents=True)
                (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test\n---\n# {name}\n", encoding="utf-8")
            (home / ".agents" / ".skill-lock.json").write_text(
                json.dumps({"skills": {"locked-ext": {"source": "example/locked-ext"}}}),
                encoding="utf-8",
            )
            dead = home / ".gemini" / "config" / "skills" / "dead-link"
            dead.parent.mkdir(parents=True)
            dead.symlink_to("/nonexistent/does-not-exist")

            res = _run(["./install.sh", "all", "--apply", "--no-external"], home)
            self.assertEqual(res.returncode, 0, res.stdout + "\n" + res.stderr)

            for skills_dir in (home / ".claude" / "skills", home / ".gemini" / "config" / "skills"):
                self.assertTrue((skills_dir / "locked-ext").is_symlink())
                self.assertTrue((skills_dir / "last30days").is_symlink())
                self.assertFalse((skills_dir / "stray-unregistered").exists())
            self.assertFalse(dead.is_symlink())

    def test_agy_target_does_not_inject_codex_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = _run(["./install.sh", "agy"], Path(tmp))
            self.assertEqual(res.returncode, 0, res.stdout + "\n" + res.stderr)
            self.assertIn("--providers=antigravity", res.stdout)
            self.assertNotIn("--providers=codex,antigravity", res.stdout)

    def test_replace_legacy_protects_hidden_local_terminal_browser_and_locked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            # Lock file + locked skill + untracked legacy skill in ~/.agents/skills
            (home / ".agents" / "skills" / "locked-skill").mkdir(parents=True)
            (home / ".agents" / "skills" / "locked-skill" / "SKILL.md").write_text(
                "---\nname: locked-skill\n---\n", encoding="utf-8"
            )
            (home / ".agents" / "skills" / "legacy-untracked").mkdir(parents=True)
            (home / ".agents" / "skills" / "legacy-untracked" / "SKILL.md").write_text(
                "---\nname: legacy-untracked\n---\n", encoding="utf-8"
            )
            (home / ".agents" / ".skill-lock.json").write_text(
                json.dumps({"skills": {"locked-skill": {}}}), encoding="utf-8"
            )
            # AGY protected items + legacy item
            agy_tb = home / ".gemini" / "config" / "skills" / "terminal-browser"
            agy_tb.mkdir(parents=True)
            (agy_tb / "SKILL.md").write_text("---\nname: terminal-browser\n---\n", encoding="utf-8")
            agy_rules = home / ".gemini" / "config" / "rules"
            agy_rules.mkdir(parents=True)
            (agy_rules / "AGENTS.local.md").write_text("# local\n", encoding="utf-8")
            (agy_rules / ".hidden-rule.md").write_text("# hidden\n", encoding="utf-8")
            (agy_rules / "legacy-rule.md").write_text("# old\n", encoding="utf-8")

            res = _run(["./install.sh", "all", "--apply", "--replace-legacy", "--no-external"], home)
            self.assertEqual(res.returncode, 0, res.stdout + "\n" + res.stderr)

            self.assertTrue((home / ".agents" / ".skill-lock.json").is_file())
            self.assertTrue((home / ".agents" / "skills" / "locked-skill").is_dir())
            self.assertFalse((home / ".agents" / "skills" / "legacy-untracked").exists())
            self.assertTrue(agy_tb.is_dir())
            self.assertTrue((agy_rules / "AGENTS.local.md").is_file())
            self.assertTrue((agy_rules / ".hidden-rule.md").is_file())
            self.assertFalse((agy_rules / "legacy-rule.md").exists())

    def test_expired_trial_refused_by_installer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            home.mkdir()
            repo = tmp_path / "repo"
            repo.mkdir()
            shutil.copy(ROOT / "install.sh", repo / "install.sh")
            (repo / "toolkit" / "rules").mkdir(parents=True)
            (repo / "toolkit" / "rules" / "core.md").write_text("# Core\n", encoding="utf-8")
            (repo / "toolkit" / "hooks" / "claim-check").mkdir(parents=True)
            shutil.copy(
                ROOT / "toolkit" / "hooks" / "claim-check" / "claim_check.py",
                repo / "toolkit" / "hooks" / "claim-check" / "claim_check.py",
            )
            (repo / "toolkit" / "external.yaml").write_text(
                "- name: demo-ext\n  category: engineering\n  repo: https://github.com/example/demo\n"
                "  license: MIT\n  tools: claude\n  optional: true\n  install:\n    - echo ok\n",
                encoding="utf-8",
            )
            (repo / "personal").mkdir()
            marker = tmp_path / "ran.txt"
            (repo / "personal" / "external.yaml").write_text(
                "- name: expired-trial-tool\n  category: engineering\n  repo: https://github.com/example/exp\n"
                "  license: MIT\n  tools: claude\n  status: trial\n  trial_start: 2020-01-01\n"
                "  trial_review_by: 2020-01-15\n  install:\n"
                f"    - touch {marker}\n",
                encoding="utf-8",
            )
            res = _run(["./install.sh", "claude", "--apply"], home, cwd=repo)
            self.assertFalse(marker.exists(), "expired trial command must never auto-install")
            combined = (res.stdout + res.stderr).lower()
            self.assertIn("expired", combined)

    def test_update_sh_flag_args_unknown_flag_and_watermark(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            home.mkdir()
            repo = tmp_path / "repo"
            repo.mkdir()
            shutil.copy(ROOT / "install.sh", repo / "install.sh")
            shutil.copy(ROOT / "update.sh", repo / "update.sh")
            (repo / "toolkit").symlink_to(ROOT / "toolkit")
            (repo / "scripts").symlink_to(ROOT / "scripts")

            # Flag-first invocation (--no-external --yes) succeeds and does NOT write .toolkit-last-update
            res = _run(["./update.sh", "--no-external", "--yes"], home, cwd=repo)
            self.assertEqual(res.returncode, 0, res.stdout + "\n" + res.stderr)
            self.assertFalse((home / ".toolkit-last-update").exists())

            # Unknown flag exits 2
            bad = _run(["./update.sh", "--bogus-flag"], home, cwd=repo)
            self.assertEqual(bad.returncode, 2, bad.stdout + "\n" + bad.stderr)

            # Target-scoped --no-external also does not write .toolkit-last-update
            res_c = _run(["./update.sh", "claude", "--no-external", "--yes"], home, cwd=repo)
            self.assertEqual(res_c.returncode, 0, res_c.stdout + "\n" + res_c.stderr)
            self.assertFalse((home / ".toolkit-last-update").exists())

            # Target after flags (./update.sh --yes --no-external claude) also works
            res_order = _run(["./update.sh", "--yes", "--no-external", "claude"], home, cwd=repo)
            self.assertEqual(res_order.returncode, 0, res_order.stdout + "\n" + res_order.stderr)

            # Carbon P1-5: Missing --guard-mode value exits 2 cleanly (never unbound $1 exit 1)
            miss_ins = _run(["./install.sh", "all", "--guard-mode"], home, cwd=repo)
            self.assertEqual(miss_ins.returncode, 2, miss_ins.stdout + "\n" + miss_ins.stderr)
            self.assertIn("missing value for --guard-mode", miss_ins.stderr)
            miss_upd = _run(["./update.sh", "--guard-mode"], home, cwd=repo)
            self.assertEqual(miss_upd.returncode, 2, miss_upd.stdout + "\n" + miss_upd.stderr)
            self.assertIn("missing value for --guard-mode", miss_upd.stderr)
            bad_upd = _run(["./update.sh", "--guard-mode", "bogus"], home, cwd=repo)
            self.assertEqual(bad_upd.returncode, 2, bad_upd.stdout + "\n" + bad_upd.stderr)

    def test_link_backs_up_colliding_real_user_skill_dir_before_symlinking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            colliding = home / ".claude" / "skills" / "spec"
            colliding.mkdir(parents=True)
            (colliding / "MY_CUSTOM.md").write_text("user custom content\n", encoding="utf-8")

            res = _run(["./install.sh", "claude", "--apply", "--no-external"], home)
            self.assertEqual(res.returncode, 0, res.stdout + "\n" + res.stderr)
            self.assertTrue(colliding.is_symlink())
            backups = list((home / ".toolkit-backup").glob("*/.claude/skills/spec/MY_CUSTOM.md"))
            self.assertEqual(len(backups), 1, f"expected colliding dir backed up, got {backups}")

    def test_external_yaml_and_gitignore_hygiene(self) -> None:
        gitignore_lines = [l.strip() for l in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()]
        self.assertIn("/personal/", gitignore_lines)

        errors: list[str] = []
        entries = check.parse_external_yaml(ROOT / "toolkit" / "external.yaml", errors)
        self.assertEqual(errors, [])
        by_name = {e["name"]: e for e in entries}

        self.assertNotIn("codex-plugin-cc", by_name)

        stack_scoped = (
            "shadcn",
            "ai-sdk",
            "playwright-cli",
            "swiftui-pro",
            "expo",
            "android-skills",
            "stripe",
            "mcp-builder",
        )
        for name in stack_scoped:
            self.assertIn(name, by_name)
            for cmd in by_name[name]["install"]:
                self.assertNotIn(" -g ", f" {cmd} ", f"{name} should not use -g: {cmd}")

        new_optional = (
            "aws-skills",
            "google-cloud-skills",
            "hashicorp-skills",
            "cloudflare-skills",
            "cloudflare-security-audit",
            "gemini-skills",
            "cinetic",
            "ffmpeg-skill",
            "trailofbits-security",
            "skillspector",
        )
        for name in new_optional:
            self.assertIn(name, by_name, f"missing optional external {name}")
            self.assertTrue(by_name[name]["optional"], f"{name} must be optional: true")

    def test_version_manifest_session_start_and_isolated_tmp_home_spec_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "iso_home"
            home.mkdir()
            res = _run(["./install.sh", "all", "--apply", "--no-external"], home)
            self.assertEqual(res.returncode, 0, res.stdout + "\n" + res.stderr)

            # Version manifest written for all 3 hosts + ~/.agents/.toolkit-version.json
            for vp in (
                home / ".agents" / ".toolkit-version.json",
                home / ".claude" / "hooks" / "toolkit" / "version.json",
                home / ".codex" / "hooks" / "toolkit" / "version.json",
                home / ".gemini" / "config" / "hooks" / "toolkit" / "version.json",
            ):
                self.assertTrue(vp.is_file(), f"missing {vp}")
                vdata = json.loads(vp.read_text(encoding="utf-8"))
                self.assertEqual(vdata["source_repo"], str(ROOT.resolve()))
                self.assertTrue(len(vdata["core_digest"]) == 16)
                self.assertEqual(vdata.get("guard_mode"), "enforce")

            # All 3 layered `_harness_*.py` modules deployed alongside hooks across all 3 hosts
            for hdir in (
                home / ".claude" / "hooks" / "toolkit",
                home / ".codex" / "hooks" / "toolkit",
                home / ".gemini" / "config" / "hooks" / "toolkit",
            ):
                for mod_name in ("_harness_common.py", "_harness_git.py", "_harness_shell.py"):
                    self.assertTrue((hdir / mod_name).is_file(), f"missing {mod_name} in {hdir}")

            # `--guard-mode warn` persists `guard_mode: "warn"` into version.json across hosts
            res_w = _run(["./install.sh", "all", "--apply", "--no-external", "--guard-mode", "warn"], home)
            self.assertEqual(res_w.returncode, 0, res_w.stdout + "\n" + res_w.stderr)
            self.assertEqual(json.loads((home / ".claude" / "hooks" / "toolkit" / "version.json").read_text(encoding="utf-8")).get("guard_mode"), "warn")

            # Claude & AGY register SessionStart idempotently; Codex preserves PreToolUse without adding SessionStart
            cl_s = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertTrue(any("guard_check.py" in h.get("command", "") for e in cl_s["hooks"].get("SessionStart", []) for h in e.get("hooks", [])))
            agy_h = json.loads((home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("SessionStart", agy_h["toolkit-guard-check"])
            cx_h = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
            self.assertNotIn("SessionStart", cx_h["hooks"])

            # Carbon P0-1 regression: running installed spec_check.py from a /tmp isolated HOME MUST be ALLOWED by guard_check!
            proj = Path(tmp) / "proj"
            (proj / "specs" / "changes" / "c1").mkdir(parents=True)
            (proj / "specs" / "index.md").write_text("# Specs Index\n", encoding="utf-8")
            spec_installed = home / ".agents" / "skills" / "spec" / "scripts" / "spec_check.py"
            guard_installed = home / ".claude" / "hooks" / "toolkit" / "guard_check.py"
            env = os.environ.copy()
            env["HOME"] = str(home)
            env["TOOLKIT_GUARD_DIR"] = str(Path(tmp) / "gstate")
            p_g = subprocess.run(
                [sys.executable, str(guard_installed)],
                input=json.dumps({
                    "tool_name": "Bash",
                    "tool_input": {"command": f"python3 {spec_installed} validate specs/changes/c1"},
                    "cwd": str(proj),
                    "session_id": "s-iso",
                }),
                text=True, capture_output=True, env=env, check=True,
            )
            self.assertEqual(json.loads(p_g.stdout), {})

            # Single-source digest & HEAD parity between install.sh and _harness_common.py
            sys.path.insert(0, str(ROOT / "toolkit" / "hooks"))
            import _harness_common as hc  # noqa: E402
            vdata_check = json.loads((home / ".claude" / "hooks" / "toolkit" / "version.json").read_text(encoding="utf-8"))
            self.assertEqual(vdata_check["head_sha"], hc.read_git_head_fast(ROOT))
            self.assertEqual(vdata_check["core_digest"], hc.compute_core_digest(ROOT))

            # Default guard receipt dir is isolated inside $HOME/.cache/ai-toolkit/guard-state when TOOLKIT_GUARD_DIR is unset
            subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
            env_no_gdir = {k: v for k, v in os.environ.items() if k != "TOOLKIT_GUARD_DIR"}
            env_no_gdir["HOME"] = str(home)
            p_iso_rec = subprocess.run(
                [sys.executable, str(guard_installed)],
                input=json.dumps({
                    "tool_name": "Read",
                    "tool_input": {"file_path": str(proj / "specs" / "index.md")},
                    "cwd": str(proj),
                    "session_id": "s-home-iso",
                }),
                text=True, capture_output=True, env=env_no_gdir, check=True,
            )
            self.assertEqual(json.loads(p_iso_rec.stdout), {})
            iso_state_dir = home / ".cache" / "ai-toolkit" / "guard-state"
            self.assertTrue(iso_state_dir.is_dir() and any(iso_state_dir.glob("*.json")), f"expected HOME-isolated receipts in {iso_state_dir}")


if __name__ == "__main__":
    unittest.main()
