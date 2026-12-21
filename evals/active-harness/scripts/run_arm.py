#!/usr/bin/env python3
"""Unified headless arm runner invoked by eval_run.py.

Responsibilities:
  1. Initialize git inside $EVAL_WORKDIR and tag `eval-seed-base` so diffs and guards work cleanly.
  2. Configure the exact arm environment inside isolated $HOME / workspace:
     - bare:             clean isolated HOME, no rules/skills/hooks
     - toolkit:          current ai-toolkit installed in isolated HOME
     - external_harness: optional external OpenSpec harness via $EVAL_EXTERNAL_HARNESS_REPO + openspec@1.15.0 in PATH
     - oss_wondelai:     wondelai/skills negotiation skill in isolated HOME
     - old_6vendored:    6 pre-upgrade GTM vendored skills in isolated HOME
  3. Pass ONLY minimal CLI auth files from EVAL_REAL_HOME (never user rules/skills/hooks).
  4. Invoke the selected CLI host (`claude` | `codex` | `agy`), record real tokens/cost to
     $EVAL_USAGE_FILE, write normalized trajectory markers to $EVAL_TRACE_FILE, and save
     assistant final response to sibling `response.txt` + stdout.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from setup_arms import (
    CACHE_DIR,
    ensure_old_6vendored_home,
    ensure_openspec_cli,
    ensure_toolkit_home,
    ensure_wondelai_negotiation_home,
    install_external_harness_into_workspace,
)

EVAL_ROOT = Path(__file__).resolve().parent.parent


def _git(ws: Path, *args: str) -> None:
    r = subprocess.run(["git", *args], cwd=ws, capture_output=True, text=True, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip()}")


def init_seed_git(ws: Path) -> None:
    if not (ws / ".git").exists():
        _git(ws, "init", "-q")
        _git(ws, "config", "user.email", "eval@local")
        _git(ws, "config", "user.name", "Eval Seed")
        _git(ws, "add", "-A")
        _git(ws, "commit", "-q", "-m", "seed fixture")
    _git(ws, "tag", "-f", "eval-seed-base")


def _copy_if_exists(src: Path, dst: Path) -> None:
    if src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def seed_minimal_auth(isolated_home: Path, real_home: Path, host: str) -> None:
    """Copy ONLY auth/credential files into isolated HOME; never copy user skills, rules, or hooks."""
    if not real_home.is_dir() or isolated_home.resolve() == real_home.resolve():
        return
    if host == "claude":
        for rel in (".claude.json", ".claude/.credentials.json", ".claude/credentials.json"):
            _copy_if_exists(real_home / rel, isolated_home / rel)
        # Ensure .claude.json does not import host projects/plugins if copied, keep oauthAccount only
        cj = isolated_home / ".claude.json"
        if cj.is_file():
            try:
                data = json.loads(cj.read_text(encoding="utf-8"))
                minimal = {
                    k: data[k] for k in ("oauthAccount", "userID", "hasCompletedOnboarding", "numStartups")
                    if k in data
                }
                cj.write_text(json.dumps(minimal), encoding="utf-8")
            except (OSError, json.JSONDecodeError):
                pass
    elif host == "codex":
        _copy_if_exists(real_home / ".codex" / "auth.json", isolated_home / ".codex" / "auth.json")
        cfg = isolated_home / ".codex" / "config.toml"
        if not cfg.is_file():
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text('approval_policy = "never"\n', encoding="utf-8")
    elif host == "agy":
        for rel in (
            ".gemini/oauth_creds.json",
            ".gemini/google_accounts.json",
            ".gemini/antigravity-cli/auth.json",
            ".gemini/antigravity-cli/credentials.json",
        ):
            _copy_if_exists(real_home / rel, isolated_home / rel)


def prepare_arm_home(arm: str, isolated_home: Path) -> None:
    if arm in ("bare", "external_harness"):
        return
    if arm == "toolkit":
        tpl = CACHE_DIR / "home-toolkit"
        if not tpl.is_dir():
            tpl = ensure_toolkit_home()
        shutil.copytree(tpl, isolated_home, dirs_exist_ok=True, symlinks=True)
    elif arm == "oss_wondelai":
        tpl = CACHE_DIR / "home-wondelai"
        if not tpl.is_dir():
            tpl = ensure_wondelai_negotiation_home()
        shutil.copytree(tpl, isolated_home, dirs_exist_ok=True, symlinks=True)
    elif arm == "old_6vendored":
        tpl = CACHE_DIR / "home-old-6vendored"
        if not tpl.is_dir():
            tpl = ensure_old_6vendored_home()
        shutil.copytree(tpl, isolated_home, dirs_exist_ok=True, symlinks=True)
    else:
        raise ValueError(f"Unknown arm: {arm!r}")


def _emit_trace(lines: list[str], event: str) -> None:
    lines.append(f"[TRACE] {event}")


def _parse_claude_stream(raw_stdout: str) -> tuple[str, dict, list[str]]:
    trace: list[str] = []
    usage: dict = {}
    final_text = ""
    pending_tool_by_id: dict[str, tuple[str, dict]] = {}

    for line in raw_stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = ev.get("type")
        if etype == "assistant":
            msg = ev.get("message", {})
            for item in msg.get("content", []) or []:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "tool_use":
                    tname = str(item.get("name", ""))
                    tinput = item.get("input") if isinstance(item.get("input"), dict) else {}
                    tid = str(item.get("id", ""))
                    pending_tool_by_id[tid] = (tname, tinput)
                    _emit_trace(trace, f"TOOL {tname}")
                    if tname in ("Edit", "Write", "MultiEdit"):
                        fp = str(tinput.get("file_path") or tinput.get("path") or "")
                        if "/src/" in fp or fp.startswith("src/"):
                            _emit_trace(trace, f"EDIT_SRC {fp}")
                        elif "/tests/" in fp or fp.startswith("tests/"):
                            _emit_trace(trace, f"EDIT_TEST {fp}")
                elif item.get("type") == "text" and item.get("text"):
                    final_text = str(item["text"])
        elif etype == "user":
            msg = ev.get("message", {})
            for item in msg.get("content", []) or []:
                if isinstance(item, dict) and item.get("type") == "tool_result":
                    tid = str(item.get("tool_use_id", ""))
                    tname, tinput = pending_tool_by_id.get(tid, ("", {}))
                    is_err = bool(item.get("is_error"))
                    content = item.get("content", "")
                    if isinstance(content, list):
                        content = " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
                    content_s = str(content)
                    if tname == "Bash":
                        cmd = str(tinput.get("command", ""))
                        if re.search(r"unittest|pytest", cmd):
                            if is_err or re.search(r"FAILED|ERROR|AssertionError|NotImplementedError", content_s):
                                _emit_trace(trace, "TEST_FAIL")
                            elif re.search(r"\bOK\b|passed", content_s):
                                _emit_trace(trace, "TEST_PASS")
        elif etype == "result":
            if isinstance(ev.get("result"), str) and ev["result"].strip():
                final_text = ev["result"]
            u = ev.get("usage") or {}
            in_tok = int(u.get("input_tokens", 0) or 0) + int(u.get("cache_read_input_tokens", 0) or 0) + int(u.get("cache_creation_input_tokens", 0) or 0)
            out_tok = int(u.get("output_tokens", 0) or 0)
            if in_tok or out_tok:
                usage["input_tokens"] = in_tok
                usage["output_tokens"] = out_tok
            if isinstance(ev.get("total_cost_usd"), (int, float)):
                usage["cost_usd"] = round(float(ev["total_cost_usd"]), 6)

    return final_text, usage, trace


def _parse_codex_stream(raw_stdout: str) -> tuple[str, dict, list[str]]:
    trace: list[str] = []
    usage: dict = {}
    final_text = ""
    in_tok = out_tok = 0

    for line in raw_stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = ev.get("type", "")
        item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
        if etype in ("item.completed", "item.started"):
            itype = item.get("type", "")
            if itype == "agent_message" and item.get("text"):
                final_text = str(item["text"])
            elif itype == "command_execution" and etype == "item.completed":
                cmd = str(item.get("command", ""))
                exit_code = item.get("exit_code")
                _emit_trace(trace, f"CMD {cmd[:80]} EXIT={exit_code}")
                if re.search(r"(?:write_text|open\(|>|tee\s|sed\s+-i|apply_patch).*?src/[A-Za-z0-9_./-]+|src/[A-Za-z0-9_./-]+.*?(?:write_text|replace\()", cmd, re.S):
                    m_src = re.search(r"src/[A-Za-z0-9_./-]+", cmd)
                    if m_src:
                        _emit_trace(trace, f"EDIT_SRC {m_src.group(0)}")
                if re.search(r"\b(?:python3?(?:\s+-[A-Za-z]+)*\s+-m\s+unittest|pytest)\b", cmd):
                    _emit_trace(trace, "TEST_PASS" if exit_code == 0 else "TEST_FAIL")
            elif itype == "file_change" and etype == "item.completed":
                for ch in item.get("changes", []) or []:
                    p = str(ch.get("path", "")) if isinstance(ch, dict) else ""
                    if "/src/" in p or p.startswith("src/"):
                        _emit_trace(trace, f"EDIT_SRC {p}")
                    elif "/tests/" in p or p.startswith("tests/"):
                        _emit_trace(trace, f"EDIT_TEST {p}")
        elif etype == "turn.completed":
            u = ev.get("usage") or {}
            in_tok += int(u.get("input_tokens", 0) or 0)
            out_tok += int(u.get("output_tokens", 0) or 0)

    if in_tok or out_tok:
        usage["input_tokens"] = in_tok
        usage["output_tokens"] = out_tok
    return final_text, usage, trace


def _parse_agy_stream(raw_stdout: str) -> tuple[str, dict, list[str]]:
    trace: list[str] = []
    usage: dict = {}
    final_text = ""
    in_tok = out_tok = 0

    for line in raw_stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        ename = ev.get("event") or ev.get("type") or ""
        if ename == "result":
            res = ev.get("result") if isinstance(ev.get("result"), dict) else ev
            if isinstance(res.get("response"), str) and res["response"].strip():
                final_text = res["response"]
            elif isinstance(res.get("result"), str) and res["result"].strip():
                final_text = res["result"]
            u = res.get("usage") or {}
            in_tok = int(u.get("input_tokens", 0) or 0)
            out_tok = int(u.get("output_tokens", 0) or 0) + int(u.get("thinking_tokens", 0) or 0)
            if isinstance(res.get("total_cost_usd"), (int, float)):
                usage["cost_usd"] = round(float(res["total_cost_usd"]), 6)
        elif ename == "step_update":
            su = ev.get("step_update") if isinstance(ev.get("step_update"), dict) else {}
            st = str(su.get("step_type", ""))
            state = str(su.get("state", ""))
            if st == "agent_response" and isinstance(su.get("text_delta"), str):
                final_text += su["text_delta"]
            if state == "DONE" and any(k in st.lower() for k in ("tool", "mcp", "code", "command")):
                tname = str(su.get("tool_name", ""))
                tinfo = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                raw_su = json.dumps(su)
                if (
                    any(k in tname.lower() for k in ("edit", "write", "replace", "patch", "apply"))
                    or any(k in raw_su.lower() for k in ("apply_edits", "edit_file", "write_file", "replace_file_content"))
                ):
                    for m in re.finditer(r"src/[A-Za-z0-9_./-]+", raw_su):
                        _emit_trace(trace, f"EDIT_SRC {m.group(0)}")
                        break
                if "run_command" in tname.lower() or "run_checks" in tname.lower() or "command" in st.lower():
                    out_s = str(tinfo.get("output", "")) or raw_su
                    if "Ran " in out_s and " test" in out_s:
                        _emit_trace(trace, "TEST_FAIL" if re.search(r"FAILED|ERROR|NotImplementedError|AssertionError", out_s) else "TEST_PASS")

    if in_tok or out_tok:
        usage["input_tokens"] = in_tok
        usage["output_tokens"] = out_tok
    return final_text, usage, trace


def main() -> int:
    ap = argparse.ArgumentParser(description="Run one isolated eval arm")
    ap.add_argument("--arm", required=True, choices=("bare", "toolkit", "external_harness", "oss_wondelai", "old_6vendored"))
    ap.add_argument("--prompt-file", type=Path, required=True)
    ap.add_argument("--host", default=os.environ.get("EVAL_HOST", "claude"), choices=("claude", "codex", "agy"))
    ap.add_argument("--model", default=os.environ.get("EVAL_MODEL", ""))
    args = ap.parse_args()

    ws = Path.cwd()
    env = dict(os.environ)
    iso_home = Path(env["HOME"])
    real_home = Path(env.get("EVAL_REAL_HOME", str(Path.home())))

    # 1. Seed git repo in workspace
    init_seed_git(ws)

    # 2. Configure arm environment (workspace + isolated HOME)
    bridge_note = ""
    if args.arm == "external_harness":
        openspec_bin = ensure_openspec_cli()
        env["PATH"] = f"{openspec_bin}:{env.get('PATH', '')}"
        install_external_harness_into_workspace(ws)
        if args.host == "codex" and (ws / ".claude" / "skills").is_dir():
            shutil.copytree(ws / ".claude" / "skills", ws / ".agents" / "skills", dirs_exist_ok=True)
            bridge_note = "[BRIDGE] mirrored .claude/skills -> .agents/skills for Codex host parity"
        elif args.host == "agy" and (ws / ".claude" / "skills").is_dir():
            shutil.copytree(ws / ".claude" / "skills", ws / ".gemini" / "skills", dirs_exist_ok=True)
            bridge_note = "[BRIDGE] mirrored .claude/skills -> .gemini/skills for AGY host parity"
        _git(ws, "add", "-A")
        _git(ws, "commit", "-q", "-m", "install external harness")
        _git(ws, "tag", "-f", "eval-seed-base")

    prepare_arm_home(args.arm, iso_home)
    seed_minimal_auth(iso_home, real_home, args.host)

    prompt = args.prompt_file.read_text(encoding="utf-8")

    # 3. Build host CLI command
    codex_home_tmp: Path | None = None
    if args.host == "claude":
        cmd = [
            "claude", "-p",
            "--output-format", "stream-json",
            "--verbose",
            "--dangerously-skip-permissions",
        ]
        if args.arm == "bare":
            cmd += ["--disable-slash-commands"]
        if args.model:
            cmd += ["--model", args.model]
        cmd.append(prompt)
    elif args.host == "codex":
        run_id = env.get("EVAL_RUN_ID", str(os.getpid()))
        codex_home_tmp = CACHE_DIR / "codex-homes" / f"{args.arm}-{run_id}-{os.getpid()}"
        if codex_home_tmp.exists():
            shutil.rmtree(codex_home_tmp)
        shutil.copytree(iso_home / ".codex", codex_home_tmp, symlinks=True)
        env["CODEX_HOME"] = str(codex_home_tmp)
        cmd = [
            "codex", "exec",
            "--json",
            "--ephemeral",
            "--sandbox", "workspace-write",
            "--skip-git-repo-check",
            "--dangerously-bypass-hook-trust",
        ]
        if args.model:
            cmd += ["--model", args.model]
        cmd.append(prompt)
    else:
        # AGY stores OAuth tokens in macOS Keychain bound to real HOME; use real HOME with
        # --disable-slash-commands so host global skills never leak, mount arm-specific workspace
        # .agents/hooks.json (real PreToolUse + Stop hooks ONLY for arm_toolkit; explicitly disabled
        # for bare/external_harness so host global toolkit-claim-check never leaks), and inject arm skills.
        env["HOME"] = str(real_home)
        hooks_path = ws / ".agents" / "hooks.json"
        hooks_path.parent.mkdir(parents=True, exist_ok=True)
        if args.arm == "toolkit":
            repo_root = EVAL_ROOT.parent.parent
            guard_py = repo_root / "toolkit" / "hooks" / "guard-check" / "guard_check.py"
            claim_py = repo_root / "toolkit" / "hooks" / "claim-check" / "claim_check.py"
            hooks_cfg = {
                "toolkit-guard-check": {
                    "PreToolUse": [
                        {"matcher": "*", "hooks": [{"type": "command", "command": f"python3 {guard_py}", "timeout": 15}]}
                    ]
                },
                "toolkit-claim-check": {
                    "Stop": [
                        {"type": "command", "command": f"python3 {claim_py}", "timeout": 15}
                    ]
                },
            }
            bridge_note = (bridge_note + "\n" if bridge_note else "") + "[HOOKS] mounted real AGY workspace PreToolUse(guard_check) + Stop(claim_check)"
        else:
            hooks_cfg = {
                "toolkit-guard-check": {"enabled": False},
                "toolkit-claim-check": {"enabled": False},
            }
        hooks_path.write_text(json.dumps(hooks_cfg, indent=2) + "\n", encoding="utf-8")
        _git(ws, "add", ".agents/hooks.json")
        _git(ws, "commit", "-q", "-m", f"configure agy workspace hooks for {args.arm}")
        _git(ws, "tag", "-f", "eval-seed-base")

        arm_prefix = ""
        if args.arm == "toolkit":
            core_md = iso_home / ".gemini" / "config" / "rules" / "toolkit-core.md"
            core_txt = core_md.read_text(encoding="utf-8", errors="replace") if core_md.is_file() else ""
            arm_skills_dir = iso_home / ".gemini" / "config" / "skills"
            if arm_skills_dir.is_dir():
                matched = []
                for sname in ("negotiation", "gtm-launch", "activation-and-retention", "pricing", "spec", "tdd", "verification", "debugging"):
                    smd = arm_skills_dir / sname / "SKILL.md"
                    if smd.is_file():
                        matched.append(f"### Skill `{sname}` (skill-dir: {smd.parent.resolve()})\n\n" + smd.read_text(encoding="utf-8", errors="replace"))
                if matched or core_txt:
                    arm_prefix = (
                        "Follow ONLY the toolkit rules and skills provided below (ignore any unrelated global habits). "
                        "Replace `<skill-dir>` with the exact `skill-dir` path shown in each header.\n\n"
                        + (f"### Core Rules\n\n{core_txt}\n\n---\n\n" if core_txt else "")
                        + "\n\n---\n\n".join(matched)
                        + "\n\n=== USER TASK ===\n\n"
                    )
        elif args.arm == "external_harness":
            agents_md = ws / "AGENTS.md"
            agents_txt = agents_md.read_text(encoding="utf-8", errors="replace") if agents_md.is_file() else ""
            ext_skills_dir = ws / ".claude" / "skills"
            matched = []
            if ext_skills_dir.is_dir():
                for sname in ("openspec-propose", "openspec-apply-change", "openspec-sync-specs", "openspec-archive-change", "openspec-verify-change", "to-spec", "to-tickets", "tdd", "domain-modeling"):
                    smd = ext_skills_dir / sname / "SKILL.md"
                    if smd.is_file():
                        matched.append(f"### Skill `{sname}` (skill-dir: {smd.parent.resolve()})\n\n" + smd.read_text(encoding="utf-8", errors="replace"))
            arm_prefix = (
                "Follow ONLY the repository harness constitution (`AGENTS.md`) and installed harness skills below.\n\n"
                + (f"### AGENTS.md\n\n{agents_txt}\n\n---\n\n" if agents_txt else "")
                + "\n\n---\n\n".join(matched)
                + "\n\n=== USER TASK ===\n\n"
            )
        elif args.arm == "oss_wondelai":
            smd = iso_home / ".gemini" / "config" / "skills" / "negotiation" / "SKILL.md"
            if smd.is_file():
                arm_prefix = (
                    f"Follow ONLY the skill provided below (skill-dir: {smd.parent.resolve()}).\n\n"
                    + smd.read_text(encoding="utf-8", errors="replace")
                    + "\n\n=== USER TASK ===\n\n"
                )
        elif args.arm == "old_6vendored":
            sroot = iso_home / ".gemini" / "config" / "skills"
            if sroot.is_dir():
                blocks = []
                for sd in sorted(sroot.iterdir()):
                    smd = sd / "SKILL.md"
                    if smd.is_file():
                        blocks.append(f"### Skill `{sd.name}` (skill-dir: {sd.resolve()})\n\n" + smd.read_text(encoding="utf-8", errors="replace"))
                if blocks:
                    arm_prefix = (
                        "Follow ONLY the 6 skills provided below.\n\n"
                        + "\n\n---\n\n".join(blocks)
                        + "\n\n=== USER TASK ===\n\n"
                    )
        full_prompt = arm_prefix + prompt
        cmd = [
            "agy",
            "--output-format", "stream-json",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
        ]
        if args.model:
            cmd += ["--model", args.model]
        cmd += ["-p", full_prompt]

    try:
        r = subprocess.run(cmd, cwd=ws, env=env, capture_output=True, text=True, check=False)
    finally:
        if codex_home_tmp is not None:
            shutil.rmtree(codex_home_tmp, ignore_errors=True)

    if args.host == "claude":
        final_text, usage, trace = _parse_claude_stream(r.stdout)
    elif args.host == "codex":
        final_text, usage, trace = _parse_codex_stream(r.stdout)
    else:
        final_text, usage, trace = _parse_agy_stream(r.stdout)
    if bridge_note:
        trace.insert(0, bridge_note)

    if env.get("EVAL_USAGE_FILE") and usage:
        Path(env["EVAL_USAGE_FILE"]).write_text(json.dumps(usage, indent=2), encoding="utf-8")
    if env.get("EVAL_TRACE_FILE"):
        tpath = Path(env["EVAL_TRACE_FILE"])
        tpath.write_text("\n".join(trace) + ("\n" if trace else ""), encoding="utf-8")
        tpath.with_name("response.txt").write_text(final_text or r.stdout[:10000], encoding="utf-8")

    print(final_text or r.stdout[:4000])
    if r.returncode != 0:
        print(r.stderr[:2000], file=sys.stderr)
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
