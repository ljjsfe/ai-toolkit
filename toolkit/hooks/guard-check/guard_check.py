#!/usr/bin/env python3
"""PreToolUse safety guard and SessionStart notice (Claude Code, Codex, Antigravity).

PreToolUse denies everyday destructive mistakes: bulk `git add` / `commit -a`, force-pushing or
deleting `main`/`master`, discarding the working tree, catastrophic `rm`, `docker compose down -v`,
destructive SQL, and writes to `.env*` / private keys (rules: `_harness_shell.check_rule1_shell`).
SessionStart names the active spec changes and says when the installed hooks lag their source repo.

Spec workflow rules are not enforced here; `../README.md` says which ones `spec_check.py` can check
and which have no check. Fails open.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
for _cand in (_THIS_DIR, _THIS_DIR.parent):
    if (_cand / "_harness_common.py").is_file():
        if str(_cand) not in sys.path:
            sys.path.insert(0, str(_cand))
        break

from _harness_common import (  # noqa: E402
    EXEC_TOOLS,
    command_of,
    edited_paths,
    find_managed_root,
    is_antigravity,
    is_mcp_apply_edits,
    is_mcp_run_checks,
    load_spec_check,
    parse_args,
    safe_is_dir,
    safe_read_text,
    tool_cwd,
)
from _harness_git import compute_core_digest  # noqa: E402
from _harness_shell import check_rule1_shell, is_secret_path  # noqa: E402


def _shell_commands(name: str, args: object, base_cwd: Path) -> list[tuple[str, Path]]:
    parsed = parse_args(args)
    cwd = tool_cwd(parsed, base_cwd)
    if name in EXEC_TOOLS:
        return [(command_of(parsed) or "", cwd)]
    if not isinstance(parsed, dict):
        return []
    if is_mcp_apply_edits(name):
        return [(str(parsed.get("verify") or ""), cwd)]
    if is_mcp_run_checks(name) and isinstance(parsed.get("commands"), list):
        return [(str(c.get("command") or ""), tool_cwd(c, cwd)) for c in parsed["commands"] if isinstance(c, dict)]
    return []


def deny_reason(name: str, args: object, cwd: Path) -> str | None:
    for cmd, cmd_cwd in _shell_commands(name, args, cwd):
        reason = check_rule1_shell(cmd, cmd_cwd) if cmd.strip() else None
        if reason:
            return reason
    for path in edited_paths(name, args):
        if is_secret_path(path):
            return f"Blocked: direct modification of secret/credential file `{Path(path).name}`."
    return None


# ---- SessionStart --------------------------------------------------------------------------

def _version_lag() -> str | None:
    try:
        meta = json.loads(safe_read_text(_THIS_DIR / "version.json"))
    except json.JSONDecodeError:
        return None
    source, installed = Path(str(meta.get("source_repo") or "")), str(meta.get("core_digest") or "")
    if not installed or not source.is_absolute() or not safe_is_dir(source):
        return None
    current = compute_core_digest(source)
    if current == installed:
        return None
    return (
        f"[ai-toolkit] Installed hooks lag source repo ({source.name}: {installed} -> {current}). "
        "Run `./install.sh all --apply --no-external` in the toolkit repo to update."
    )


def _active_changes(cwd: Path) -> str | None:
    root = find_managed_root(cwd)
    spec_check = load_spec_check() if root else None
    if spec_check is None:
        return None
    changes = spec_check.repo_status(root, include_worktrees=False).get("active_changes") or []
    items = []
    for ch in changes[:3]:
        item = f"{ch.get('slug')} ({ch.get('tasks_done', 0)}/{ch.get('tasks_total', 0)} tasks"
        if ch.get("open_decisions"):
            item += f", {ch['open_decisions']} open DEC"
        if ch.get("has_handoff") and ch.get("handoff_path"):
            item += f", handoff: {ch['handoff_path']}"
        items.append(item + ")")
    if not items:
        return None
    more = f" (+{len(changes) - 3} more)" if len(changes) > 3 else ""
    return f"[ai-toolkit] Active change(s): {'; '.join(items)}{more}"


def session_start(cwd: Path, is_agy: bool) -> dict:
    lines = []
    for part in (_version_lag, lambda: _active_changes(cwd)):
        try:
            line = part()
        except Exception:  # one failing notice must not hide the other
            line = None
        if line:
            lines.append(line)
    if not lines:
        return {}
    msg = "\n".join(lines)
    if is_agy:
        return {"injectSteps": [{"type": "systemMessage", "content": msg, "metadata": {"user_markdown": msg}}]}
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": msg}}


def evaluate(payload: dict) -> dict:
    is_agy = is_antigravity(payload)
    cwd = Path(str(payload.get("cwd") or (payload.get("workspacePaths") or [None])[0] or Path.cwd()))
    if (payload.get("hookEventName") or payload.get("hook_event_name")) == "SessionStart":
        return session_start(cwd, is_agy)
    if is_agy:
        call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        reason = deny_reason(str(call.get("name") or ""), call.get("args"), cwd)
        return {"decision": "deny", "reason": reason} if reason else {"decision": "allow"}
    reason = deny_reason(str(payload.get("tool_name") or ""), payload.get("tool_input"), cwd)
    if not reason:
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def main() -> int:
    is_agy = False
    try:
        payload = json.load(sys.stdin)
        if isinstance(payload, dict):
            is_agy = is_antigravity(payload)
            print(json.dumps(evaluate(payload)))
    except Exception:  # fail open: a broken hook must never trap the session
        if is_agy:
            print(json.dumps({"decision": "allow"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
