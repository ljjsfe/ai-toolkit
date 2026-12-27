#!/usr/bin/env python3
"""Tests for guard_check.py: safety rules, the three host protocols, and the SessionStart notice."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).with_name("guard_check.py")
sys.path.insert(0, str(HOOK.parent))
import guard_check  # noqa: E402

HOME = str(Path.home())

MUST_BLOCK = [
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
    "rm -rf /*",
    "rm -rf ~/*",
    "rm -rf $HOME/*",
    f"rm -rf {HOME}",
    f"rm -rf {HOME}/*",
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
]

MUST_ALLOW = [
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
    'git commit -m "feat: x" -m "- add retry"',
    'git stash -m "drop"',
    'git stash -m "clear"',
    "sed -i '' 's/X=1/X=2/' src/app.py",
    "sed -i -e 's/X=1/X=2/' -e 's/2/3/' src/app.py",
    'echo ok > "$OUT"',
    "rm -rf packages/web/dist",
    'git commit -m "$(cat <<\'EOF\'\nfix(ui): show "score > threshold" label\nEOF\n)"',
    'git commit -m "$(cat <<\'EOF\'\ndrop; git add -A\nEOF\n)"',
    'gh pr create --body "$(cat <<\'EOF\'\nSummary: a -> b\nEOF\n)"',
    'git commit -Smykey_a -m "signed"',
    "sed -Ei '' 's/X=1/X=2/' src/app.py",
    "cp .env.local.example .env",
    "cp .env.production.example .env.local",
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
    "git add -N .",
    "git add --intent-to-add .",
]


def _env(td: Path) -> dict[str, str]:
    home = td / "home"
    home.mkdir(exist_ok=True)
    who = {f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@t"))}
    return {**os.environ, "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1", **who}


def _run_hook(payload: dict | str, cwd: Path, env: dict[str, str], hook: Path = HOOK) -> dict:
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    r = subprocess.run([sys.executable, str(hook)], cwd=cwd, env=env, input=raw, text=True, capture_output=True, check=True)
    return json.loads(r.stdout) if r.stdout.strip() else {}


def _is_denied(res: dict) -> bool:
    return res.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


class GuardCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.td = Path(tmp.name)
        self.env = _env(self.td)

    def test_destructive_commands_are_denied_and_everyday_ones_are_not(self) -> None:
        subprocess.run(["git", "init", "-qb", "main"], cwd=self.td, env=self.env, check=True)
        for cmd in MUST_BLOCK:
            with self.subTest(block=cmd):
                self.assertIsNotNone(guard_check.deny_reason("Bash", {"command": cmd}, self.td))
        for cmd in MUST_ALLOW:
            with self.subTest(allow=cmd):
                self.assertIsNone(guard_check.deny_reason("Bash", {"command": cmd}, self.td))

    def test_secret_files_are_denied_for_edit_tools(self) -> None:
        for path, denied in ((".env", True), ("certs/server.pem", True), (".env.example", False), (".env.local.example", False)):
            with self.subTest(path=path):
                res = guard_check.deny_reason("Write", {"file_path": path, "content": "A=1"}, self.td)
                self.assertEqual(res is not None, denied)

    def test_spec_workflow_is_left_to_spec_check(self) -> None:
        """Regression: these were denied and each cost a real session a detour without stopping anything wrong."""
        ch = self.td / "specs/changes/c1"
        ch.mkdir(parents=True)
        (ch / "proposal.md").write_text("## Decisions needing sign-off\n- [ ] [DEC-01] x\n", encoding="utf-8")
        (ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n", encoding="utf-8")
        for name, args in (
            ("Edit", {"file_path": "src/not_in_plan.py"}),
            ("Write", {"file_path": "migrations/001.sql"}),
            ("Bash", {"command": "W=/tmp/w; python3 x.py > $W/llm_client.py 2>/dev/null"}),
            ("Bash", {"command": "rm -f ./*.sqlite"}),
        ):
            with self.subTest(args=args):
                self.assertIsNone(guard_check.deny_reason(name, args, self.td))

    def test_three_host_protocols(self) -> None:
        cmd = "git add -A"
        claude = _run_hook({"hook_event_name": "PreToolUse", "cwd": str(self.td), "tool_name": "Bash", "tool_input": {"command": cmd}}, self.td, self.env)
        self.assertTrue(_is_denied(claude))
        codex = _run_hook(
            {"hook_event_name": "PreToolUse", "turn_id": "t", "cwd": str(self.td), "tool_name": "shell", "tool_input": {"command": ["bash", "-lc", cmd]}},
            self.td, self.env,
        )
        self.assertTrue(_is_denied(codex))
        patch = "*** Begin Patch\n*** Update File: .env\n@@\n+A=1\n*** End Patch\n"
        self.assertTrue(_is_denied(_run_hook({"hook_event_name": "PreToolUse", "cwd": str(self.td), "tool_name": "apply_patch", "tool_input": {"input": patch}}, self.td, self.env)))
        for call, want in (
            ({"name": "run_command", "args": {"CommandLine": cmd, "Cwd": str(self.td)}}, "deny"),
            ({"name": "mcp_agy-fast_fast_run_checks", "args": {"commands": [{"command": cmd}]}}, "deny"),
            ({"name": "mcp_agy-fast_fast_apply_edits", "args": {"edits": [{"path": ".env", "hunks": []}]}}, "deny"),
            ({"name": "mcp_agy-fast_fast_apply_edits", "args": {"edits": [{"path": "a.py", "hunks": []}], "verify": cmd}}, "deny"),
            ({"name": "run_command", "args": {"CommandLine": "ls"}}, "allow"),
        ):
            with self.subTest(call=call):
                res = _run_hook({"hookEventName": "PreToolUse", "cwd": str(self.td), "toolCall": call}, self.td, self.env)
                self.assertEqual(res.get("decision"), want)

    def test_bad_input_fails_open(self) -> None:
        self.assertEqual(_run_hook("not json", self.td, self.env), {})
        self.assertEqual(_run_hook({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": None}, self.td, self.env), {})

    def test_session_start_names_active_changes_and_version_lag(self) -> None:
        repo = self.td / "repo"
        ch = repo / "specs/changes/c-api"
        ch.mkdir(parents=True)
        (ch / "proposal.md").write_text("# c\n\n## Decisions needing sign-off\n- [ ] [DEC-01] x\n", encoding="utf-8")
        (ch / "tasks.md").write_text("- [x] 1.1 a\n- [ ] 1.2 b\n", encoding="utf-8")
        out = json.dumps(_run_hook({"hook_event_name": "SessionStart", "cwd": str(repo)}, repo, self.env))
        self.assertIn("c-api (1/2 tasks, 1 open DEC", out)
        agy = _run_hook({"hookEventName": "SessionStart", "cwd": str(repo)}, repo, self.env)
        self.assertIn("c-api", agy["injectSteps"][0]["content"])
        self.assertEqual(_run_hook({"hook_event_name": "SessionStart", "cwd": str(self.td)}, self.td, self.env), {})

        inst = self.td / "installed"
        inst.mkdir()
        for f in (HOOK, *HOOK.parent.parent.glob("_harness_*.py")):
            (inst / f.name).write_bytes(f.read_bytes())
        (inst / "version.json").write_text(json.dumps({"source_repo": str(HOOK.parents[3]), "core_digest": "old"}), encoding="utf-8")
        lag = _run_hook({"hook_event_name": "SessionStart", "cwd": str(self.td)}, self.td, self.env, inst / "guard_check.py")
        self.assertIn("lag source repo", json.dumps(lag))

    def test_reftable_and_files_branch_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            env = _env(td)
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
