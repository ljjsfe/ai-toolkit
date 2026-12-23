#!/usr/bin/env python3
"""Stop hook: block completion claims made after editing files without running verification,
and enforce Active Harness spec/audit/sync/ground-truth git reconciliation.

Fires when, in the current turn, the assistant edited or wrote workspace files, ran no
real verification command (or browser tool) after the last edit, and its final message claims
success. Also reconciles disk & session commits against File Plan, living specs, metadata,
and [DRAIN-ONLY] ratchets. Blocks once per stop and fails open on malformed input.

Supports Claude Code, Antigravity (agy), and Codex Stop hook payloads and transcripts.
"""
from __future__ import annotations

import ast
import glob
import hashlib
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import unicodedata
from functools import lru_cache
from pathlib import Path

_HOOK_DIR = Path(__file__).resolve().parent
for _mod_dir in (str(_HOOK_DIR), str(_HOOK_DIR.parent)):
    if _mod_dir not in sys.path:
        sys.path.insert(0, _mod_dir)
import _harness_common as _hc  # noqa: E402
from _harness_common import (  # noqa: E402
    BACKUP_SUFFIXES,
    CAPTURE_SUFFIXES,
    DOC_SUFFIXES,
    EDIT_TOOLS,
    EPHEMERAL_ARTIFACT_BASENAME_RE,
    EPHEMERAL_CLEANUP_DIRS,
    EXEC_TOOLS as RUN_TOOLS,
    FAILED_OUTPUT_RE,
    HEREDOC_INTERPRETER_RE,
    HOOK_DENY_OUTPUT_RE,
    INPUT_REDIRECT_RE,
    INTERPRETER_PROGS_RE,
    LIVING_SPEC_PATH_RE,
    PATCH_FILE_RE,
    REDIRECT_RE,
    ROOT_BUILD_ARTIFACT_DIRS,
    RUN_TOOL_PREFIXES,
    SCRATCH_TARGET_RE,
    SHELL_PROGS,
    UNCHECKED_DEC_RE,
    _change_declared_files,
    _change_phase,
    _collect_failed_call_ids,
    _command_of,
    _discover_active_change_dirs,
    _effective_capture_prog,
    _emergency_active,
    _entry_is_failed as _result_failed,
    _expand_braces,
    _expand_tilde,
    _extract_codex_exec_calls,
    _extract_git_head_revert_paths_from_tokens,
    _extract_nested_shell_scripts,
    _file_plan_matches,
    _file_sha256,
    _find_managed_root_for_path as _find_managed_root,
    _git_dir_path,
    _git_dirty_files,
    _git_in_progress_op,
    _git_ls_tree_ref,
    _git_show_ref,
    _git_subcommand_with_cwd,
    _git_toplevel_prefix,
    _git_unmerged_files,
    _is_antigravity,
    _is_managed_repo_dir as _is_managed_repo,
    _is_mcp_apply_edits,
    _is_mcp_run_checks,
    _is_output_capture_redirect,
    _is_production_source,
    _is_structural_boundary,
    _is_truthy_flag,
    _is_user_prompt,
    _load_spec_check,
    _load_transcript_entries as _entries,
    _non_flag_args,
    _parse_args,
    _parse_heredocs,
    _parse_yaml_simple_exact,
    _read_receipt,
    _receipt_dir,
    _receipt_path,
    _resolve_agy_transcript,
    _resolve_codex_transcript,
    _safe_resolve,
    _shlex_tokens,
    _split_segments as split_segments,
    _split_segments_with_scopes as split_segments_with_scopes,
    _strip_dot_slash,
    _strip_markdown_fences,
    _strip_quoted_text as _strip_quoted,
    _strip_shell_wrappers as _strip_shell_wrappers_and_keywords,
    _targets_from_patch_file,
    _tool_cwd,
    _write_receipt,
    extract_python_ast_info,
    log_guard_warning,
    read_guard_mode,
)

# ---- Stop-specific declarative regexes & policy messages -----------------------------------

FIXED_ADJECTIVE_NOUNS = (
    r"width|height|size|header|footer|nav|navbar|sidebar|position|positioning|"
    r"layout|point|rate|income|interval|length|offset|buffer|seed|cost|price|"
    r"window|column|row|top|bottom|left|right"
)
CLAIM = re.compile(
    rf"\bfixed\b(?!-[a-z]|\s+({FIXED_ADJECTIVE_NOUNS})\b)"
    r"|\b(works now|is working|all (tests )?pass(ed|ing|es)?|tests (now )?pass(ed|ing|es)?|"
    r"(successfully )?deployed (to|successfully)|verified|ready to (merge|ship)|"
    r"all done|it'?s done|is done|(is|are|been|now) resolved|"
    r"(is|are|now|changes|implementation|work|task|migration|refactor|archive|merge) (now )?complete|"
    r"(everything|it|all|this|that) works|all working)\b"
    r"|\b(done|deployed)\s*([.!,:;—–-]|$)"
    r"|(完成了|已完成|全部完成|修好了|已修复|修复完成|改好了|写好了|搞定|测试通过|测试已通过|都通过|部署好了|已部署|"
    r"完毕|已解决|解决了|已经好了|没问题了|已修改|修改好了|已实现|实现好了|已上线)",
    re.IGNORECASE,
)
NEGATION_EN = re.compile(
    r"\b(not|never|no|cannot|without|if|once|when|until|whether)\b|n't\b",
    re.IGNORECASE,
)
NEGATION_ZH = re.compile(r"[没未不尚若如]")
CLAUSE_SPLIT = re.compile(r"[.!?;:,\n—–。！？；：，、]")

SUBAGENT_TOOLS = frozenset({
    "Agent", "Task", "SendMessage",
    "invoke_subagent", "send_message", "swarm",
    "spawn_agent", "subagent", "dispatch_agent",
})

CHANGE_SPEC_PATH_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/\s'\"]+)(?:/|$)")
CHANGE_SPEC_REL_RE = re.compile(r"^(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/\s'\"]+)(?:/|$)")
CHANGE_DELTA_SPEC_PATH_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))[^/\s'\"]+/specs/.+/spec\.md$")
CHANGE_DELTA_SPEC_REL_RE = re.compile(r"^(?:openspec/|specs/)?changes/(?!archive(?:/|$))[^/\s'\"]+/specs/.+/spec\.md$")
CHANGE_MEMORY_PATH_RE = re.compile(
    r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))[^/\s'\"]+/(?:handoff\.md$|learnings\.md$|workers(?:/|$))"
)
CHANGE_MEMORY_REL_RE = re.compile(
    r"^(?:openspec/|specs/)?changes/(?!archive(?:/|$))[^/\s'\"]+/(?:handoff\.md$|learnings\.md$|workers(?:/|$))"
)
CHANGE_ARCHIVE_PATH_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/")
LIVING_SPEC_REL_FALLBACK_RE = re.compile(r"(?:^|/)(?:openspec/)?specs/(?!changes(?:/|$))(?:[^/\s'\"]+/)*spec\.md$")
ALL_REDIR_STRIP_RE = re.compile(r"""(?:\d+)?(?:&>>?|>>?|<>|<&|>&|<)\s*(?:"[^"]*"|'[^']*'|[^\s|&;<>'"]+)""")

HIGH_SIGNAL_SYNC_RE = re.compile(
    r"(?:^|/)(?:config|rules|rules-source)/|golden|(?:^|/)openapi[^/]*$|\.(?:proto|graphql)$|"
    r"(?:^|/)[^/]*register[^/]*\.md$|(?:^|/)issue-tracker\.md$",
    re.I,
)
SPEC_SYNC_EXEMPT_RE = re.compile(
    r"\bno\s+spec\s+delta\b|\bspec\s+unchanged\b|未改对外行为|纯实现修复",
    re.I,
)

# Non-Python inline-script fallback (Python always uses exact stdlib `ast.parse` via `_harness_common`)
SCRIPT_WRITE_RE = re.compile(
    r"""\b(?:writeFileSync|writeFile|appendFileSync|appendFile|unlinkSync|rmSync|renameSync|copyFileSync|cpSync)\s*\(|"""
    r"""\bfs\.(?:write|rm|unlink|rename|copyFile|cp)\s*\("""
)
SCRIPT_LITERAL_WRITE_PATTERNS = (
    re.compile(r"""\b(?:writeFileSync|writeFile|appendFileSync|appendFile|unlinkSync|rmSync)\s*\(\s*['"]([^'"]+)['"]"""),
    re.compile(r"""\bfs\.(?:writeFileSync|writeFile|rmSync|rm|unlinkSync|unlink)\s*\(\s*['"]([^'"]+)['"]"""),
)
SCRIPT_TWO_ARG_DEST_PATTERNS = (
    re.compile(r"""\bfs\.(?:renameSync|rename|copyFileSync|copyFile|cpSync|cp)\s*\(\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]+)['"]"""),
)
DYNAMIC_SCRIPT_WRITE_RE = re.compile(
    r"""\b(?:writeFileSync|writeFile|appendFileSync|appendFile|unlinkSync|rmSync|fs\.(?:rm|unlink))\s*\(\s*(?!['"])|"""
    r"""\bfs\.(?:renameSync|rename|copyFileSync|copyFile|cpSync|cp)\s*\([^)]*,\s*(?!['"])"""
)
INTERPRETER_SEG_RE = re.compile(
    r"^\s*(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*)(?:(?:sudo|env|command|nohup|time|nice)\s+)*"
    r"(?:python(?:\d+(?:\.\d+)*)?|node|perl|ruby|php|osascript)\b.*\s-(?:[A-Za-z]*[ceE]|r|-)\b",
    re.S,
)

# Universal structural pass/failure markers ONLY used when a command masks its real exit code (`| tail`, `|| true`, `; ...`)
MASKED_TEST_FAILURE_RE = re.compile(
    r"(?m)(?:^FAILED(?:\s|\(|:|$)|^FAIL(?:\s|:|$)|\b[1-9]\d*\s+failed\b|\b[1-9]\d*\s+failing\b|"
    r"\b[1-9]\d*\s+errors?\b|^\s*#\s*fail\s+[1-9]\d*\b|^\s*[1-9]\d*\s+fail\b|^\s*not ok\s+\d+\b|"
    r"\berror TS\d+\b|\berror\[E\d+\]|Traceback \(most recent call last\)|AssertionError:|"
    r"ERRORS\s*\(|npm ERR!|\b(?:TEST|BUILD)\s+FAILED\b|\bFailed!\s*-|\bSome\s+tests\s+failed\b|"
    r"Command failed|exit status [1-9]|EXIT_CODE=[1-9]|"
    r"^\s*(?:[Ee][Xx][Ii][Tt](?:\s+[Cc][Oo][Dd][Ee])?)\s*[=:]\s*[1-9]\d*\s*$|"
    r"\bpanic:|\b(?:build|compilation) failed\b|^\s*Error:)"
)
MASKED_TEST_PASS_RE = re.compile(
    r"(?m)(?:^OK(?:\s|\(|$)|^ok\s+\S|\b\d+\s+[Pp]ass(?:ed|ing)\b|^\s*[1-9]\d*\s+pass\b|"
    r"\b0\s+[Ff]ail(?:ed|ures?)?\b|\b0\s+[Ee]rrors?\b|^\s*#\s*pass\s+[1-9]\d*\b|^\s*#\s*fail\s+0\b|"
    r"^PASS(?:\s|$)|\bPASSED\b|\bPassed!\s*-|test result:\s*ok\b|All checks passed|\bAll\s+tests\s+passed\b|"
    r"\b100%\s+tests\s+passed\b|Success:\s*no issues|Tests:\s+\d+\s+passed|"
    r"\bbuilt in \d|\bCompiled successfully\b|\bSuccessfully compiled\b|"
    r"\bBUILD SUCCESS(?:FUL)?\b|\b(?:TEST|BUILD)\s+SUCCEEDED\b|"
    r"\bApply\s+complete!|\bNo\s+changes\.|"
    r"\bFinished\s+`?(?:dev|release|test|bench)\b|\bDone in \d|\bRoute \(app\)\b)"
)
_EMPTY_OUTPUT_PLACEHOLDERS = frozenset({
    "(bash completed with no output)",
    "(no content)",
    "(no output)",
})
SILENT_VERIFY_PROGS = frozenset({
    "tsc", "eslint", "ruff", "mypy", "pyright", "flake8", "pylint", "biome", "oxlint", "stylelint",
    "shellcheck", "hadolint", "black", "isort", "gofmt", "prettier",
})
_NON_VERIF_PROGS = frozenset({
    "ls", "ll", "cat", "head", "tail", "less", "more", "grep", "rg", "ag", "find", "fd",
    "pwd", "echo", "printf", "wc", "which", "type", "file", "stat", "tree", "du", "df",
    "env", "printenv", "date", "whoami", "id", "groups", "uname", "hostname", "cd", "pushd", "popd",
    "true", "false", ":", "mkdir", "chmod", "chown", "sleep", "[", "[[", "test",
    "export", "unset", "alias", "unalias", "set", "history", "clear", "tput",
    "basename", "dirname", "realpath", "readlink", "ps", "top", "uptime", "free", "nproc", "lsof",
})
_NON_VERIF_GIT_SUBS = frozenset({
    "status", "diff", "log", "show", "branch", "remote", "rev-parse", "ls-files", "blame",
    "add", "stage", "commit", "switch", "reset", "tag", "stash", "config", "fetch", "pull", "push",
})
_JS_PKG_NON_VERIF_SUBS = frozenset({
    "install", "i", "add", "remove", "rm", "uninstall", "ci", "update", "up", "upgrade",
    "init", "link", "unlink", "config", "login", "logout", "whoami", "cache", "prune", "list", "ls", "outdated",
})
_PY_PKG_NON_VERIF_SUBS = frozenset({
    "install", "uninstall", "download", "wheel", "list", "show", "freeze", "cache", "config",
    "add", "remove", "sync", "lock", "venv", "pip", "self", "env", "update",
})
_SYS_PKG_MGRS = frozenset({"brew", "apt", "apt-get", "apk", "yum", "dnf", "pacman"})
_HOST_FLAG_PROGS = frozenset({
    "psql", "mysql", "mariadb", "redis-cli", "ssh", "scp", "sftp", "curl",
    "pg_isready", "mongosh", "mongo", "nc", "telnet", "ping", "rsync", "sqlite3",
})
_PKG_MGR_VALUE_FLAGS = frozenset({
    "-C", "--dir", "--prefix", "--filter", "-F", "--workspace", "-w", "--cwd",
})

SPEC_VALIDATE_REASON = (
    "You edited change spec artifact(s) under `changes/<slug>/` this turn without running "
    "`spec_check.py validate` after the last spec edit. Run `spec_check.py validate` before claiming completion."
)
LIVING_SPEC_AUDIT_REASON = (
    "You edited living spec file(s) (`specs/<cap>/spec.md`) directly this turn without running "
    "`spec_check.py audit` (and `check_indexes.py` when `index.md` exists) after the last edit. "
    "Run the living-spec audit before claiming completion."
)
OPEN_DEC_REASON = (
    "You edited production source files while an active `changes/<slug>/proposal.md` still has "
    "unchecked `[DEC-NN]` sign-off item(s). Halt and obtain human sign-off before claiming completion."
)
ARCHIVE_AUDIT_REASON = (
    "You merged or archived a spec change this turn without running post-merge `spec_check.py audit` "
    "(and `check_indexes.py` when `index.md` exists). Run the post-merge audit before claiming completion."
)
SPEC_SYNC_REASON = (
    "You modified multiple production source files (or production code alongside rules/config/contracts/"
    "golden cases/registers, or across 3+ consecutive unsynced code turns) while an active spec-bearing change exists, "
    "without updating `changes/<slug>/specs/**/spec.md` or running `spec_check.py drift`. Sync the delta spec, run "
    "`spec_check.py drift`, or state explicitly why no spec update is needed (`no spec delta`, `spec unchanged`, "
    "`未改对外行为`, `纯实现修复`; citing `[REQ-...]` alone does not exempt spec-drift checks)."
)
REVIEW_REPORT = re.compile(r"spec conformance|findings \(standards\)|^\s*findings\s*:", re.I | re.M)
SEVERE_FINDING = re.compile(r"\bP[01]\b")
REVIEW_REASON = (
    "This code review reports a P0/P1 finding, but no independent subagent was dispatched this turn "
    "to refute it (code-review iron law 6). Give each P0/P1 to a fresh subagent with the finding, the "
    "cited rule and the repository - not your reasoning - and drop or demote what it refutes. If no "
    "subagent is available, re-check in a separate pass and label those findings self-checked."
)
REASON = (
    "You edited files this turn and ran no command after the last edit, but your message "
    "claims success. Run the command that proves the claim (tests, build, a reproduction, "
    "a live check), then report what ran, where, and the result. If it cannot be run, say "
    "explicitly that it is unverified."
)


# ---- Completion claim & tool classification ------------------------------------------------

def _negated(text: str, start: int) -> bool:
    before = CLAUSE_SPLIT.split(text[:start])[-1]
    return bool(
        NEGATION_EN.search(" ".join(before.split()[-3:]))
        or NEGATION_ZH.search(before[-3:])
    )


def claims_success(text: str) -> bool:
    return bool(text) and any(not _negated(text, m.start()) for m in CLAIM.finditer(text))


def _is_edit_tool(name: str, args: object = None) -> bool:
    parsed = _parse_args(args)
    if _is_mcp_apply_edits(name):
        if isinstance(parsed, dict) and _is_truthy_flag(parsed.get("dryRun")):
            return False
        return True
    if name not in EDIT_TOOLS:
        return False
    if isinstance(parsed, dict) and parsed.get("ArtifactMetadata"):
        return False
    return True


def _is_run_tool(name: str) -> bool:
    low = name.lower()
    return (
        name in RUN_TOOLS
        or low.startswith(RUN_TOOL_PREFIXES)
        or "claude_browser__" in low
        or _is_mcp_run_checks(name)
    )


# ---- Shell write / verification analysis ---------------------------------------------------

def _archive_segment_kind(seg: str) -> str:
    """Return 'mv' for `mv`/`git mv` into `changes/archive/`, 'mkdir' for `mkdir -p .../changes/archive`, else ''."""
    if "archive" not in seg:
        return ""
    toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(seg))
    if not toks:
        return ""
    prog = Path(toks[0]).name
    if prog == "git":
        sub = _git_subcommand_with_cwd(toks, None)
        if not sub or sub[0] != "mv":
            return ""
        args = sub[1]
    elif prog in ("mv", "mkdir"):
        args = toks[1:]
    else:
        return ""
    pos = _non_flag_args(args)
    if prog == "mkdir":
        return "mkdir" if pos and all(re.search(r"(?:^|/)(?:openspec/|specs/)?changes/archive(?:/|$)", p) for p in pos) else ""
    if len(pos) < 2:
        return ""
    src, dst = pos[-2], pos[-1]
    if re.search(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))[^/\s]+/?$", src) and re.search(
        r"(?:^|/)(?:openspec/|specs/)?changes/archive(?:/|$)", dst
    ):
        return "mv"
    return ""


def _extract_inline_script_info(text: str, is_python: bool = False) -> tuple[bool, list[str]]:
    """Return (writes_workspace, extracted_paths) using exact stdlib AST for Python, compact fallback for JS."""
    if is_python:
        res = extract_python_ast_info(text)
        if res is not None:
            py_writes, py_sub_cmds, _ = res
            paths = [p for _, p in py_writes if p != "<inline-script-write>"]
            sub_writes = any(_shell_effect(c)[0] for c, _ in py_sub_cmds)
            return bool(py_writes or sub_writes), paths
    if not SCRIPT_WRITE_RE.search(text):
        return False, []
    paths: list[str] = []
    matched_spans: list[tuple[int, int]] = []
    for pat in SCRIPT_TWO_ARG_DEST_PATTERNS:
        for m in pat.finditer(text):
            matched_spans.append(m.span())
            dst_p = m.group(2)
            if dst_p and not SCRATCH_TARGET_RE.match(_expand_tilde(dst_p)):
                paths.append(dst_p)
    for pat in SCRIPT_LITERAL_WRITE_PATTERNS:
        for m in pat.finditer(text):
            if any(a <= m.start() < b for a, b in matched_spans):
                continue
            p = m.group(1)
            if p and not SCRATCH_TARGET_RE.match(_expand_tilde(p)):
                paths.append(p)
    if paths:
        return True, paths
    return bool(DYNAMIC_SCRIPT_WRITE_RE.search(text)), []


def _inline_script_writes_workspace(text: str, require_interpreter: bool = False) -> bool:
    if require_interpreter:
        if not INTERPRETER_SEG_RE.search(text):
            return False
        toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(text))
        is_py = bool(toks and Path(toks[0]).name.startswith("python"))
        if is_py:
            for idx_c, tok in enumerate(toks[1:], 1):
                if (tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:])) and idx_c + 1 < len(toks):
                    w, _ = _extract_inline_script_info(toks[idx_c + 1], is_python=True)
                    return w
        w, _ = _extract_inline_script_info(text, is_python=is_py)
        return w
    w, _ = _extract_inline_script_info(text, is_python=False)
    return w


def _scratch_script_of_segment(
    toks: list[str],
    scratch_scripts: dict[str, str],
    created_scratch: set[str],
) -> tuple[str, str | None, bool] | None:
    if not toks:
        return None
    prog = Path(toks[0]).name
    if not (INTERPRETER_PROGS_RE.match(prog) or prog in SHELL_PROGS):
        return None
    rest = toks[1:]
    script_arg: str | None = None
    idx = 0
    while idx < len(rest):
        tok = rest[idx]
        if tok in ("-m", "-c", "-e", "-E", "-r", "-W", "-X", "-O", "-I"):
            if tok in ("-m", "-c", "-e", "-E", "-r"):
                return None
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        script_arg = tok
        break
    if not script_arg:
        return None
    sa = _expand_tilde(script_arg)
    if Path(sa).name in ("spec_check.py", "check_indexes.py") or not SCRATCH_TARGET_RE.match(sa):
        return None
    body: str | None = scratch_scripts.get(sa)
    if body is None:
        p = Path(sa)
        try:
            if p.is_file() and p.stat().st_size <= 2_000_000:
                body = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            body = None
    return prog, body, sa in created_scratch


def _is_benign_rm_target(raw_p: str) -> bool:
    exp = _expand_tilde(raw_p).replace("\\", "/")
    if SCRATCH_TARGET_RE.match(exp):
        return True
    low = exp.lower()
    if any(s in f"/{low}/" for s in ("/specs/", "/openspec/", "/changes/", "/.harness/")):
        return False
    if low.endswith(CAPTURE_SUFFIXES) or low.endswith((".pyc", ".pyo", ".tmp", ".bak", ".orig")):
        return True
    parts = [p for p in exp.split("/") if p]
    base = parts[-1] if parts else exp
    if exp.startswith("/"):
        if base in EPHEMERAL_CLEANUP_DIRS or base.endswith(".egg-info"):
            return True
    else:
        if any(p in EPHEMERAL_CLEANUP_DIRS or p.endswith(".egg-info") for p in parts):
            return True
        if (parts and parts[0] in ROOT_BUILD_ARTIFACT_DIRS) or (
            len(parts) >= 3 and parts[0] in ("packages", "apps", "services") and parts[2] in ROOT_BUILD_ARTIFACT_DIRS
        ):
            return True
    return bool(EPHEMERAL_ARTIFACT_BASENAME_RE.match(base))


def _file_op_mutates_workspace(seg: str, toks: list[str] | None = None) -> bool:
    tlist = _strip_shell_wrappers_and_keywords(_shlex_tokens(seg)) if toks is None else toks
    if not tlist:
        return False
    prog = Path(tlist[0]).name
    if prog not in ("rm", "cp", "mv", "touch", "rmdir", "ln", "install", "truncate", "shred"):
        return False
    pos = _non_flag_args(tlist[1:])
    if not pos:
        return True
    if prog == "rm":
        return any(not _is_benign_rm_target(p) for p in pos)
    if prog in ("cp", "ln", "install") and len(pos) >= 2:
        return not SCRATCH_TARGET_RE.match(pos[-1])
    return any(not SCRATCH_TARGET_RE.match(p) for p in pos)


def _git_seg_mutates_workspace(seg: str, toks: list[str] | None = None) -> bool:
    if "git" not in seg:
        return False
    tlist = _strip_shell_wrappers_and_keywords(_shlex_tokens(seg)) if toks is None else toks
    sub = _git_subcommand_with_cwd(tlist, None)
    if not sub:
        return False
    sub_name, rest, _ = sub
    if sub_name not in ("apply", "am", "checkout", "restore", "reset", "clean", "mv", "rm"):
        return False
    if sub_name == "checkout":
        return not any(t in ("-b", "-B", "--orphan") for t in rest)
    if sub_name == "reset":
        return "--hard" in rest or "--merge" in rest
    return True


def _is_pure_print_script(prog: str, rest: list[str]) -> bool:
    """True when `python -c "print('12 passed')"` / `node -e "console.log('OK')"` is a pure print stub with no test/import/assert."""
    if prog.startswith("python"):
        code = None
        for idx, tok in enumerate(rest):
            if (tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:])) and idx + 1 < len(rest):
                code = rest[idx + 1]
                break
        if code is None:
            return False
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return False
        if not tree.body:
            return True
        for stmt in tree.body:
            if isinstance(stmt, ast.Pass):
                continue
            if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)):
                return False
            fn = stmt.value.func
            if not (isinstance(fn, ast.Name) and fn.id == "print"):
                return False
            for arg in list(stmt.value.args) + [kw.value for kw in stmt.value.keywords]:
                if any(isinstance(sub, (ast.Call, ast.Attribute, ast.Subscript)) for sub in ast.walk(arg)):
                    return False
        return True
    if prog == "node":
        code = None
        for idx, tok in enumerate(rest):
            if tok in ("-e", "--eval") and idx + 1 < len(rest):
                code = rest[idx + 1]
                break
        if code is None:
            return False
        return bool(re.fullmatch(r"""\s*(?:console\.(?:log|info|warn|error)\s*\(\s*(?:['"`][^'"`]*['"`]|\d+)\s*\)\s*;?\s*)+""", code))
    return False


@lru_cache(maxsize=2048)
def _is_non_verification_segment(seg: str) -> bool:
    """Structured token check replacing `READ_ONLY_RE`: rejects read-only commands, no-ops, pkg installs, print stubs, & spec metadata tools."""
    clean = re.sub(r"<<HEREDOC_\d+", " ", seg).strip()
    if not clean or re.match(r"^\s*<<HEREDOC_\d+", seg):
        return True
    if "archive" in clean and _archive_segment_kind(clean):
        return True
    if ("spec_check.py" in clean or "check_indexes.py" in clean) and _match_spec_tool_segment(clean) is not None:
        return True
    toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(clean))
    if not toks:
        return True
    prog = Path(toks[0]).name
    rest = toks[1:]
    if prog in _NON_VERIF_PROGS:
        return True
    if prog in ("sed", "gsed"):
        is_inplace = any(t == "--in-place" or (t.startswith("-") and not t.startswith("--") and "i" in t[1:]) for t in rest)
        if not is_inplace and any(t == "-n" or t == "--quiet" or t == "--silent" for t in rest):
            return True
    if prog in ("awk", "gawk"):
        if not any(t == "-iinplace" or t == "-i" for t in rest) and "system(" not in clean:
            return True
    # Opus P2: `--version`, `--help`, `--collect-only`, `--co`, `--list-tests` never execute tests
    non_verif_flags = {"--version", "--help", "--collect-only", "--co", "--list-tests"}
    if prog not in _HOST_FLAG_PROGS:
        non_verif_flags.add("-h")
    if prog != "ctest":
        non_verif_flags.add("-V")
    if any(t in non_verif_flags for t in rest):
        return True
    if prog == "rm":
        pos = _non_flag_args(rest)
        if pos and all(_is_benign_rm_target(p) for p in pos):
            return True
    if prog == "git":
        sub = _git_subcommand_with_cwd(toks, None)
        if sub:
            g_sub, g_args, _ = sub
            if g_sub in _NON_VERIF_GIT_SUBS:
                return True
            if g_sub == "checkout" and any(t in ("-b", "-B") for t in g_args):
                return True
    if prog in ("npm", "pnpm", "yarn", "bun"):
        pos_pkg: list[str] = []
        i = 0
        while i < len(rest):
            if rest[i] in _PKG_MGR_VALUE_FLAGS:
                i += 2
                continue
            if not rest[i].startswith("-"):
                pos_pkg.append(rest[i])
            i += 1
        if pos_pkg and pos_pkg[0] in _JS_PKG_NON_VERIF_SUBS:
            return True
    if prog in ("pip", "pip3", "pipx", "uv", "poetry"):
        first_sub = next((t for t in rest if not t.startswith("-")), "")
        if first_sub in _PY_PKG_NON_VERIF_SUBS:
            return True
    if prog in _SYS_PKG_MGRS:
        return True
    if _is_pure_print_script(prog, rest):
        return True
    return False


def _is_silent_verify_segment(seg: str) -> bool:
    """True for compilers/linters (`tsc`, `go vet`, `go build`, `eslint`, `ruff`, `mypy`, `cargo check`) that print empty stdout on pass."""
    clean = re.sub(r"<<HEREDOC_\d+", " ", seg).strip()
    toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(clean))
    if not toks:
        return False
    if _effective_capture_prog(toks) in SILENT_VERIFY_PROGS:
        return True
    u = list(toks)
    while len(u) >= 2:
        p0 = Path(u[0]).name
        if p0 in ("uv", "poetry", "pipenv", "pdm", "hatch", "rye") and u[1] == "run":
            u = u[2:]
            continue
        if p0 in ("bundle", "pnpm", "yarn") and u[1] == "exec":
            u = u[2:]
            continue
        if p0 == "npx":
            u = u[1:]
            continue
        break
    if not u:
        return False
    p = Path(u[0]).name
    args: list[str] = []
    i = 1
    while i < len(u):
        t = u[i]
        if p in ("npm", "pnpm", "yarn", "bun") and t in _PKG_MGR_VALUE_FLAGS:
            i += 2
            continue
        if not t.startswith("-"):
            args.append(t)
        i += 1
    if p == "go" and args and args[0] in ("vet", "build", "generate"):
        return True
    if p == "cargo" and args and args[0] in ("check", "build", "clippy"):
        return True
    if p in ("npm", "pnpm", "yarn", "bun") and args:
        script_tok = args[1] if (args[0] == "run" and len(args) >= 2) else args[0]
        sl = script_tok.lower()
        if "test" not in sl and any(k in sl for k in ("lint", "build", "typecheck", "check", "tsc", "fmt", "format")):
            return True
    return False


def _trailing_truncates_tail(trailing: list[tuple[str, int, int, str]]) -> bool:
    for t_seg, _, _, _ in trailing:
        clean = re.sub(r"<<HEREDOC_\d+", " ", t_seg).strip()
        toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(clean))
        if not toks:
            continue
        p = Path(toks[0]).name
        if p in ("head", "awk") or (p == "sed" and "-n" in toks[1:]):
            return True
    return False


def _strip_pkg_mgr_banners(out_s: str) -> str:
    kept: list[str] = []
    for ln in out_s.splitlines():
        s = ln.strip()
        if not s or re.match(r"^(?:>\s+\S|yarn\s+run\s+v\d|\$\s+\S)", s):
            continue
        kept.append(ln)
    return "\n".join(kept)


def _normalize_tool_output(out_s: str) -> str:
    return "" if out_s.strip().lower() in _EMPTY_OUTPUT_PLACEHOLDERS else out_s


def _format_printf_args(args: list[str]) -> str | None:
    if not args:
        return ""
    fmt = args[0].replace("\\n", "\n").replace("\\t", "\t")
    if len(args) == 1:
        return fmt
    if "%" not in fmt:
        return " ".join(args)
    specs = re.findall(r"%(?:%|[-+#0 ]*\d*(?:\.\d+)?([diuoxXfFeEgGcsp]))", fmt)
    conv_specs = [sp for sp in specs if sp]
    if not conv_specs:
        return fmt.replace("%%", "%")
    raw_vals = args[1:]
    out_parts: list[str] = []
    idx = 0
    while idx < len(raw_vals) or idx == 0:
        chunk: list[object] = []
        for sp in conv_specs:
            val_s = raw_vals[idx] if idx < len(raw_vals) else ("0" if sp in "diuoxXfFeEgG" else "")
            idx += 1
            try:
                if sp in "diuoxX":
                    chunk.append(int(val_s, 0))
                elif sp in "fFeEgG":
                    chunk.append(float(val_s))
                else:
                    chunk.append(val_s)
            except ValueError:
                return None
        try:
            out_parts.append(fmt % tuple(chunk))
        except (TypeError, ValueError):
            return None
        if idx >= len(raw_vals):
            break
    return "".join(out_parts)


def _strip_echoed_literals(out_s: str, trailing_segs: list[tuple[str, int, int, str]]) -> str:
    lines = out_s.splitlines()
    for t_seg, _, _, _ in trailing_segs:
        clean = re.sub(r"<<HEREDOC_\d+", " ", t_seg).strip()
        toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(clean))
        if not toks or Path(toks[0]).name not in ("echo", "printf"):
            continue
        if "$?" in clean or "${?}" in clean:
            continue
        prog_e = Path(toks[0]).name
        args = [a for a in toks[1:] if not (prog_e == "echo" and a in ("-n", "-e", "-E"))]
        if prog_e == "printf":
            rendered = _format_printf_args(args)
            if rendered is None:
                return ""
            emitted = rendered.strip()
        else:
            emitted = " ".join(args).strip()
        if not emitted:
            continue
        emitted_lines = [ln.strip() for ln in emitted.replace("\\n", "\n").splitlines() if ln.strip()]
        for el in reversed(emitted_lines):
            for idx in range(len(lines) - 1, -1, -1):
                if lines[idx].strip() == el:
                    lines.pop(idx)
                    break
    return "\n".join(lines)


def _verification_run_accepted(cmd: str, out_s: str, has_out: bool, _depth: int = 0) -> bool:
    """Verify a shell verification command was not masked into hiding a failure (recursively unwraps `bash -c`/`sh -c`)."""
    if _depth > 3:
        return False
    norm_out = _normalize_tool_output(out_s)
    marked, _ = _parse_heredocs(cmd)
    segs = split_segments_with_scopes(marked)
    last_w = -1
    for idx, (seg, _, _, _) in enumerate(segs):
        seg_clean = re.sub(r"<<HEREDOC_\d+", " ", seg)
        if seg_clean.strip() and _segment_writes(seg_clean):
            last_w = idx
    after = [s for s in segs[last_w + 1 :] if s[0].strip()]
    if not after:
        return False
    verif_indices = [i for i, (s, _, _, _) in enumerate(after) if not _is_non_verification_segment(s)]
    if not verif_indices:
        return False

    # Reject negated (`! pytest`) or backgrounded (`pytest &`) commands that mask failure exit codes
    for i in verif_indices:
        s_raw = after[i][0].strip()
        unq_s = _strip_quoted(s_raw).strip()
        if after[i][3] == "&" or re.match(r"^!\s+", s_raw) or re.search(r"(?<![>&])&\s*$", unq_s):
            return False

    # Opus P1-4: Recursively unwrap nested `bash -c` / `sh -c` / `bash -lc` / `eval` inside verification segments!
    for i in verif_indices:
        s_clean = re.sub(r"<<HEREDOC_\d+", " ", after[i][0]).strip()
        s_toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(s_clean))
        nested_scripts = _extract_nested_shell_scripts(s_toks)
        if nested_scripts:
            if not all(_verification_run_accepted(ns, out_s, has_out, _depth=_depth + 1) for ns in nested_scripts):
                return False

    any_masked = any(
        after[i][3] in ("|", "||") or (after[i][3] in (";", "\n") and i + 1 < len(after))
        for i in verif_indices
    )
    if not any_masked:
        return True

    if norm_out and MASKED_TEST_FAILURE_RE.search(norm_out):
        return False
    if not has_out:
        return True

    # Earlier masked verification segment redirecting output to an unread file hides failures -> reject
    for i in verif_indices[:-1]:
        if after[i][3] in (";", "\n", "||"):
            seg_i = after[i][0]
            unq_i = _strip_quoted(seg_i)
            redirs_i = [
                (m.group(1) or m.group(2) or m.group(3) or "").strip("'\"")
                for m in REDIRECT_RE.finditer(seg_i)
                if not (m.start() < len(unq_i) and unq_i[m.start()] == " ")
            ]
            redirs_i = [r for r in redirs_i if r]
            if redirs_i:
                later = after[i + 1 :]
                if not any(any(Path(r).name in t_seg for r in redirs_i if r != "/dev/null") for t_seg, _, _, _ in later):
                    return False

    # Unmasked final verification command in a `;`/`\n` chain (`npm run lint; npm run build`)
    last_idx = len(after) - 1
    if (
        last_idx in verif_indices
        and after[last_idx][3] not in ("|", "||")
        and not any(after[i][3] == "||" for i in verif_indices)
    ):
        return True

    v_idx = verif_indices[-1]
    v_seg, _, _, v_sep = after[v_idx]
    trailing = after[v_idx + 1 :]

    # Trailing `echo`/`printf` printing real `$?`: check ONLY last non-empty line
    for t_seg, _, _, _ in trailing:
        t_clean = re.sub(r"<<HEREDOC_\d+", " ", t_seg).strip()
        if re.match(r"^\s*(?:echo|printf)\b", t_clean) and ("$?" in t_clean or "${?}" in t_clean):
            non_empty = [ln.strip() for ln in norm_out.splitlines() if ln.strip()]
            if not non_empty:
                return False
            m_rc = re.match(r"^(?:[A-Za-z_][A-Za-z0-9 _-]*\s*[=:]\s*)?(\d+)$", non_empty[-1])
            return bool(m_rc and int(m_rc.group(1)) == 0)

    eff_out = _strip_echoed_literals(norm_out, trailing)
    if eff_out.strip() and MASKED_TEST_PASS_RE.search(eff_out):
        return True

    if _is_silent_verify_segment(v_seg) and v_sep != "||":
        unq_v = _strip_quoted(v_seg)
        v_redirs = [
            (m.group(1) or m.group(2) or m.group(3) or "").strip("'\"")
            for m in REDIRECT_RE.finditer(v_seg)
            if not (m.start() < len(unq_v) and unq_v[m.start()] == " ")
        ]
        v_redirs = [r for r in v_redirs if r]
        reads_redir = any(any(Path(r).name in t_seg for r in v_redirs if r != "/dev/null") for t_seg, _, _, _ in trailing)
        silent_out = eff_out if _trailing_truncates_tail(trailing) else _strip_pkg_mgr_banners(eff_out)
        if silent_out.strip() == "" and (not v_redirs or reads_redir):
            return True

    return False


def _segment_writes(
    seg: str,
    scratch_scripts: dict[str, str] | None = None,
    created_scratch: set[str] | None = None,
    _depth: int = 0,
) -> bool:
    if _depth > 3 or ("archive" in seg and _archive_segment_kind(seg)):
        return False
    toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(seg))
    if re.search(r"\bsed\s+(-[a-zA-Z]*i\b|--in-place)|\bperl\s+-[a-zA-Z]*i|\bpatch\s", seg) or _git_seg_mutates_workspace(seg, toks):
        return True
    if _file_op_mutates_workspace(seg, toks):
        return True
    if _inline_script_writes_workspace(seg, require_interpreter=True):
        return True
    for nested in _extract_nested_shell_scripts(toks):
        w, _ = _shell_effect(nested, _depth=_depth + 1, _scratch_scripts=scratch_scripts)
        if w:
            return True
    s_info = _scratch_script_of_segment(toks, scratch_scripts or {}, created_scratch or set())
    if s_info is not None:
        s_prog, s_body, s_created = s_info
        if s_body is not None:
            if s_prog in SHELL_PROGS:
                w, _ = _shell_effect(s_body, _depth=_depth + 1, _scratch_scripts=scratch_scripts)
                if w:
                    return True
            else:
                w, _ = _extract_inline_script_info(s_body, is_python=s_prog.startswith("python"))
                if w:
                    return True
        elif s_created:
            return True
    if toks and Path(toks[0]).name == "tee":
        for t in _non_flag_args(toks[1:]):
            if t != "-" and not SCRATCH_TARGET_RE.match(_expand_tilde(t)):
                return True
    if ">" in seg:
        unquoted = _strip_quoted(seg)
        for m in REDIRECT_RE.finditer(seg):
            if m.start() < len(unquoted) and unquoted[m.start()] == " ":
                continue
            target = m.group(1) or m.group(2) or m.group(3) or ""
            if not target or SCRATCH_TARGET_RE.match(_expand_tilde(target)):
                continue
            if _is_output_capture_redirect(seg, toks, target):
                continue
            return True
    return False


@lru_cache(maxsize=2048)
def _shell_effect_pure(cmd: str) -> tuple[bool, bool]:
    return _shell_effect_impl(cmd, _depth=0, _scratch_scripts=None)


def _shell_effect(
    cmd: str, _depth: int = 0, _scratch_scripts: dict[str, str] | None = None
) -> tuple[bool, bool]:
    if _depth == 0 and not _scratch_scripts:
        return _shell_effect_pure(cmd)
    return _shell_effect_impl(cmd, _depth=_depth, _scratch_scripts=_scratch_scripts)


def _shell_effect_impl(
    cmd: str, _depth: int = 0, _scratch_scripts: dict[str, str] | None = None
) -> tuple[bool, bool]:
    """(writes files, runs something non-read-only after its last write) for one shell command."""
    if _depth > 3:
        return False, False
    marked, heredocs = _parse_heredocs(cmd)
    hd_by_idx = {hd["idx"]: hd for hd in heredocs}
    scratch_scripts: dict[str, str] = dict(_scratch_scripts) if _scratch_scripts else {}
    created_scratch: set[str] = set()
    segments = split_segments(marked)
    write_idx: list[int] = []
    for idx, seg in enumerate(segments):
        seg_hd_ids = re.findall(r"<<HEREDOC_(\d+)", seg) if "<<HEREDOC_" in seg else []
        seg_clean = re.sub(r"<<HEREDOC_\d+", " ", seg) if seg_hd_ids else seg
        redirs: list[str] = []
        if ">" in seg_clean:
            unq = _strip_quoted(seg_clean)
            for m in REDIRECT_RE.finditer(seg_clean):
                if m.start() < len(unq) and unq[m.start()] == " ":
                    continue
                t = m.group(1) or m.group(2) or m.group(3) or ""
                if t:
                    redirs.append(t)
        toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(seg_clean))
        prog = Path(toks[0]).name if toks else ""
        for rt in redirs:
            rt_exp = _expand_tilde(rt)
            if SCRATCH_TARGET_RE.match(rt_exp):
                created_scratch.add(rt_exp)
                if seg_hd_ids:
                    scratch_scripts[rt_exp] = "\n".join(hd_by_idx[h]["body"] for h in seg_hd_ids if h in hd_by_idx)
                elif prog in ("echo", "printf") and len(toks) > 1:
                    scratch_scripts[rt_exp] = " ".join(toks[1:])
        seg_writes = _segment_writes(seg_clean, scratch_scripts=scratch_scripts, created_scratch=created_scratch, _depth=_depth)
        if not seg_writes and seg_hd_ids:
            if redirs and any(not SCRATCH_TARGET_RE.match(_expand_tilde(t)) for t in redirs):
                seg_writes = True
            for hid in seg_hd_ids:
                hd = hd_by_idx.get(hid)
                if hd and HEREDOC_INTERPRETER_RE.match(hd["opener"]):
                    if prog in SHELL_PROGS:
                        w_sub, _ = _shell_effect(hd["body"], _depth=_depth + 1, _scratch_scripts=scratch_scripts)
                        if w_sub:
                            seg_writes = True
                    else:
                        is_py = prog.startswith("python") or bool(re.search(r"\bpython(?:\d+(?:\.\d+)*)?\b", hd["opener"]))
                        w_sub, _ = _extract_inline_script_info(hd["body"], is_python=is_py)
                        if w_sub:
                            seg_writes = True
        if seg_writes:
            write_idx.append(idx)
    last_write = max(write_idx, default=-1)
    after = segments[last_write + 1 :] if last_write >= 0 else segments
    runs = any(not _is_non_verification_segment(seg) for seg in after)
    return last_write >= 0, runs


# ---- Transcript parsing & core Stop verification gate --------------------------------------

def review_needs_refutation(entries: list[dict], final_text: str | None = None) -> bool:
    start = max((i for i, e in enumerate(entries) if _is_user_prompt(e)), default=-1)
    turn = entries[start + 1 :]
    has_asst, dispatched, text = False, False, ""
    for e in turn:
        etype = e.get("type")
        if etype == "assistant":
            has_asst = True
            msg = e.get("message")
            for c in (msg.get("content", []) if isinstance(msg, dict) else []) or []:
                if isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") in SUBAGENT_TOOLS:
                    dispatched = True
                elif isinstance(c, dict) and c.get("type") == "text":
                    text = c.get("text", "")
        elif etype == "PLANNER_RESPONSE":
            has_asst = True
            content = e.get("content")
            if isinstance(content, str) and content:
                text = content
            for tc in e.get("tool_calls") or []:
                if isinstance(tc, dict) and tc.get("name") in SUBAGENT_TOOLS:
                    dispatched = True
        elif etype == "response_item":
            p = e.get("payload", {})
            if not isinstance(p, dict):
                continue
            ptype = p.get("type")
            if ptype in ("function_call", "custom_tool_call"):
                has_asst = True
                if p.get("name") in SUBAGENT_TOOLS:
                    dispatched = True
            elif ptype == "message" and p.get("role") == "assistant":
                has_asst = True
                parts = p.get("content", [])
                if isinstance(parts, list):
                    texts = [c.get("text", "") for c in parts if isinstance(c, dict) and c.get("type") in ("output_text", "text")]
                    if texts:
                        text = "".join(texts)
    text = final_text if final_text is not None else text
    return (
        has_asst
        and not dispatched
        and bool(REVIEW_REPORT.search(text))
        and _severe_findings(text)
        and "self-checked" not in text.lower()
    )


def _extract_edited_paths(name: str, args: object) -> list[str]:
    parsed = _parse_args(args)
    if name == "apply_patch":
        patch_text = parsed if isinstance(parsed, str) else (
            parsed.get("input") or parsed.get("patch") or parsed.get("command") or parsed.get("cmd") or ""
            if isinstance(parsed, dict) else ""
        )
        return [m[2].strip() for m in PATCH_FILE_RE.findall(patch_text) if m[2].strip()] if isinstance(patch_text, str) else []
    if _is_mcp_apply_edits(name) and isinstance(parsed, dict):
        if _is_truthy_flag(parsed.get("dryRun")):
            return []
        edits = parsed.get("edits")
        if isinstance(edits, str):
            try:
                edits = json.loads(edits)
            except json.JSONDecodeError:
                edits = []
        if isinstance(edits, list):
            return [e["path"] for e in edits if isinstance(e, dict) and isinstance(e.get("path"), str)]
        return []
    if isinstance(parsed, dict):
        if parsed.get("ArtifactMetadata"):
            return []
        return [
            parsed[k]
            for k in ("file_path", "path", "Path", "TargetFile", "target_file", "notebook_path")
            if isinstance(parsed.get(k), str)
        ]
    return []


def _edits_only_docs(name: str, args: object) -> bool:
    paths = _extract_edited_paths(name, args)
    return bool(paths) and all(
        p.strip().lower().endswith(DOC_SUFFIXES) or Path(p.strip()).name.lower() == ".openspec.yaml"
        for p in paths
    )


def _result_text(obj: dict) -> str:
    texts: list[str] = []
    for k in ("content", "output", "stdout", "stderr"):
        val = obj.get(k)
        if isinstance(val, str):
            texts.append(val)
        elif isinstance(val, list):
            texts.extend(c.get("text", "") for c in val if isinstance(c, dict) and isinstance(c.get("text"), str))
    return "\n".join(texts)


def _is_valid_drift_report_text(txt: str) -> bool:
    return (
        "## Drift Report" in txt
        and "UNASKED:" not in txt
        and "MISSING_FILE_PLAN:" not in txt
        and "Traceback (most recent call last)" not in txt
    )


def _collect_call_outputs(turn: list[dict]) -> dict[str, str]:
    outputs: dict[str, str] = {}
    pending_agy_ids: list[str] = []
    for row_idx, e in enumerate(turn):
        etype = e.get("type")
        if etype == "user":
            msg = e.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and c.get("type") == "tool_result":
                        cid = c.get("tool_use_id") or c.get("id")
                        if isinstance(cid, str):
                            outputs[cid] = _result_text(c)
        elif etype == "PLANNER_RESPONSE":
            pending_agy_ids = [
                str(tc.get("id") or tc.get("call_id") or f"agy:{row_idx}:{tc_idx}")
                for tc_idx, tc in enumerate(e.get("tool_calls") or [])
                if isinstance(tc, dict)
            ]
        elif etype in ("TOOL_RESULT", "tool_result", "GENERIC"):
            cid = e.get("tool_call_id") or e.get("call_id") or e.get("id")
            if not isinstance(cid, str) and pending_agy_ids:
                cid = pending_agy_ids.pop(0)
            if isinstance(cid, str):
                outputs[cid] = _result_text(e)
        elif etype == "response_item":
            p = e.get("payload", {})
            if isinstance(p, dict) and p.get("type") in ("function_call_output", "custom_tool_call_output"):
                cid = p.get("call_id") or p.get("id")
                if isinstance(cid, str):
                    outputs[cid] = _result_text(p)
    return outputs


def _collect_drift_report_ids(call_outputs: dict[str, str]) -> set[str]:
    return {cid for cid, txt in call_outputs.items() if _is_valid_drift_report_text(txt)}


def _severe_findings(text: str) -> bool:
    for line in text.splitlines():
        if (
            SEVERE_FINDING.search(line)
            and re.search(r"[\w./-]+:\d+|\bline\s+\d+", line)
            and not re.search(r"\bno\s+(open\s+)?P[01]\b|\bzero\s+P[01]\b|P[01]\s*:\s*(none|0)\b", line, re.I)
        ):
            return True
    return False


def _eval_verification_state(entries: list[dict], final_text: str | None = None) -> tuple[bool, bool]:
    """Return (has_unverified_edit, blocks_completion_claim) in a single pass over the current turn."""
    start = max((i for i, e in enumerate(entries) if _is_user_prompt(e)), default=-1)
    turn = entries[start + 1 :]
    failed_ids = _collect_failed_call_ids(turn)
    call_outputs = _collect_call_outputs(turn)
    drift_ok_ids = _collect_drift_report_ids(call_outputs)
    step, last_edit, last_run, transcript_text = 0, -1.0, -1.0, ""

    def record(name: str, args: object, call_id: str | None = None) -> None:
        nonlocal last_edit, last_run
        if name == "exec":
            for sub_name, sub_args in _extract_codex_exec_calls(args):
                record(sub_name, sub_args, call_id)
            return
        failed = bool(call_id and call_id in failed_ids)
        hook_denied = bool(call_id and call_id in call_outputs and HOOK_DENY_OUTPUT_RE.search(call_outputs[call_id]))
        parsed = _parse_args(args)
        if _is_mcp_apply_edits(name):
            if isinstance(parsed, dict) and _is_truthy_flag(parsed.get("dryRun")):
                return
            if not failed and not _edits_only_docs(name, parsed):
                last_edit = step
            verify_cmd = parsed.get("verify") if isinstance(parsed, dict) else None
            if isinstance(verify_cmd, str) and verify_cmd.strip() and not failed:
                _, runs = _shell_effect(verify_cmd)
                if runs:
                    last_run = step + 0.5
            return
        if _is_mcp_run_checks(name):
            cmds = parsed.get("commands") if isinstance(parsed, dict) else None
            if isinstance(cmds, str):
                try:
                    cmds = json.loads(cmds)
                except json.JSONDecodeError:
                    cmds = None
            if isinstance(cmds, list) and cmds:
                any_writes, any_runs = False, False
                for item in cmds:
                    cstr = item.get("command") if isinstance(item, dict) else (item if isinstance(item, str) else "")
                    if cstr:
                        w, r = _shell_effect(cstr)
                        any_writes = any_writes or w
                        any_runs = any_runs or r
                if any_writes and not failed:
                    last_edit = step
                if any_runs and not failed:
                    last_run = step + 0.5 if any_writes else step
            elif not failed:
                last_run = step
            return
        if _is_edit_tool(name, parsed):
            if not failed and not _edits_only_docs(name, parsed):
                last_edit = step
        elif _is_run_tool(name):
            cmd = _command_of(parsed) if name in RUN_TOOLS else None
            if cmd is None:
                if not failed:
                    last_run = step
                return
            writes, runs = _shell_effect(cmd)
            if writes and (not failed or (bool(call_id and call_id in drift_ok_ids) and not hook_denied)):
                last_edit = step
            if runs and not failed:
                has_out = bool(call_id and call_id in call_outputs)
                out_s = call_outputs.get(call_id, "") if has_out else ""
                if not _verification_run_accepted(cmd, out_s, has_out):
                    return
                last_run = step + 0.5 if writes else step

    for row_idx, e in enumerate(turn):
        etype = e.get("type")
        if etype == "assistant":
            msg = e.get("message")
            for c in (msg.get("content", []) if isinstance(msg, dict) else []) or []:
                if not isinstance(c, dict):
                    continue
                step += 1
                if c.get("type") == "tool_use":
                    record(c.get("name", ""), c.get("input"), c.get("id"))
                elif c.get("type") == "text":
                    transcript_text = c.get("text", "")
        elif etype == "PLANNER_RESPONSE":
            content = e.get("content")
            if isinstance(content, str) and content:
                transcript_text = content
            for tc_idx, tc in enumerate(e.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                step += 1
                cid = tc.get("id") or tc.get("call_id") or f"agy:{row_idx}:{tc_idx}"
                record(tc.get("name", ""), tc.get("args"), str(cid))
        elif etype == "response_item":
            p = e.get("payload", {})
            if not isinstance(p, dict):
                continue
            ptype = p.get("type")
            if ptype in ("function_call", "custom_tool_call"):
                step += 1
                record(p.get("name", ""), p.get("arguments", p.get("input")), p.get("call_id") or p.get("id"))
            elif ptype == "message" and p.get("role") == "assistant":
                parts = p.get("content", [])
                if isinstance(parts, list):
                    texts = [c.get("text", "") for c in parts if isinstance(c, dict) and c.get("type") in ("output_text", "text")]
                    if texts:
                        transcript_text = "".join(texts)

    text = final_text if final_text is not None else transcript_text
    unverified = last_edit >= 0 and last_run < last_edit
    return unverified, unverified and claims_success(text)


def should_block(entries: list[dict], final_text: str | None = None) -> bool:
    return _eval_verification_state(entries, final_text)[1]


# ---- Active Harness receipt, path & spec-tool helpers --------------------------------------

def _session_receipt_key(repo_root: Path, session_id: str) -> str:
    rr = _safe_resolve(repo_root) or repo_root
    return f"sess:{rr}:{session_id}"


def _read_guard_session_receipt(repo_root: Path, session_id: str) -> dict | None:
    if not session_id:
        return None
    gdir = _receipt_dir()
    key = _session_receipt_key(repo_root, session_id)
    if not _receipt_path(gdir, key).is_file():
        return None
    rec = _read_receipt(gdir, key)
    return rec if rec else None


def _write_guard_session_receipt(repo_root: Path, session_id: str, data: dict) -> None:
    if not session_id:
        return
    _write_receipt(_receipt_dir(), _session_receipt_key(repo_root, session_id), data)


def _change_is_parked(change: Path) -> bool:
    return _change_phase(change) in ("parked", "draft")


def _norm_rel_path(
    raw: str,
    repo_root: Path | None,
    cwd_path: Path | None = None,
    *,
    repo_root_res: Path | None = None,
) -> str:
    """Resolve `raw` to a repo-relative POSIX path (ELOOP-safe via `_safe_resolve` across Py3.9–3.15)."""
    s = unicodedata.normalize("NFC", _expand_tilde(raw.strip().strip("'\"")).replace("\\", "/"))
    if not s:
        return ""
    if repo_root is not None:
        if s.startswith("$") and SCRATCH_TARGET_RE.match(s):
            return ""
        p = Path(s)
        if not p.is_absolute():
            p = (cwd_path if cwd_path is not None else repo_root) / p
        rp = _safe_resolve(p)
        rr = repo_root_res if repo_root_res is not None else _safe_resolve(repo_root)
        if rp is None or rr is None:
            return ""
        try:
            rel = rp.relative_to(rr).as_posix()
        except ValueError:
            return ""
        norm = posixpath.normpath(unicodedata.normalize("NFC", rel))
    else:
        if SCRATCH_TARGET_RE.match(s):
            return ""
        norm = posixpath.normpath(s)
    while norm.startswith("./"):
        norm = norm[2:]
    return "" if norm in ("", ".") or norm.startswith("..") else norm


def _is_living_spec_path(raw: str, repo_root: Path | None, cwd_path: Path | None = None, *, repo_root_res: Path | None = None) -> bool:
    rel = _norm_rel_path(raw, repo_root, cwd_path, repo_root_res=repo_root_res)
    if not rel or CHANGE_ARCHIVE_PATH_RE.search(rel) or "/changes/" in f"/{rel}":
        return False
    if repo_root is not None:
        return bool(LIVING_SPEC_PATH_RE.match(rel))
    return bool(LIVING_SPEC_REL_FALLBACK_RE.search(rel))


def _is_high_signal_sync_path(rel: str) -> bool:
    if not rel or rel.startswith(("specs/", "openspec/", "changes/", ".harness/")):
        return False
    return bool(HIGH_SIGNAL_SYNC_RE.search(rel))


def _is_prod_source_path(rel: str, repo_root: Path | None = None) -> bool:
    return _is_production_source(rel, allow_companion_configs=True, repo_root=repo_root)


def _proposal_has_open_decisions(prop: Path) -> bool:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "_unchecked_signoff_items"):
        try:
            return bool(mod._unchecked_signoff_items(prop))
        except Exception:
            pass
    try:
        txt = _strip_markdown_fences(prop.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return False
    return bool(UNCHECKED_DEC_RE.search(txt))


def _has_active_spec_bearing_change(repo_root: Path, agent_created_emergencies: set[str] | None = None) -> bool:
    if _emergency_active(repo_root, agent_created_emergencies) or not _is_managed_repo(repo_root):
        return False
    mod = _load_spec_check()
    for d in _discover_active_change_dirs(repo_root):
        skip_specs = False
        if mod is not None and hasattr(mod, "parse_change_meta"):
            try:
                skip_specs = mod.parse_change_meta(d).get("skip_specs") is True
            except Exception:
                skip_specs = False
        elif (d / ".openspec.yaml").is_file():
            try:
                skip_specs = _parse_yaml_simple_exact((d / ".openspec.yaml").read_text(encoding="utf-8", errors="replace")).get("skip_specs") is True
            except OSError:
                skip_specs = False
        if skip_specs:
            continue
        prop = d / "proposal.md"
        if prop.is_file():
            try:
                ptxt = prop.read_text(encoding="utf-8", errors="replace").lower()
            except OSError:
                ptxt = ""
            if (
                "no spec delta: observable behaviour unchanged" in ptxt
                or "no spec delta: observable behavior unchanged" in ptxt
            ):
                continue
        return True
    return False


def _has_open_active_decisions(
    repo_root: Path,
    agent_created_emergencies: set[str] | None = None,
    edited_code_paths: set[str] | None = None,
) -> bool:
    if _emergency_active(repo_root, agent_created_emergencies) or not _is_managed_repo(repo_root):
        return False
    open_changes: list[Path] = []
    approved_changes: list[Path] = []
    for d in _discover_active_change_dirs(repo_root):
        prop = d / "proposal.md"
        if prop.is_file():
            if _proposal_has_open_decisions(prop):
                open_changes.append(d)
            else:
                approved_changes.append(d)
    if not open_changes:
        return False
    if edited_code_paths:
        rr = _safe_resolve(repo_root)
        norm_edited: set[str] = set()
        for raw_p in edited_code_paths:
            p = Path(raw_p)
            rel = ""
            if p.is_absolute():
                rp = _safe_resolve(p)
                if rp is not None and rr is not None:
                    try:
                        rel = rp.relative_to(rr).as_posix()
                    except ValueError:
                        rel = _strip_dot_slash(raw_p.replace("\\", "/"))
            else:
                rel = _strip_dot_slash(raw_p.replace("\\", "/"))
            if rel:
                norm_edited.add(rel)
        if norm_edited:
            open_declared = set().union(*(_change_declared_files(c) for c in open_changes))
            if not any(_file_plan_matches(p, open_declared) for p in norm_edited):
                for ch in approved_changes:
                    declared = _change_declared_files(ch)
                    if declared and all(_file_plan_matches(p, declared) for p in norm_edited):
                        return False
    return True


def _expand_loop_target(tok: str, loop_vars: dict[str, list[str]]) -> list[str]:
    m = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", tok)
    if m and m.group(1) in loop_vars:
        return list(loop_vars[m.group(1)])
    return [tok]


def _expand_target_globs(raw: str, cwd_path: Path | None) -> list[str]:
    out: list[str] = []
    expanded = _expand_braces(_expand_tilde(raw))
    items = expanded if expanded is not None else [_expand_tilde(raw)]
    for item in items:
        if any(ch in item for ch in ("*", "?", "[")):
            full = item if os.path.isabs(item) else (os.path.join(str(cwd_path), item) if cwd_path is not None else item)
            try:
                ms = sorted(glob.glob(full, recursive=True))
            except OSError:
                ms = []
            out.extend(ms if ms else [item])
        else:
            out.append(item)
    return out


def _match_spec_tool_segment(seg: str) -> str | None:
    if "spec_check.py" not in seg and "check_indexes.py" not in seg:
        return None
    unq = _strip_quoted(seg)
    seg_no_redir = seg
    for rm in reversed(list(ALL_REDIR_STRIP_RE.finditer(seg))):
        if rm.start() < len(unq) and unq[rm.start()] == " ":
            continue
        seg_no_redir = seg_no_redir[: rm.start()] + " " + seg_no_redir[rm.end() :]
    toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(seg_no_redir))
    if not toks:
        return None
    if Path(toks[0]).name in ("uv", "poetry") and len(toks) >= 3 and toks[1] == "run":
        toks = toks[2:]
    if not toks:
        return None
    prog = Path(toks[0]).name
    script_idx = -1
    if prog in ("spec_check.py", "check_indexes.py"):
        script_idx = 0
    elif re.match(r"^python(?:\d+(?:\.\d+)*)?$", prog):
        idx = 1
        while idx < len(toks):
            t = toks[idx]
            if t in ("-c", "-m", "-"):
                return None
            if t in ("-W", "-X"):
                idx += 2
                continue
            if t.startswith("-"):
                idx += 1
                continue
            if Path(t).name in ("spec_check.py", "check_indexes.py"):
                script_idx = idx
            break
    if script_idx < 0:
        return None
    script_name = Path(toks[script_idx]).name
    rest = toks[script_idx + 1 :]
    if any(a in ("-h", "--help") for a in rest):
        return None
    if script_name == "check_indexes.py":
        return "check_indexes"
    subcmd = next((a for a in rest if not a.startswith("-")), "")
    if subcmd in ("validate", "drift", "audit", "status", "overlap", "init"):
        return subcmd
    if subcmd == "merge" and "--write" in rest:
        return "merge_write"
    return None


def _spec_output_satisfies(kind: str, out_txt: str | None, masked_exit: bool) -> bool:
    if kind == "merge_write":
        return True
    if out_txt is None:
        return not masked_exit
    if "Traceback (most recent call last)" in out_txt:
        return False
    if kind == "drift":
        return _is_valid_drift_report_text(out_txt)
    if kind in ("validate", "audit"):
        if re.search(r"(?m)^FAILED:\s*\d+\s+error", out_txt):
            return False
        if masked_exit or out_txt.strip():
            return bool(re.search(r"(?m)^OK\b", out_txt))
        return True
    if kind == "check_indexes":
        if re.search(r"(?im)^(?:FAILED\b|error:|.*index\.md\b.*out of sync|.*out of sync\b.*--sync)", out_txt):
            return False
        if masked_exit and not re.search(r"(?im)\b(?:ok|in sync|synced|up to date)\b", out_txt):
            return False
        return True
    return True


def _shell_write_target_paths(
    seg: str,
    cwd_path: Path | None = None,
    loop_vars: dict[str, list[str]] | None = None,
    scratch_scripts: dict[str, str] | None = None,
    created_scratch: set[str] | None = None,
) -> list[str]:
    targets: list[str] = []
    lvars = loop_vars or {}
    unquoted = _strip_quoted(seg)
    seg_no_redir = seg
    redir_targets: list[str] = []
    for m in REDIRECT_RE.finditer(seg):
        if m.start() < len(unquoted) and unquoted[m.start()] == " ":
            continue
        t = (m.group(1) or m.group(2) or m.group(3) or "").strip("'\"")
        if t:
            redir_targets.append(t)
    input_redirs: list[str] = []
    for m_in in INPUT_REDIRECT_RE.finditer(seg):
        if m_in.start() < len(unquoted) and unquoted[m_in.start()] == " ":
            continue
        in_t = m_in.group(1) or m_in.group(2) or m_in.group(3) or ""
        if in_t:
            input_redirs.append(in_t)
    for rm in reversed(list(ALL_REDIR_STRIP_RE.finditer(seg))):
        if rm.start() < len(unquoted) and unquoted[rm.start()] == " ":
            continue
        seg_no_redir = seg_no_redir[: rm.start()] + " " + seg_no_redir[rm.end() :]

    toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(seg_no_redir))
    cmd = Path(toks[0]).name if toks else ""
    args = toks[1:] if toks else []

    for t in redir_targets:
        for exp in _expand_loop_target(t, lvars):
            exp_t = _expand_tilde(exp)
            if not exp_t or SCRATCH_TARGET_RE.match(exp_t) or _is_output_capture_redirect(seg, toks, exp_t):
                continue
            targets.extend(_expand_target_globs(exp_t, cwd_path))

    if INTERPRETER_SEG_RE.search(seg):
        code_str = seg
        is_py = cmd.startswith("python")
        if is_py:
            for idx_c, tok in enumerate(args):
                if (tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:])) and idx_c + 1 < len(args):
                    code_str = args[idx_c + 1]
                    break
        _, inline_paths = _extract_inline_script_info(code_str, is_python=is_py)
        targets.extend(inline_paths)
    else:
        s_info = _scratch_script_of_segment(toks, scratch_scripts or {}, created_scratch or set())
        if s_info is not None and s_info[1] is not None and s_info[0] not in SHELL_PROGS:
            _, sc_paths = _extract_inline_script_info(s_info[1], is_python=s_info[0].startswith("python"))
            targets.extend(sc_paths)

    if toks:
        if cmd in ("tee", "rm", "unlink", "truncate", "shred"):
            for a in _non_flag_args(args):
                if SCRATCH_TARGET_RE.match(_expand_tilde(a)):
                    continue
                for exp in _expand_loop_target(a, lvars):
                    targets.extend(_expand_target_globs(exp, cwd_path))
        elif cmd in ("cp", "mv", "ln", "install"):
            non_flags = _non_flag_args(args)
            if len(non_flags) >= 2:
                srcs, dest = non_flags[:-1], non_flags[-1]
                if cmd == "mv":
                    for s in srcs:
                        if not SCRATCH_TARGET_RE.match(_expand_tilde(s)):
                            for exp in _expand_loop_target(s, lvars):
                                targets.extend(_expand_target_globs(exp, cwd_path))
                if not SCRATCH_TARGET_RE.match(_expand_tilde(dest)):
                    for exp_d in _expand_loop_target(dest, lvars):
                        d_abs = Path(_expand_tilde(exp_d))
                        if not d_abs.is_absolute() and cwd_path is not None:
                            d_abs = cwd_path / d_abs
                        if exp_d.endswith("/") or exp_d in (".", "..") or len(srcs) > 1 or d_abs.is_dir():
                            for s in srcs:
                                s_name = Path(s).name
                                if s_name and s_name not in (".", ".."):
                                    targets.append(str(d_abs / s_name))
                        else:
                            targets.append(exp_d)
        elif cmd in ("sed", "gsed"):
            has_ef = any(a in ("-e", "-f") or a.startswith(("-e", "-f")) for a in args)
            files: list[str] = []
            i = 0
            while i < len(args):
                a = args[i]
                if a in ("-e", "-f"):
                    i += 2
                    continue
                if a == "-i" or (a.startswith("-") and not a.startswith("--") and a.endswith("i") and len(a) <= 4):
                    i += 1
                    if i < len(args) and (args[i] == "" or (args[i].startswith(".") and "/" not in args[i])):
                        i += 1
                    continue
                if a.startswith("-"):
                    i += 1
                    continue
                files.append(a)
                i += 1
            if not has_ef and files:
                files = files[1:]
            for f in files:
                for exp in _expand_loop_target(f, lvars):
                    if exp and not SCRATCH_TARGET_RE.match(_expand_tilde(exp)):
                        targets.extend(_expand_target_globs(exp, cwd_path))
        elif cmd == "perl":
            has_e = any(a in ("-e", "-E") or a.startswith(("-e", "-E")) for a in args)
            files = []
            i = 0
            while i < len(args):
                a = args[i]
                if a in ("-e", "-E"):
                    i += 2
                    continue
                if a.startswith("-"):
                    i += 1
                    continue
                files.append(a)
                i += 1
            if not has_e and files:
                files = files[1:]
            for f in files:
                for exp in _expand_loop_target(f, lvars):
                    if exp and not SCRATCH_TARGET_RE.match(_expand_tilde(exp)):
                        targets.extend(_expand_target_globs(exp, cwd_path))
        elif cmd == "git":
            gsub = _git_subcommand_with_cwd(toks, cwd_path)
            if gsub:
                sub_name, sub_args, g_cwd = gsub
                if sub_name == "apply":
                    for pf in (*_non_flag_args(sub_args), *input_redirs):
                        targets.extend(_targets_from_patch_file(pf, g_cwd))
                elif sub_name == "rm":
                    for a in _non_flag_args(sub_args):
                        for exp in _expand_loop_target(a, lvars):
                            for gp in _expand_target_globs(exp, g_cwd):
                                p_obj = Path(gp)
                                targets.append(str(g_cwd / p_obj) if (g_cwd is not None and not p_obj.is_absolute()) else gp)
                elif sub_name == "mv":
                    for p_mv in _non_flag_args(sub_args):
                        p_obj = Path(_expand_tilde(p_mv))
                        targets.append(str(g_cwd / p_obj) if (g_cwd is not None and not p_obj.is_absolute()) else p_mv)
        elif cmd == "patch":
            patch_inputs = list(input_redirs)
            pos_files: list[str] = []
            skip_next = False
            for idx_t, t in enumerate(args):
                if skip_next:
                    skip_next = False
                    continue
                if t in ("-i", "--input") and idx_t + 1 < len(args):
                    patch_inputs.append(args[idx_t + 1])
                    skip_next = True
                    continue
                if t.startswith("--input="):
                    patch_inputs.append(t.split("=", 1)[1])
                    continue
                if t in ("-p", "-d", "-o", "-r", "-F", "-b", "-B", "-Y", "-z", "-g", "-V"):
                    skip_next = True
                    continue
                if t.startswith("-"):
                    continue
                pos_files.append(t)
            if pos_files:
                targets.extend(pos_files[:1])
            for pf in patch_inputs:
                targets.extend(_targets_from_patch_file(pf, cwd_path))
    return targets


def _extract_git_head_revert_paths_from_seg(seg: str, cur_cwd: Path | None) -> list[str]:
    if "git" not in seg:
        return []
    toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(seg))
    raw_paths, g_cwd = _extract_git_head_revert_paths_from_tokens(toks, cur_cwd)
    out: list[str] = []
    for p_raw in raw_paths:
        p_obj = Path(_expand_tilde(p_raw))
        out.append(str(g_cwd / p_obj) if (g_cwd is not None and not p_obj.is_absolute()) else p_raw)
    return out


def _has_spec_index(repo_root: Path | None) -> bool:
    if repo_root is None:
        return False
    return (repo_root / "specs" / "index.md").is_file() or (repo_root / "openspec" / "specs" / "index.md").is_file()


def _is_reconcile_noise(rel: str, repo_root: Path | None = None) -> bool:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_ephemeral_artifact"):
        try:
            if mod.is_ephemeral_artifact(rel, repo_root=repo_root):
                return True
        except TypeError:
            if mod.is_ephemeral_artifact(rel):
                return True
    parts = [p for p in rel.split("/") if p]
    if any(p in EPHEMERAL_CLEANUP_DIRS or p.endswith(".egg-info") for p in parts):
        return True
    if EPHEMERAL_ARTIFACT_BASENAME_RE.match(posixpath.basename(rel)):
        return True
    return rel.lower().endswith((".pyc", ".pyo"))


# ---- Ground-truth git reconciliation -------------------------------------------------------

def _git_blob_sha1(path: Path) -> str:
    """Compute exact Git blob SHA-1 in pure Python (0 subprocesses)."""
    try:
        if not path.is_file():
            return ""
        data = path.read_bytes()
        h = hashlib.sha1()
        h.update(f"blob {len(data)}\x00".encode("ascii"))
        h.update(data)
        return h.hexdigest()
    except OSError:
        return ""


def _ls_blob_oids(repo_root: Path, treeish: str, paths: list[str], prefix: str) -> dict[str, str]:
    if not paths:
        return {}
    prefix_slash = f"{prefix}/" if prefix else ""
    git_paths = [f"{prefix}/{p}" if prefix else p for p in sorted(paths)]
    try:
        lr = subprocess.run(
            ["git", "-c", "core.quotepath=false", "ls-tree", "-z", treeish, "--", *git_paths],
            cwd=repo_root, capture_output=True, check=False, timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if lr.returncode != 0:
        return {}
    res: dict[str, str] = {}
    for entry in lr.stdout.decode("utf-8", errors="replace").split("\x00"):
        if "\t" not in entry:
            continue
        meta_s, p_s = entry.split("\t", 1)
        parts = meta_s.split()
        if len(parts) < 3:
            continue
        oid = parts[2]
        norm_p = _strip_dot_slash(posixpath.normpath(unicodedata.normalize("NFC", p_s.replace("\\", "/"))))
        if prefix_slash:
            if not norm_p.startswith(prefix_slash):
                continue
            norm_p = norm_p[len(prefix_slash):]
        res[norm_p] = oid
    return res


def _git_is_real_commit(repo_root: Path, sha: str) -> bool:
    try:
        r = subprocess.run(["git", "cat-file", "-t", sha], cwd=repo_root, capture_output=True, text=True, check=False, timeout=1)
        return r.returncode == 0 and r.stdout.strip() == "commit"
    except (OSError, subprocess.SubprocessError):
        return False


def _extract_external_squash_shas(repo_root: Path, text: str, excluded: set[str]) -> list[str]:
    """Extract verified external commit SHAs referenced by git squash/cherry-pick messages (never session-created SHAs)."""
    cands = re.findall(r"(?m)^commit ([0-9a-f]{40})\b|cherry picked from commit ([0-9a-f]{40})\b", text)
    out: list[str] = []
    seen: set[str] = set()
    for a, b in cands:
        sha = a or b
        if not sha or sha in excluded or sha in seen:
            continue
        if _git_is_real_commit(repo_root, sha):
            seen.add(sha)
            out.append(sha)
            if len(out) >= 10:
                break
    return out


def _git_committed_files_since(
    repo_root: Path,
    baseline_head: str,
    baseline_reflog_len: int | None = None,
) -> tuple[set[str], set[str]]:
    """Return (workspace_paths_modified_by_session_commits, session_created_shas) since `baseline_head`.

    Chronological reflog pass ensures `temp branch -> commit -> switch main -> merge --no-ff -> git push/branch`
    cannot launder session commits (Carbon P1-3), while external worktree `merge --squash` (even after `branch -d`),
    `cherry-pick`, `git pull`, and `git reset --hard`/`revert` remain zero-FP.
    """
    if not baseline_head:
        return set(), set()
    try:
        prefix = _git_toplevel_prefix(repo_root)
        prefix_slash = f"{prefix}/" if prefix else ""

        def _parse_z_paths(raw_bytes: bytes) -> set[str]:
            res: set[str] = set()
            for raw_p in raw_bytes.decode("utf-8", errors="replace").split("\x00"):
                raw_p = raw_p.strip("\r\n")
                if not raw_p:
                    continue
                norm_p = _strip_dot_slash(posixpath.normpath(unicodedata.normalize("NFC", raw_p.replace("\\", "/"))))
                if prefix_slash:
                    if norm_p.startswith(prefix_slash):
                        res.add(norm_p[len(prefix_slash):])
                else:
                    res.add(norm_p)
            return res

        rf = subprocess.run(
            ["git", "log", "-g", "--format=%H\t%gs", "HEAD"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        rows: list[tuple[str, str]] = []
        if rf.returncode == 0:
            for ln in rf.stdout.splitlines():
                if "\t" in ln:
                    sha, gs = ln.split("\t", 1)
                    rows.append((sha.strip(), gs.strip()))

        n_new = -1
        if isinstance(baseline_reflog_len, int) and baseline_reflog_len >= 0 and len(rows) >= baseline_reflog_len:
            n_new = len(rows) - baseline_reflog_len
        elif rows:
            matches = [i for i, (sha, _) in enumerate(rows[:200]) if sha == baseline_head]
            if matches:
                n_new = matches[-1]

        if n_new == 0:
            return set(), set()

        if n_new > 0:
            out: set[str] = set()
            session_created_shas: set[str] = set()
            # Chronological pass (oldest -> newest) so merges/rebases/pulls absorbing session commits join `session_created_shas` (Carbon P1-3!)
            for i in range(n_new - 1, -1, -1):
                cur_sha, gs = rows[i]
                prev_sha = rows[i + 1][0] if (i + 1) < len(rows) else ""
                if gs.startswith(("commit:", "commit (", "cherry-pick:")):
                    session_created_shas.add(cur_sha)
                    if gs.startswith("commit (initial):") or not prev_sha:
                        r = subprocess.run(
                            ["git", "-c", "core.quotepath=false", "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "--root", cur_sha],
                            cwd=repo_root, capture_output=True, check=False, timeout=2,
                        )
                    else:
                        r = subprocess.run(
                            ["git", "-c", "core.quotepath=false", "diff", "--name-only", "-z", prev_sha, cur_sha],
                            cwd=repo_root, capture_output=True, check=False, timeout=2,
                        )
                    if r.returncode == 0:
                        out.update(_parse_z_paths(r.stdout))
                elif session_created_shas and gs.startswith(("merge ", "merge:", "rebase", "pull")):
                    pr = subprocess.run(
                        ["git", "rev-list", "--parents", "-n", "1", cur_sha],
                        cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
                    )
                    parents = pr.stdout.strip().split()[1:] if pr.returncode == 0 else []
                    if prev_sha in session_created_shas or any(p in session_created_shas for p in parents):
                        session_created_shas.add(cur_sha)

            if not out:
                return set(), session_created_shas

            r_net = subprocess.run(
                ["git", "-c", "core.quotepath=false", "diff", "--name-only", "-z", baseline_head, "HEAD"],
                cwd=repo_root, capture_output=True, check=False, timeout=2,
            )
            if r_net.returncode == 0:
                out &= _parse_z_paths(r_net.stdout)
            if not out:
                return set(), session_created_shas

            head_ref_r = subprocess.run(
                ["git", "symbolic-ref", "-q", "HEAD"],
                cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
            )
            cur_ref = head_ref_r.stdout.strip() if head_ref_r.returncode == 0 else ""
            refs_r = subprocess.run(
                ["git", "for-each-ref", "--sort=-committerdate", "--format=%(objectname)\t%(refname)", "refs/heads", "refs/remotes"],
                cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
            )
            ext_tips: list[str] = []
            seen_tips: set[str] = set()
            if refs_r.returncode == 0:
                for ln in refs_r.stdout.splitlines():
                    if "\t" not in ln:
                        continue
                    r_sha, r_name = ln.split("\t", 1)
                    r_sha, r_name = r_sha.strip(), r_name.strip()
                    if not r_sha or r_name == cur_ref or r_sha == baseline_head or r_sha in session_created_shas or r_sha in seen_tips:
                        continue
                    seen_tips.add(r_sha)
                    ext_tips.append(r_sha)
                    if len(ext_tips) >= 20:
                        break

            # Opus P2: Handle `git merge --squash <ext-branch> && git commit && git branch -d <ext-branch>`
            # by checking verified external commit SHAs embedded in the squash commit's own message (never session SHAs).
            excluded_shas = session_created_shas | {baseline_head}
            for s_sha in list(session_created_shas)[:5]:
                mr = subprocess.run(
                    ["git", "log", "-n", "1", "--format=%B", s_sha],
                    cwd=repo_root, capture_output=True, text=True, check=False, timeout=1,
                )
                if mr.returncode == 0 and ("Squashed commit" in mr.stdout or "cherry picked from commit" in mr.stdout):
                    for ext_s in _extract_external_squash_shas(repo_root, mr.stdout, excluded_shas):
                        if ext_s not in seen_tips:
                            seen_tips.add(ext_s)
                            ext_tips.append(ext_s)

            if ext_tips:
                head_oids = _ls_blob_oids(repo_root, "HEAD", sorted(out), prefix)
                matched_ext: set[str] = set()
                if head_oids:
                    rem = set(head_oids.keys())
                    for tip in ext_tips:
                        if not rem:
                            break
                        tip_oids = _ls_blob_oids(repo_root, tip, sorted(rem), prefix)
                        for p in list(rem):
                            if tip_oids.get(p) == head_oids[p]:
                                matched_ext.add(p)
                                rem.discard(p)
                out -= matched_ext
            return out, session_created_shas

        anc = subprocess.run(
            ["git", "merge-base", "--is-ancestor", baseline_head, "HEAD"],
            cwd=repo_root, capture_output=True, check=False, timeout=2,
        )
        if anc.returncode != 0:
            return set(), set()
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false", "log", "--format=", "--name-only", "-z", f"{baseline_head}..HEAD", "--not", "--remotes"],
            cwd=repo_root, capture_output=True, check=False, timeout=2,
        )
        return (_parse_z_paths(r.stdout) if r.returncode == 0 else set()), set()
    except (OSError, subprocess.SubprocessError):
        return set(), set()


def _filter_external_working_tree_files(
    repo_root: Path,
    newly_dirty: set[str],
    srec: dict,
    session_created_shas: set[str],
) -> set[str]:
    """Exclude dirty working-tree files whose exact blob SHA-1 matches a pre-session stash, `.git/SQUASH_MSG`, or active MERGE/REBASE/CHERRY_PICK."""
    if not newly_dirty:
        return newly_dirty
    baseline_head = str(srec.get("baseline_head") or "").strip()
    excluded = session_created_shas | ({baseline_head} if baseline_head else set())
    ext_treeishes: list[str] = []
    # 1. Pre-session stashes (Opus P2: `git stash pop`)
    raw_stashes = srec.get("baseline_stash_oids")
    if isinstance(raw_stashes, list):
        for st_oid in raw_stashes[:5]:
            if isinstance(st_oid, str) and st_oid and st_oid not in excluded:
                ext_treeishes.append(st_oid)
    # 2. Active in-progress git operation (`MERGE_HEAD`, `CHERRY_PICK_HEAD`, `REBASE_HEAD`, uncommitted `SQUASH_MSG`)
    gdir = _git_dir_path(repo_root)
    if gdir is not None:
        for ref_name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REBASE_HEAD"):
            rp = gdir / ref_name
            if rp.is_file():
                try:
                    sha = rp.read_text(encoding="utf-8", errors="replace").strip().splitlines()[0].strip()
                    if sha and sha not in excluded:
                        ext_treeishes.append(sha)
                except (OSError, IndexError):
                    pass
        sq_p = gdir / "SQUASH_MSG"
        if sq_p.is_file():
            try:
                sq_txt = sq_p.read_text(encoding="utf-8", errors="replace")
                ext_treeishes.extend(_extract_external_squash_shas(repo_root, sq_txt, excluded))
            except OSError:
                pass
    if not ext_treeishes:
        return newly_dirty
    prefix = _git_toplevel_prefix(repo_root)
    wt_oids = {p: _git_blob_sha1(repo_root / p) for p in newly_dirty}
    wt_oids = {p: oid for p, oid in wt_oids.items() if oid}
    if not wt_oids:
        return newly_dirty
    rem = set(wt_oids.keys())
    matched: set[str] = set()
    for treeish in ext_treeishes:
        if not rem:
            break
        tip_oids = _ls_blob_oids(repo_root, treeish, sorted(rem), prefix)
        for p in list(rem):
            if tip_oids.get(p) == wt_oids[p]:
                matched.add(p)
                rem.discard(p)
    # Also exclude currently unmerged conflict files during an active merge/rebase/cherry-pick
    if _git_in_progress_op(repo_root) in ("merge", "rebase", "cherry-pick"):
        matched.update(_git_unmerged_files(repo_root))
    return newly_dirty - matched


def _archive_dir_digest(arch_ch: Path) -> str:
    if not arch_ch.is_dir():
        return ""
    h = hashlib.sha256()
    try:
        items = [(p.relative_to(arch_ch).as_posix(), p) for p in arch_ch.rglob("*") if p.is_file()]
        for rel_p, p in sorted(items):
            h.update(rel_p.encode("utf-8", errors="replace"))
            h.update(b"\x00")
            h.update(p.read_bytes())
            h.update(b"\x00")
        return h.hexdigest()
    except OSError:
        return ""


def _verified_archived_change_info(
    repo_root: Path,
    baseline_head: str,
    baseline_dirty: set[str],
    arch_ch: Path,
    mod: object | None,
    *,
    from_turn_mv: bool,
    reconciled_archives: dict[str, str] | None = None,
    same_turn_created_proposals: set[str] | None = None,
) -> tuple[bool, set[str], bool]:
    rr = _safe_resolve(repo_root)
    ra = _safe_resolve(arch_ch) if arch_ch.exists() else arch_ch
    if rr is None or ra is None:
        return False, set(), False
    try:
        arch_rel = ra.relative_to(rr).as_posix() if arch_ch.exists() else arch_ch.relative_to(repo_root).as_posix()
    except ValueError:
        return False, set(), False
    m_ar = re.match(r"^((?:openspec/|specs/)?changes)/archive/([^/]+)$", arch_rel, re.I)
    if not m_ar or not arch_ch.is_dir():
        return False, set(), False
    ch_root, arch_name = m_ar.group(1), m_ar.group(2)
    if baseline_head and _git_ls_tree_ref(repo_root, baseline_head, arch_rel):
        return False, set(), False
    if reconciled_archives and arch_rel in reconciled_archives:
        cur_dig = _archive_dir_digest(arch_ch)
        if cur_dig and cur_dig == reconciled_archives.get(arch_rel):
            return True, _change_declared_files(arch_ch), False
        return False, set(), False
    prop = arch_ch / "proposal.md"
    if not prop.is_file() or _proposal_has_open_decisions(prop):
        return False, set(), False
    if _check_archived_change_completeness([arch_ch], repo_root):
        return False, set(), False

    stripped_slug = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", arch_name)
    cand_slugs = [stripped_slug] + ([arch_name] if arch_name != stripped_slug else [])

    if baseline_head:
        for slug in cand_slugs:
            orig_rel = f"{ch_root}/{slug}"
            if (repo_root / orig_rel).exists():
                continue
            base_prop = _git_show_ref(repo_root, baseline_head, f"{orig_rel}/proposal.md")
            if base_prop is None:
                continue
            with tempfile.TemporaryDirectory() as td:
                tmp_ch = Path(td) / slug
                tmp_ch.mkdir(parents=True)
                for fn in ("proposal.md", "design.md", "tasks.md", ".openspec.yaml"):
                    txt = _git_show_ref(repo_root, baseline_head, f"{orig_rel}/{fn}")
                    if txt is not None:
                        (tmp_ch / fn).write_text(txt, encoding="utf-8")
                for t_rel in _git_ls_tree_ref(repo_root, baseline_head, f"{orig_rel}/ai-hero/tickets"):
                    if t_rel.endswith(".md"):
                        txt = _git_show_ref(repo_root, baseline_head, t_rel)
                        if txt is not None:
                            dst_t = tmp_ch / "ai-hero" / "tickets" / Path(t_rel).name
                            dst_t.parent.mkdir(parents=True, exist_ok=True)
                            dst_t.write_text(txt, encoding="utf-8")
                declared = _change_declared_files(tmp_ch)
            if declared:
                return True, declared, False
            meta_txt = _git_show_ref(repo_root, baseline_head, f"{orig_rel}/.openspec.yaml") or ""
            meta = _parse_yaml_simple_exact(meta_txt)
            if meta.get("legacy_unscoped") is True:
                return True, set(), True
            max_lim = 24
            try:
                if meta.get("max_deltas") is not None:
                    max_lim = max(1, int(str(meta["max_deltas"])))
            except ValueError:
                pass
            spec_files = [p for p in _git_ls_tree_ref(repo_root, baseline_head, f"{orig_rel}/specs") if p.endswith("/spec.md")]
            base_reqs = sum(
                len(re.findall(r"(?m)^\s*###\s+Requirement\s*:", _strip_markdown_fences(_git_show_ref(repo_root, baseline_head, sf) or "")))
                for sf in spec_files
            )
            if base_reqs > max_lim or len(spec_files) > 4:
                return True, set(), True
            return True, set(), False

    for slug in cand_slugs:
        orig_rel = f"{ch_root}/{slug}"
        if (repo_root / orig_rel).exists():
            continue
        if (f"{orig_rel}/proposal.md" in baseline_dirty) or (from_turn_mv and not baseline_head):
            declared = _change_declared_files(arch_ch)
            if declared:
                return True, declared, False
            fp_mode = (
                mod.file_plan_status(arch_ch, repo_root=repo_root)
                if (mod is not None and hasattr(mod, "file_plan_status"))
                else "degraded_single_file"
            )
            return True, set(), fp_mode == "disabled_legacy"

    if from_turn_mv:
        same_turn_set = same_turn_created_proposals or set()
        for slug in cand_slugs:
            orig_rel = f"{ch_root}/{slug}"
            if (repo_root / orig_rel).exists() or orig_rel in same_turn_set or slug in same_turn_set:
                continue
            has_delta = (arch_ch / "specs").is_dir() and any((arch_ch / "specs").rglob("spec.md"))
            meta_p = arch_ch / ".openspec.yaml"
            meta = _parse_yaml_simple_exact(meta_p.read_text(encoding="utf-8", errors="replace")) if meta_p.is_file() else {}
            skip_ok = meta.get("skip_specs") is True
            tasks_p = arch_ch / "tasks.md"
            has_done_task = False
            if tasks_p.is_file():
                try:
                    t_body = _strip_markdown_fences(tasks_p.read_text(encoding="utf-8", errors="replace"))
                    has_done_task = any(re.match(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[[xX]\]", ln) for ln in t_body.splitlines())
                except OSError:
                    has_done_task = False
            if has_delta or (skip_ok and has_done_task):
                return True, _change_declared_files(arch_ch), False
    return False, set(), False


def _archived_meta_matches(repo_root: Path, rel: str, before: dict[str, object]) -> bool:
    m = re.match(r"^((?:openspec/|specs/)?changes)/(?!archive(?:/|$))([^/]+)/\.openspec\.yaml$", rel, re.I)
    if not m:
        return False
    arch_root = repo_root / m.group(1) / "archive"
    slug = m.group(2)
    if not arch_root.is_dir():
        return False
    try:
        for cand_dir in sorted(arch_root.iterdir()):
            if not cand_dir.is_dir() or (cand_dir.name != slug and not cand_dir.name.endswith(f"-{slug}")):
                continue
            arch_meta = cand_dir / ".openspec.yaml"
            if not arch_meta.is_file():
                continue
            after = _parse_yaml_simple_exact(arch_meta.read_text(encoding="utf-8", errors="replace"))
            if (
                after.get("legacy_unscoped") == before.get("legacy_unscoped")
                and after.get("max_deltas") == before.get("max_deltas")
                and (before.get("created") in (None, "") or after.get("created") == before.get("created"))
            ):
                return True
    except OSError:
        return False
    return False


def _git_reconcile_block_reason(
    repo_root: Path,
    session_id: str,
    agent_emergencies: set[str],
    *,
    last_merge_write: float,
    last_audit: float,
    last_index_check: float,
    edited_prod_files: set[str],
    edited_signal_files: set[str],
    archive_mv_dests: list[Path] | None = None,
    same_turn_created_proposals: set[str] | None = None,
    require_living_audit: bool = True,
) -> tuple[str | None, bool, dict[str, str]]:
    """Stop-time ground-truth git reconciliation against guard_check's session baseline."""
    srec = _read_guard_session_receipt(repo_root, session_id)
    if srec is None or not isinstance(srec.get("baseline_dirty"), list) or _emergency_active(repo_root, agent_emergencies):
        return None, False, {}
    baseline = {str(x) for x in srec["baseline_dirty"] if isinstance(x, str)}
    baseline_head = str(srec.get("baseline_head") or "").strip()
    raw_rlen = srec.get("baseline_reflog_len")
    baseline_reflog_len = raw_rlen if isinstance(raw_rlen, int) else None
    captured_outs = {str(x) for x in (srec.get("captured_output_files") or []) if isinstance(x, str)}
    reconciled_living = srec.get("reconciled_living_hashes") if isinstance(srec.get("reconciled_living_hashes"), dict) else {}
    reconciled_prod = srec.get("reconciled_prod_hashes") if isinstance(srec.get("reconciled_prod_hashes"), dict) else {}
    reconciled_archives = srec.get("reconciled_archives") if isinstance(srec.get("reconciled_archives"), dict) else {}

    for prev_arch_rel, prev_dig in reconciled_archives.items():
        if not isinstance(prev_arch_rel, str) or not isinstance(prev_dig, str):
            continue
        prev_ad = repo_root / prev_arch_rel
        if not prev_ad.is_dir() or _archive_dir_digest(prev_ad) != prev_dig:
            return (
                f"Ground-truth git check blocked: `{prev_arch_rel}` under `changes/archive/` was modified or deleted "
                "after being archived in this session. Revert archive tampering.",
                False,
                {},
            )

    cur_dirty = _git_dirty_files(repo_root)
    if cur_dirty is None:
        return None, False, {}
    committed_since, session_created_shas = (
        _git_committed_files_since(repo_root, baseline_head, baseline_reflog_len=baseline_reflog_len)
        if baseline_head
        else (set(), set())
    )
    newly_dirty = {
        r for r in ((cur_dirty - baseline) | committed_since)
        if r not in captured_outs and not _is_reconcile_noise(r, repo_root=repo_root)
    }
    newly_dirty = _filter_external_working_tree_files(repo_root, newly_dirty, srec, session_created_shas)
    if not newly_dirty:
        return None, False, {}

    mod = _load_spec_check()
    # 1. Protected `.openspec.yaml` tampering check vs session baseline_head
    ref_for_meta = baseline_head or "HEAD"
    for rel in sorted(newly_dirty):
        if re.search(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))[^/]+/\.openspec\.yaml$", rel, re.I):
            cur_file = repo_root / rel
            head_txt = _git_show_ref(repo_root, ref_for_meta, rel) or ""
            before = _parse_yaml_simple_exact(head_txt)
            if not cur_file.is_file() and _archived_meta_matches(repo_root, rel, before):
                continue
            cur_txt = cur_file.read_text(encoding="utf-8", errors="replace") if cur_file.is_file() else ""
            after = _parse_yaml_simple_exact(cur_txt)
            seen_pk: set[str] = set()
            for raw_ln in cur_txt.splitlines():
                ln = raw_ln.strip()
                if not ln or ln.startswith("#") or ":" not in ln:
                    continue
                k = ln.partition(":")[0].strip()
                low = k.lower()
                if low in ("legacy_unscoped", "max_deltas", "created"):
                    if k != low or low in seen_pk:
                        return f"Ground-truth git check blocked: invalid/duplicate protected key `{k}` in `{rel}`.", False, {}
                    seen_pk.add(low)
            if after.get("legacy_unscoped") != before.get("legacy_unscoped") or after.get("max_deltas") != before.get("max_deltas"):
                return (
                    f"Ground-truth git check blocked: `{rel}` modified protected metadata (`legacy_unscoped`/`max_deltas`) "
                    "during this session. Revert that change; only a human may grant overrides.",
                    False,
                    {},
                )
            if before.get("created") not in (None, "") and after.get("created") != before.get("created"):
                return (
                    f"Ground-truth git check blocked: `{rel}` altered or removed an existing `created:` date during this session.",
                    False,
                    {},
                )

    active_changes = _discover_active_change_dirs(repo_root)

    # 1b. [DRAIN-ONLY] ratchet check vs session baseline_head
    if mod is not None and hasattr(mod, "change_capacity_status"):
        for ch in active_changes:
            try:
                cap_st = mod.change_capacity_status(ch, baseline_ref=baseline_head or "HEAD")
                if cap_st.get("ratchet_exceeded_reasons"):
                    return (
                        f"Ground-truth git check blocked: `changes/{ch.name}/` exceeded [DRAIN-ONLY] ratchet "
                        f"({cap_st['ratchet_exceeded_reasons'][0]}). Revert additions or split into a new change.",
                        False,
                        {},
                    )
            except Exception:
                pass

    # 2. Direct living-spec edits caught on disk or in session commits
    dirty_living = [
        r for r in sorted(newly_dirty)
        if LIVING_SPEC_PATH_RE.match(r)
        and (not reconciled_living.get(r) or (_file_sha256(repo_root / r) or "__DELETED__") != reconciled_living.get(r))
    ]
    if dirty_living and last_merge_write < 0:
        if active_changes:
            slugs = ", ".join(f"`changes/{c.name}/`" for c in active_changes)
            return (
                f"Ground-truth git check blocked: living spec(s) {', '.join(f'`{x}`' for x in dirty_living)} "
                f"were modified directly while active change(s) ({slugs}) are in flight without `spec_check.py merge --write`.",
                False,
                {},
            )
        if require_living_audit and (last_audit < 0 or (_has_spec_index(repo_root) and last_index_check < 0)):
            return LIVING_SPEC_AUDIT_REASON, False, {}

    # 3. Approved in-progress & verified archived File Plan reconciliation
    approved_fp_union: set[str] = set()
    archived_approved_fp: set[str] = set()
    archived_brownfield_ok = False
    verified_archive_digests: dict[str, str] = {}
    in_progress_fp_slugs: list[str] = []
    has_unbounded_legacy = False
    degraded_undeclared_slugs: list[str] = []

    seen_arch: set[Path] = set()
    recently_archived: list[tuple[Path, bool]] = []
    for ad in (archive_mv_dests or []):
        rad = _safe_resolve(ad) or ad
        if ad.is_dir() and rad not in seen_arch:
            seen_arch.add(rad)
            recently_archived.append((ad, True))
    for rel in sorted(newly_dirty):
        m_ar = re.match(r"^((?:openspec/|specs/)?changes/archive/[^/]+)/", rel, re.I)
        if m_ar:
            ad = repo_root / m_ar.group(1)
            rad = (_safe_resolve(ad) or ad) if ad.exists() else ad
            if rad not in seen_arch:
                seen_arch.add(rad)
                recently_archived.append((ad, False))
    rr_res = _safe_resolve(repo_root)
    for arch_ch, from_mv in recently_archived:
        v_ok, v_fp, v_bf = _verified_archived_change_info(
            repo_root, baseline_head, baseline, arch_ch, mod,
            from_turn_mv=from_mv,
            reconciled_archives=reconciled_archives,
            same_turn_created_proposals=same_turn_created_proposals,
        )
        if v_ok:
            if v_fp:
                archived_approved_fp.update(v_fp)
            if v_bf:
                archived_brownfield_ok = True
            ra = _safe_resolve(arch_ch)
            if ra is not None and rr_res is not None:
                try:
                    arch_rel_s = ra.relative_to(rr_res).as_posix()
                    dig = _archive_dir_digest(arch_ch)
                    if dig:
                        verified_archive_digests[arch_rel_s] = dig
                except ValueError:
                    pass
        elif baseline_head and not from_mv:
            ra = _safe_resolve(arch_ch) if arch_ch.exists() else None
            try:
                arch_rel_s = ra.relative_to(rr_res).as_posix() if (ra and rr_res) else arch_ch.relative_to(repo_root).as_posix()
            except ValueError:
                arch_rel_s = str(arch_ch)
            return (
                f"Ground-truth git check blocked: `{arch_rel_s}` under `changes/archive/` was created, modified, or deleted "
                "directly without archiving an active change. Revert archive tampering.",
                False,
                {},
            )

    for ch in active_changes:
        prop = ch / "proposal.md"
        if not prop.is_file() or _proposal_has_open_decisions(prop):
            continue
        declared = _change_declared_files(ch)
        has_open_tasks = False
        tfs = [ch / "tasks.md"] if (ch / "tasks.md").is_file() else []
        td = ch / "ai-hero" / "tickets"
        if td.is_dir():
            tfs.extend(sorted(td.glob("*.md")))
        for tf in tfs:
            try:
                if any(re.match(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[[^xX\]]\]", ln) for ln in _strip_markdown_fences(tf.read_text(encoding="utf-8", errors="replace")).splitlines()):
                    has_open_tasks = True
                    break
            except OSError:
                continue
        if declared:
            approved_fp_union.update(declared)
            if has_open_tasks:
                in_progress_fp_slugs.append(ch.name)
        elif has_open_tasks:
            fp_mode = (
                mod.file_plan_status(ch, repo_root=repo_root)
                if (mod is not None and hasattr(mod, "file_plan_status"))
                else "degraded_single_file"
            )
            if fp_mode == "disabled_legacy":
                has_unbounded_legacy = True
            else:
                degraded_undeclared_slugs.append(ch.name)

    def _is_already_reconciled_prod(rel: str) -> bool:
        h = _file_sha256(repo_root / rel)
        return bool(reconciled_prod.get(rel) and h == reconciled_prod.get(rel))

    if in_progress_fp_slugs:
        unlisted_dirty: list[str] = []
        for rel in sorted(newly_dirty):
            if _is_already_reconciled_prod(rel):
                continue
            is_struct = _is_structural_boundary(rel)
            if not (_is_prod_source_path(rel, repo_root=repo_root) or is_struct):
                continue
            if archived_approved_fp and _file_plan_matches(rel, archived_approved_fp):
                continue
            if not _file_plan_matches(rel, approved_fp_union):
                unlisted_dirty.append(rel)
        if unlisted_dirty:
            slugs = ", ".join(f"`changes/{s}/`" for s in in_progress_fp_slugs)
            return (
                f"Ground-truth git check blocked: {', '.join(unlisted_dirty)} changed outside the "
                f"approved File Plan of in-progress {slugs}. Revert out-of-scope edits or update the File Plan.",
                False,
                {},
            )
    elif (not active_changes or degraded_undeclared_slugs) and not has_unbounded_legacy:
        unreconciled_struct: list[str] = []
        unreconciled_prod: list[str] = []
        for rel in sorted(newly_dirty):
            if _is_already_reconciled_prod(rel):
                continue
            if archived_approved_fp and _file_plan_matches(rel, archived_approved_fp):
                continue
            if _is_structural_boundary(rel):
                unreconciled_struct.append(rel)
            elif _is_prod_source_path(rel, repo_root=repo_root):
                unreconciled_prod.append(rel)
        if unreconciled_struct:
            return (
                f"Ground-truth git check blocked: structural boundary file(s) {', '.join(unreconciled_struct)} "
                "changed without an approved File Plan declaration. Create/update a change package with explicit paths.",
                False,
                {},
            )
        eff_unreconciled_count = len(unreconciled_prod)
        if eff_unreconciled_count == 2:
            deleted_p = [p for p in unreconciled_prod if not (repo_root / p).exists()]
            existing_p = [p for p in unreconciled_prod if (repo_root / p).exists()]
            if len(deleted_p) == 1 and len(existing_p) == 1:
                old_txt = _git_show_ref(repo_root, baseline_head or "HEAD", deleted_p[0])
                try:
                    new_txt = (repo_root / existing_p[0]).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    new_txt = None
                if old_txt is not None and new_txt is not None and old_txt == new_txt:
                    eff_unreconciled_count = 1
        max_unreconciled = 0 if (archive_mv_dests and archived_approved_fp and not archived_brownfield_ok) else 1
        if eff_unreconciled_count > max_unreconciled and not (archived_brownfield_ok and not active_changes):
            ctx_lbl = (
                f"active {', '.join(f'`changes/{s}/`' for s in degraded_undeclared_slugs)} has no `## File Plan`"
                if degraded_undeclared_slugs
                else "no approved `changes/<slug>/` covers this edit (Tier 0 single-file boundary)"
            )
            return (
                f"Ground-truth git check blocked: {len(unreconciled_prod)} production files changed "
                f"({', '.join(unreconciled_prod[:5])}) while {ctx_lbl}. Declare a `## File Plan` or revert extra edits.",
                False,
                {},
            )

    added_any = False
    for rel in sorted(newly_dirty):
        if _is_already_reconciled_prod(rel):
            continue
        if _is_high_signal_sync_path(rel) and rel not in edited_signal_files:
            edited_signal_files.add(rel)
            added_any = True
        if _is_prod_source_path(rel, repo_root=repo_root) and rel not in edited_prod_files:
            edited_prod_files.add(rel)
            added_any = True
    return None, added_any, verified_archive_digests


def _living_specs_already_reconciled(repo_root: Path | None, session_id: str) -> bool:
    if repo_root is None or not session_id:
        return False
    srec = _read_guard_session_receipt(repo_root, session_id)
    if srec is None:
        return False
    rec_liv = srec.get("reconciled_living_hashes")
    if not isinstance(rec_liv, dict) or not rec_liv:
        return False
    baseline = {str(x) for x in (srec.get("baseline_dirty") or []) if isinstance(x, str)}
    cur_dirty = _git_dirty_files(repo_root)
    if cur_dirty is None:
        return False
    for rel in cur_dirty - baseline:
        if LIVING_SPEC_PATH_RE.match(rel) and (_file_sha256(repo_root / rel) or "__DELETED__") != rec_liv.get(rel):
            return False
    return True


def _persist_reconciled_git_state(
    repo_root: Path,
    session_id: str,
    *,
    audited_living: bool,
    include_prod: bool = True,
    verified_archives: dict[str, str] | None = None,
) -> None:
    srec = _read_guard_session_receipt(repo_root, session_id)
    if srec is None or not isinstance(srec.get("baseline_dirty"), list):
        return
    baseline = {str(x) for x in srec["baseline_dirty"] if isinstance(x, str)}
    baseline_head = str(srec.get("baseline_head") or "").strip()
    raw_rlen = srec.get("baseline_reflog_len")
    baseline_reflog_len = raw_rlen if isinstance(raw_rlen, int) else None
    cur_dirty = _git_dirty_files(repo_root)
    if cur_dirty is None:
        return
    committed_since, _ = (
        _git_committed_files_since(repo_root, baseline_head, baseline_reflog_len=baseline_reflog_len)
        if baseline_head
        else (set(), set())
    )
    newly_dirty = {r for r in ((cur_dirty - baseline) | committed_since) if not _is_reconcile_noise(r, repo_root=repo_root)}
    rec_liv = dict(srec.get("reconciled_living_hashes") or {}) if isinstance(srec.get("reconciled_living_hashes"), dict) else {}
    rec_prod = dict(srec.get("reconciled_prod_hashes") or {}) if isinstance(srec.get("reconciled_prod_hashes"), dict) else {}
    rec_arch = dict(srec.get("reconciled_archives") or {}) if isinstance(srec.get("reconciled_archives"), dict) else {}
    changed = False
    for rel in newly_dirty:
        h = _file_sha256(repo_root / rel)
        if audited_living and LIVING_SPEC_PATH_RE.match(rel):
            liv_h = h or "__DELETED__"
            if rec_liv.get(rel) != liv_h:
                rec_liv[rel] = liv_h
                changed = True
        elif h and include_prod and (_is_prod_source_path(rel, repo_root=repo_root) or _is_high_signal_sync_path(rel)):
            if rec_prod.get(rel) != h:
                rec_prod[rel] = h
                changed = True
    if verified_archives:
        for arch_rel, dig in verified_archives.items():
            if arch_rel and dig and rec_arch.get(arch_rel) != dig:
                rec_arch[arch_rel] = dig
                changed = True
    if changed:
        srec["reconciled_living_hashes"] = rec_liv
        srec["reconciled_prod_hashes"] = rec_prod
        srec["reconciled_archives"] = rec_arch
        _write_guard_session_receipt(repo_root, session_id, srec)


def _extract_archive_mv_dest(seg: str, cur_cwd: Path | None) -> Path | None:
    """Resolve archive destination directory for `mv`, `git mv`, and `git -C <dir> mv` (Opus P0-2)."""
    toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(seg))
    if not toks:
        return None
    prog = Path(toks[0]).name
    eff_cwd = cur_cwd
    if prog == "git":
        sub = _git_subcommand_with_cwd(toks, cur_cwd)
        if not sub or sub[0] != "mv":
            return None
        args, eff_cwd = sub[1], sub[2]
    elif prog == "mv":
        args = toks[1:]
    else:
        return None
    pos = _non_flag_args(args)
    if len(pos) < 2:
        return None
    dst_raw = _expand_tilde(pos[-1])
    dst_p = Path(dst_raw)
    if not dst_p.is_absolute() and eff_cwd is not None:
        dst_p = eff_cwd / dst_p
    if dst_p.name == "archive" and dst_p.is_dir():
        cand = dst_p / Path(pos[-2]).name
        if cand.is_dir():
            return cand
    return dst_p if dst_p.is_dir() else None


def _check_archived_change_completeness(arch_dirs: list[Path], repo_root: Path | None) -> str | None:
    mod = _load_spec_check()
    if mod is None:
        return None
    for ad in arch_dirs:
        if not ad.is_dir():
            continue
        if hasattr(mod, "change_deltas_merged"):
            try:
                unmerged = mod.change_deltas_merged(ad, repo_root=repo_root)
                if unmerged:
                    return (
                        f"Blocked archive of `{ad.name}`: delta capability spec(s) {', '.join(unmerged)} "
                        "were NOT merged into living specs. Restore from archive, run `spec_check.py merge --write` "
                        "and `spec_check.py audit`, then re-archive."
                    )
            except Exception:
                pass
        if hasattr(mod, "drift_report"):
            try:
                dfindings, _ = mod.drift_report(ad, repo_root=repo_root, git_base=None, auto_git=False)
                hard = [f for f in dfindings if f.startswith(("ESCALATE", "UNCOVERED_REQ:"))]
                if hard:
                    return (
                        f"Blocked archive of `{ad.name}`: unresolved drift items remain ({'; '.join(hard[:3])}). "
                        "Complete or split them out before archiving."
                    )
            except Exception:
                pass
    return None


def active_harness_block_reason(
    entries: list[dict],
    final_text: str | None = None,
    cwd: str | None = None,
    session_id: str = "",
    persist_on_allow: bool = True,
    *,
    unverified_edit: bool = False,
    retry_pass: bool = False,
) -> str | None:
    """Check Active Harness Stop-hook gates & persist reconciled git state uniformly across claiming, neutral, and retry turns."""
    start = max((i for i, e in enumerate(entries) if _is_user_prompt(e)), default=-1)
    turn = entries[start + 1 :]
    failed_ids = _collect_failed_call_ids(turn)
    call_outputs = _collect_call_outputs(turn)
    drift_ok_ids = _collect_drift_report_ids(call_outputs)
    cwd_path = (_safe_resolve(Path(cwd)) or Path(cwd)) if cwd else None
    repo_root = _find_managed_root(cwd_path) if cwd_path is not None else None
    repo_root_res = _safe_resolve(repo_root) if repo_root is not None else None
    norm_cache: dict[tuple[str, Path | None], str] = {}
    step = 0
    last_spec_edit = -1.0
    last_spec_check = -1.0
    last_living_spec_edit = -1.0
    last_code_edit = -1.0
    last_merge_write = -1.0
    last_archive_mv = -1.0
    archive_mv_dests: list[Path] = []
    last_audit = -1.0
    last_index_check = -1.0
    last_spec_drift = -1.0
    last_sync_edit = -1.0
    edited_delta_spec = False
    transcript_text = ""
    agent_emergencies: set[str] = set()
    edited_code_paths: set[str] = set()
    edited_prod_files: set[str] = set()
    edited_signal_files: set[str] = set()
    turn_created_proposals: set[str] = set()
    pty_session_cwds: dict[str, Path] = {}
    persistent_cwd: list[Path | None] = [cwd_path]

    def _ensure_repo_root_for_path(raw_p: str, active_cwd: Path | None) -> Path | None:
        nonlocal repo_root, repo_root_res
        if repo_root is not None:
            return repo_root
        p = Path(_expand_tilde(raw_p.strip("<>'\"")))
        if not p.is_absolute() and active_cwd is not None:
            p = active_cwd / p
        found = _find_managed_root(p)
        if found is not None:
            repo_root = found
            repo_root_res = _safe_resolve(found)
            norm_cache.clear()
        return repo_root

    def _cached_norm_rel(raw_p: str, rr: Path | None, eff_cwd: Path | None) -> str:
        key = (raw_p, eff_cwd)
        if key not in norm_cache:
            norm_cache[key] = _norm_rel_path(raw_p, rr, eff_cwd, repo_root_res=repo_root_res)
        return norm_cache[key]

    def _record_path_edit(raw_p: str, at_step: float, active_cwd: Path | None) -> bool:
        nonlocal last_spec_edit, last_living_spec_edit, last_code_edit, last_sync_edit, edited_delta_spec
        norm_p = raw_p.strip("<>'\"").replace("\\", "/")
        if not norm_p:
            return False
        eff_cwd = active_cwd
        if (
            eff_cwd is not None
            and cwd_path is not None
            and eff_cwd != cwd_path
            and not Path(_expand_tilde(norm_p)).is_absolute()
            and not (eff_cwd / norm_p).exists()
            and (cwd_path / norm_p).exists()
        ):
            eff_cwd = cwd_path
        rr = _ensure_repo_root_for_path(norm_p, eff_cwd)
        rel_p = _cached_norm_rel(norm_p, rr, eff_cwd)
        if ".harness/emergency" in norm_p:
            agent_emergencies.add(rel_p or _strip_dot_slash(norm_p))
        if rr is not None:
            if not rel_p:
                return False
            is_chg_spec = bool(CHANGE_SPEC_REL_RE.match(rel_p))
            is_chg_mem = bool(CHANGE_MEMORY_REL_RE.match(rel_p))
            is_chg_delta = bool(CHANGE_DELTA_SPEC_REL_RE.match(rel_p))
        else:
            is_chg_spec = bool(CHANGE_SPEC_PATH_RE.search(norm_p))
            is_chg_mem = bool(CHANGE_MEMORY_PATH_RE.search(norm_p))
            is_chg_delta = bool(CHANGE_DELTA_SPEC_PATH_RE.search(norm_p))
        if is_chg_spec:
            if not is_chg_mem:
                last_spec_edit = max(last_spec_edit, at_step)
            if is_chg_delta:
                edited_delta_spec = True
            return True
        if _is_living_spec_path(norm_p, rr, active_cwd, repo_root_res=repo_root_res):
            last_living_spec_edit = max(last_living_spec_edit, at_step)
            return True
        if _is_high_signal_sync_path(rel_p):
            edited_signal_files.add(rel_p)
            last_sync_edit = max(last_sync_edit, at_step)
        if _is_prod_source_path(rel_p, repo_root=rr):
            edited_prod_files.add(rel_p)
            last_sync_edit = max(last_sync_edit, at_step)
        if not rel_p.lower().endswith(DOC_SUFFIXES) and not rel_p.lower().endswith(BACKUP_SUFFIXES):
            last_code_edit = max(last_code_edit, at_step)
            edited_code_paths.add(rel_p)
        return False

    def inspect_cmd(
        cmd: str,
        failed: bool,
        call_id: str | None = None,
        base_cwd: Path | None = None,
        pty_sid: str | None = None,
        _depth: int = 0,
        _scratch_scripts: dict[str, str] | None = None,
    ) -> None:
        nonlocal last_spec_edit, last_spec_check, last_living_spec_edit, last_code_edit
        nonlocal last_merge_write, last_archive_mv, last_audit, last_index_check
        nonlocal last_spec_drift, last_sync_edit, edited_delta_spec
        if _depth > 3:
            return
        hook_denied = bool(call_id and call_id in call_outputs and HOOK_DENY_OUTPUT_RE.search(call_outputs[call_id]))
        allow_drift_only = failed and bool(call_id and call_id in drift_ok_ids) and not hook_denied
        if failed and not allow_drift_only:
            return

        if pty_sid and pty_sid in pty_session_cwds:
            cur_cwd: Path | None = pty_session_cwds[pty_sid]
        elif base_cwd is not None:
            cur_cwd = base_cwd
        else:
            cur_cwd = cwd_path
        dir_stack: list[Path | None] = []
        loop_vars: dict[str, list[str]] = {}
        scope_stack: list[tuple[Path | None, list[Path | None], dict[str, list[str]]]] = []
        scratch_scripts: dict[str, str] = dict(_scratch_scripts) if _scratch_scripts else {}
        created_scratch: set[str] = set()

        marked, heredocs = _parse_heredocs(cmd)
        hd_by_idx = {hd["idx"]: hd for hd in heredocs}
        out_txt = call_outputs.get(call_id) if (call_id and call_id in call_outputs) else None

        prev_sep = ""
        prev_was_false = False
        for seg_idx, (seg, enters, exits, sep_after) in enumerate(split_segments_with_scopes(marked)):
            for _ in range(enters):
                scope_stack.append((cur_cwd, list(dir_stack), dict(loop_vars)))
            try:
                seg_step = step + seg_idx * 0.001
                if not seg:
                    continue
                if prev_sep == "&&" and prev_was_false:
                    prev_sep = sep_after
                    continue

                seg_hd_ids = re.findall(r"<<HEREDOC_(\d+)", seg) if "<<HEREDOC_" in seg else []
                seg_clean = re.sub(r"<<HEREDOC_\d+", " ", seg) if seg_hd_ids else seg
                stripped_toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(seg_clean))
                prog = Path(stripped_toks[0]).name if stripped_toks else ""

                if ">" in seg_clean:
                    unq = _strip_quoted(seg_clean)
                    for mr in REDIRECT_RE.finditer(seg_clean):
                        if mr.start() < len(unq) and unq[mr.start()] == " ":
                            continue
                        rt = _expand_tilde((mr.group(1) or mr.group(2) or mr.group(3) or "").strip("'\""))
                        if SCRATCH_TARGET_RE.match(rt):
                            created_scratch.add(rt)
                            if seg_hd_ids:
                                scratch_scripts[rt] = "\n".join(hd_by_idx[h]["body"] for h in seg_hd_ids if h in hd_by_idx)
                            elif prog in ("echo", "printf") and len(stripped_toks) > 1:
                                scratch_scripts[rt] = " ".join(stripped_toks[1:])

                for hm_idx in seg_hd_ids:
                    hd = hd_by_idx.get(hm_idx)
                    if hd and HEREDOC_INTERPRETER_RE.match(hd["opener"]):
                        if prog in SHELL_PROGS:
                            inspect_cmd(hd["body"], False, call_id=None, base_cwd=cur_cwd, _depth=_depth + 1, _scratch_scripts=scratch_scripts)
                        else:
                            is_py = prog.startswith("python") or bool(re.search(r"\bpython(?:\d+(?:\.\d+)*)?\b", hd["opener"]))
                            _, hd_paths = _extract_inline_script_info(hd["body"], is_python=is_py)
                            for hp in hd_paths:
                                _record_path_edit(hp, seg_step, cur_cwd)

                m_for = re.match(r"^\s*for\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\s+(.+)$", seg_clean)
                if m_for:
                    loop_vars[m_for.group(1)] = _shlex_tokens(m_for.group(2))
                    prev_sep = sep_after
                    prev_was_false = False
                    continue

                if prog == "false":
                    prev_sep = sep_after
                    prev_was_false = True
                    continue

                if prog == "cd" and len(stripped_toks) >= 2:
                    target_dir = _expand_tilde(stripped_toks[1])
                    base = cur_cwd if cur_cwd is not None else repo_root
                    if base is not None and target_dir != "-" and "$" not in target_dir:
                        nd = Path(target_dir)
                        res_d = _safe_resolve(nd if nd.is_absolute() else (base / nd))
                        if res_d is not None:
                            cur_cwd = res_d
                    prev_sep = sep_after
                    prev_was_false = False
                    continue
                if prog == "pushd" and len(stripped_toks) >= 2:
                    dir_stack.append(cur_cwd)
                    target_dir = _expand_tilde(stripped_toks[1])
                    base = cur_cwd if cur_cwd is not None else repo_root
                    if base is not None and "$" not in target_dir:
                        nd = Path(target_dir)
                        res_d = _safe_resolve(nd if nd.is_absolute() else (base / nd))
                        if res_d is not None:
                            cur_cwd = res_d
                    prev_sep = sep_after
                    prev_was_false = False
                    continue
                if prog == "popd":
                    if dir_stack:
                        cur_cwd = dir_stack.pop()
                    prev_sep = sep_after
                    prev_was_false = False
                    continue

                nested_scripts = _extract_nested_shell_scripts(stripped_toks)
                if nested_scripts:
                    for ns in nested_scripts:
                        inspect_cmd(ns, False, call_id=None, base_cwd=cur_cwd, _depth=_depth + 1, _scratch_scripts=scratch_scripts)
                    prev_sep = sep_after
                    prev_was_false = False
                    continue
                s_info = _scratch_script_of_segment(stripped_toks, scratch_scripts, created_scratch)
                if s_info is not None and s_info[0] in SHELL_PROGS and s_info[1] is not None:
                    inspect_cmd(s_info[1], False, call_id=None, base_cwd=cur_cwd, _depth=_depth + 1, _scratch_scripts=scratch_scripts)
                    prev_sep = sep_after
                    prev_was_false = False
                    continue

                spec_kind = _match_spec_tool_segment(seg_clean)
                masked_exit = sep_after in ("|", "||")
                if allow_drift_only:
                    if spec_kind == "drift" and _spec_output_satisfies("drift", out_txt, masked_exit):
                        last_spec_drift = max(last_spec_drift, seg_step)
                        prev_sep = sep_after
                        prev_was_false = False
                        continue
                    if prev_sep == "&&":
                        prev_sep = sep_after
                        continue
                else:
                    kind = _archive_segment_kind(seg_clean)
                    if kind == "mv":
                        last_archive_mv = max(last_archive_mv, seg_step)
                        dest_p = _extract_archive_mv_dest(seg_clean, cur_cwd)
                        if dest_p is not None and dest_p not in archive_mv_dests:
                            archive_mv_dests.append(dest_p)
                        prev_sep = sep_after
                        prev_was_false = False
                        continue
                    if kind == "mkdir":
                        prev_sep = sep_after
                        prev_was_false = False
                        continue
                    if spec_kind is not None:
                        if spec_kind == "init":
                            m_init = re.search(r"\binit\s+([^\s'\";&|]+)", seg_clean)
                            if m_init and not m_init.group(1).startswith("-"):
                                turn_created_proposals.add(m_init.group(1))
                        elif _spec_output_satisfies(spec_kind, out_txt, masked_exit):
                            if spec_kind == "merge_write":
                                last_merge_write = max(last_merge_write, seg_step)
                            elif spec_kind == "validate":
                                last_spec_check = max(last_spec_check, seg_step)
                            elif spec_kind == "drift":
                                last_spec_drift = max(last_spec_drift, seg_step)
                            elif spec_kind == "audit":
                                last_audit = max(last_audit, seg_step)
                            elif spec_kind == "check_indexes":
                                last_index_check = max(last_index_check, seg_step)
                        prev_sep = sep_after
                        prev_was_false = False
                        continue

                reverted_raw = _extract_git_head_revert_paths_from_seg(seg_clean, cur_cwd)
                if reverted_raw:
                    for rv in reverted_raw:
                        rr = _ensure_repo_root_for_path(rv, cur_cwd)
                        r_rel = _cached_norm_rel(rv, rr, cur_cwd)
                        if r_rel:
                            edited_prod_files.discard(r_rel)
                            edited_signal_files.discard(r_rel)
                            edited_code_paths.discard(r_rel)
                    prev_sep = sep_after
                    prev_was_false = False
                    continue

                if _segment_writes(seg_clean, scratch_scripts=scratch_scripts, created_scratch=created_scratch):
                    write_targets = _shell_write_target_paths(
                        seg_clean, cwd_path=cur_cwd, loop_vars=loop_vars,
                        scratch_scripts=scratch_scripts, created_scratch=created_scratch,
                    )
                    is_in_place_edit = bool(re.match(r"^\s*(?:sed|gsed|perl|patch)\b", seg_clean))
                    matched_spec = False
                    for raw_t in write_targets:
                        if _record_path_edit(raw_t, seg_step, cur_cwd):
                            matched_spec = True
                        if not is_in_place_edit:
                            rr_t = repo_root or _find_managed_root(cur_cwd)
                            rel_t = _cached_norm_rel(raw_t, rr_t, cur_cwd)
                            m_pt = re.match(r"^((?:openspec/|specs/)?changes/([^/]+))/proposal\.md$", rel_t or "", re.I)
                            if m_pt and m_pt.group(2).lower() != "archive":
                                turn_created_proposals.add(m_pt.group(1))
                                turn_created_proposals.add(m_pt.group(2))
                    if not matched_spec:
                        last_code_edit = max(last_code_edit, seg_step)
                prev_sep = sep_after
                prev_was_false = False
            finally:
                for _ in range(exits):
                    if scope_stack:
                        cur_cwd, dir_stack, loop_vars = scope_stack.pop()

        if pty_sid and cur_cwd is not None:
            pty_session_cwds[pty_sid] = cur_cwd
        if cur_cwd is not None and _depth == 0:
            persistent_cwd[0] = cur_cwd

    def record(name: str, args: object, call_id: str | None = None) -> None:
        if name == "exec":
            for sub_name, sub_args in _extract_codex_exec_calls(args):
                record(sub_name, sub_args, call_id)
            return
        failed = bool(call_id and call_id in failed_ids)
        parsed = _parse_args(args)
        has_explicit_cwd = isinstance(parsed, dict) and any(
            isinstance(parsed.get(k), str) and str(parsed.get(k)).strip()
            for k in ("workdir", "Cwd", "cwd")
        )
        eff_cwd = _tool_cwd(parsed, cwd_path) if has_explicit_cwd else (persistent_cwd[0] if name == "Bash" else cwd_path)
        pty_sid = str(parsed.get("session_id") or "") if isinstance(parsed, dict) and name in ("exec_command", "write_stdin") else ""
        if _is_edit_tool(name, parsed):
            if not failed:
                paths = _extract_edited_paths(name, parsed)
                is_create_tool = name in ("Write", "write_file", "write_to_file", "create_file")
                for p in paths:
                    _record_path_edit(p, step, eff_cwd)
                    if is_create_tool:
                        rr_p = repo_root or _find_managed_root(eff_cwd)
                        rel_pr = _cached_norm_rel(p, rr_p, eff_cwd)
                        m_pr = re.match(r"^((?:openspec/|specs/)?changes/([^/]+))/proposal\.md$", rel_pr or "", re.I)
                        if m_pr and m_pr.group(2).lower() != "archive":
                            turn_created_proposals.add(m_pr.group(1))
                            turn_created_proposals.add(m_pr.group(2))
            if _is_mcp_apply_edits(name) and isinstance(parsed, dict):
                vcmd = parsed.get("verify")
                if isinstance(vcmd, str) and vcmd.strip():
                    inspect_cmd(vcmd, failed, call_id=call_id, base_cwd=eff_cwd)
        elif _is_mcp_run_checks(name) and isinstance(parsed, dict):
            raw_cmds = parsed.get("commands")
            if isinstance(raw_cmds, str):
                try:
                    raw_cmds = json.loads(raw_cmds)
                except json.JSONDecodeError:
                    raw_cmds = []
            for item in raw_cmds or []:
                if isinstance(item, dict):
                    cstr = item.get("command")
                    c_cwd = _tool_cwd(item, eff_cwd)
                elif isinstance(item, str):
                    cstr = item
                    c_cwd = eff_cwd
                else:
                    continue
                if isinstance(cstr, str) and cstr.strip():
                    inspect_cmd(cstr, failed, call_id=call_id, base_cwd=c_cwd)
        elif name in RUN_TOOLS:
            cmd = _command_of(parsed)
            if cmd:
                inspect_cmd(cmd, failed, call_id=call_id, base_cwd=eff_cwd, pty_sid=pty_sid or None)

    for row_idx, e in enumerate(turn):
        etype = e.get("type")
        if etype == "assistant":
            msg = e.get("message")
            for c in (msg.get("content", []) if isinstance(msg, dict) else []) or []:
                if not isinstance(c, dict):
                    continue
                step += 1
                if c.get("type") == "tool_use":
                    record(c.get("name", ""), c.get("input"), c.get("id"))
                elif c.get("type") == "text":
                    transcript_text = c.get("text", "")
        elif etype == "PLANNER_RESPONSE":
            content = e.get("content")
            if isinstance(content, str) and content:
                transcript_text = content
            for tc_idx, tc in enumerate(e.get("tool_calls") or []):
                if isinstance(tc, dict):
                    step += 1
                    cid = tc.get("id") or tc.get("call_id") or f"agy:{row_idx}:{tc_idx}"
                    record(tc.get("name", ""), tc.get("args"), str(cid))
        elif etype == "response_item":
            p = e.get("payload", {})
            if not isinstance(p, dict):
                continue
            ptype = p.get("type")
            if ptype in ("function_call", "custom_tool_call"):
                step += 1
                record(p.get("name", ""), p.get("arguments", p.get("input")), p.get("call_id") or p.get("id"))
            elif ptype == "message" and p.get("role") == "assistant":
                parts = p.get("content", [])
                if isinstance(parts, list):
                    texts = [c.get("text", "") for c in parts if isinstance(c, dict) and c.get("type") in ("output_text", "text")]
                    if texts:
                        transcript_text = "".join(texts)

    idx_ok = (not _has_spec_index(repo_root)) or (last_index_check >= max(last_merge_write, last_living_spec_edit))
    audited_living = (
        (last_merge_write >= 0 and last_audit >= last_merge_write and idx_ok)
        or (last_living_spec_edit >= 0 and last_audit >= last_living_spec_edit and idx_ok)
    )

    arch_err: str | None = None
    if last_archive_mv >= 0 and archive_mv_dests and not _emergency_active(repo_root, agent_emergencies):
        arch_err = _check_archived_change_completeness(archive_mv_dests, repo_root)
        if arch_err and not retry_pass:
            return arch_err

    same_turn_created_proposals: set[str] = set()
    if turn_created_proposals and archive_mv_dests:
        pre_props: set[str] = set()
        if repo_root is not None and session_id:
            srec_pre = _read_guard_session_receipt(repo_root, session_id)
            if isinstance(srec_pre, dict) and isinstance(srec_pre.get("preexisting_proposals"), list):
                pre_props = {str(x) for x in srec_pre["preexisting_proposals"]}
        prior_blob = json.dumps(entries[:start], ensure_ascii=False) if start > 0 else ""
        for item in turn_created_proposals:
            if item in pre_props or (prior_blob and item in prior_blob):
                continue
            same_turn_created_proposals.add(item)

    text = final_text if final_text is not None else transcript_text
    claiming = claims_success(text)
    turn_had_sync_edits = last_sync_edit >= 0

    # Unified ground-truth git reconciliation choke-point (Opus P0-1 & Carbon P1-2):
    # Runs on claiming, neutral, AND retry turns so legitimate work is ALWAYS reconciled into hashes,
    # while out-of-plan/tampering violations are NEVER silently laundered into reconciled state.
    git_block: str | None = None
    added_dirty_prod = False
    verified_archive_digests: dict[str, str] = {}
    if repo_root is not None and session_id:
        git_block, added_dirty_prod, verified_archive_digests = _git_reconcile_block_reason(
            repo_root, session_id, agent_emergencies,
            last_merge_write=last_merge_write, last_audit=last_audit, last_index_check=last_index_check,
            edited_prod_files=edited_prod_files, edited_signal_files=edited_signal_files,
            archive_mv_dests=archive_mv_dests,
            same_turn_created_proposals=same_turn_created_proposals,
            require_living_audit=claiming,
        )

    is_pure_merge_or_archive_turn = (last_merge_write >= 0 or last_archive_mv >= 0) and not turn_had_sync_edits
    synced_this_turn = edited_delta_spec or is_pure_merge_or_archive_turn or (last_spec_drift >= last_sync_edit and last_spec_drift >= 0)

    def _update_unsynced_watermark() -> None:
        if not (persist_on_allow and repo_root is not None and session_id):
            return
        srec_u = _read_guard_session_receipt(repo_root, session_id)
        if not isinstance(srec_u, dict):
            return
        if synced_this_turn:
            if srec_u.get("unsynced_prod_files") or srec_u.get("unsynced_code_turns"):
                srec_u["unsynced_prod_files"] = []
                srec_u["unsynced_code_turns"] = 0
                _write_guard_session_receipt(repo_root, session_id, srec_u)
        elif edited_prod_files or edited_signal_files:
            prev_p = set(srec_u.get("unsynced_prod_files", []))
            prev_t = int(srec_u.get("unsynced_code_turns", 0))
            srec_u["unsynced_prod_files"] = sorted(prev_p | set(edited_prod_files))
            srec_u["unsynced_code_turns"] = prev_t + 1
            _write_guard_session_receipt(repo_root, session_id, srec_u)

    # Retry pass (`stop_hook_active` / AGY continuation): NEVER re-block, but DO reconcile clean disk state!
    if retry_pass:
        if repo_root is not None and session_id and git_block is None and arch_err is None:
            _persist_reconciled_git_state(
                repo_root, session_id,
                audited_living=audited_living,
                include_prod=not unverified_edit,
                verified_archives=verified_archive_digests,
            )
            _update_unsynced_watermark()
        return None

    # Neutral non-claiming turn (Opus P0-1 & Carbon P1-2):
    # - Hard ground-truth git violations still block (cannot launder out-of-plan edits via neutral summary).
    # - Clean turns reconcile prod hashes (iff verified!) + living/archive hashes + spec-sync watermark so Turn N+1 never false-blocks!
    if not claiming:
        if git_block is not None:
            return git_block
        if persist_on_allow and repo_root is not None and session_id:
            _persist_reconciled_git_state(
                repo_root, session_id,
                audited_living=audited_living,
                include_prod=not unverified_edit,
                verified_archives=verified_archive_digests,
            )
            _update_unsynced_watermark()
        return None

    if git_block is not None:
        return git_block
    if verified_archive_digests and not persist_on_allow and repo_root is not None and session_id:
        _persist_reconciled_git_state(
            repo_root, session_id, audited_living=False, include_prod=False,
            verified_archives=verified_archive_digests,
        )
    if added_dirty_prod and not turn_had_sync_edits and last_merge_write < 0 and last_archive_mv < 0:
        last_sync_edit = float(step)
        synced_this_turn = edited_delta_spec or is_pure_merge_or_archive_turn or (last_spec_drift >= last_sync_edit and last_spec_drift >= 0)

    if last_spec_edit >= 0 and last_spec_check < last_spec_edit:
        archived_after_edit = last_archive_mv >= last_spec_edit
        merged_and_audited = last_merge_write >= last_spec_edit and last_audit >= last_merge_write
        if not (archived_after_edit or merged_and_audited):
            return SPEC_VALIDATE_REASON

    if last_living_spec_edit >= 0:
        if last_audit < last_living_spec_edit:
            return LIVING_SPEC_AUDIT_REASON
        if _has_spec_index(repo_root) and last_index_check < last_living_spec_edit:
            return LIVING_SPEC_AUDIT_REASON

    if last_code_edit >= 0 and repo_root is not None and _has_open_active_decisions(repo_root, agent_emergencies, edited_code_paths):
        return OPEN_DEC_REASON

    if last_merge_write >= 0:
        if last_audit < last_merge_write:
            return ARCHIVE_AUDIT_REASON
        if _has_spec_index(repo_root) and last_index_check < last_merge_write:
            return ARCHIVE_AUDIT_REASON
    elif last_archive_mv >= 0:
        if not _living_specs_already_reconciled(repo_root, session_id):
            if last_audit < 0:
                return ARCHIVE_AUDIT_REASON
            if _has_spec_index(repo_root) and last_index_check < 0:
                return ARCHIVE_AUDIT_REASON

    # [DEC-04] High-SNR + cross-turn cumulative Vibe Spec sync Stop gate
    srec_sync = _read_guard_session_receipt(repo_root, session_id) if (repo_root is not None and session_id) else None
    prev_unsynced_prod = set(srec_sync.get("unsynced_prod_files", [])) if isinstance(srec_sync, dict) else set()
    prev_unsynced_turns = int(srec_sync.get("unsynced_code_turns", 0)) if isinstance(srec_sync, dict) else 0

    if repo_root is not None and not synced_this_turn and (last_sync_edit >= 0 or bool(edited_prod_files) or bool(edited_signal_files)):
        cum_prod = prev_unsynced_prod | set(edited_prod_files)
        cum_turns = prev_unsynced_turns + (1 if (edited_prod_files or edited_signal_files) else 0)
        hard_sync = bool(edited_signal_files and (edited_prod_files or cum_prod))
        multi_file_sync = len(cum_prod) >= 2 or (cum_turns >= 3 and bool(cum_prod))
        if _has_active_spec_bearing_change(repo_root, agent_emergencies):
            if hard_sync:
                return SPEC_SYNC_REASON
            if multi_file_sync and not SPEC_SYNC_EXEMPT_RE.search(text):
                return SPEC_SYNC_REASON
        if persist_on_allow and isinstance(srec_sync, dict) and session_id:
            srec_sync["unsynced_prod_files"] = sorted(cum_prod)
            srec_sync["unsynced_code_turns"] = cum_turns
            _write_guard_session_receipt(repo_root, session_id, srec_sync)
    elif persist_on_allow and synced_this_turn and isinstance(srec_sync, dict) and session_id:
        if srec_sync.get("unsynced_prod_files") or srec_sync.get("unsynced_code_turns"):
            srec_sync["unsynced_prod_files"] = []
            srec_sync["unsynced_code_turns"] = 0
            _write_guard_session_receipt(repo_root, session_id, srec_sync)

    if persist_on_allow and repo_root is not None and session_id:
        _persist_reconciled_git_state(
            repo_root, session_id, audited_living=audited_living, include_prod=True,
            verified_archives=verified_archive_digests,
        )
    return None


def main() -> int:
    is_agy = False
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        is_agy = _is_antigravity(payload)
        cwd = payload.get("cwd") or (payload.get("workspacePaths") or [None])[0]
        guard_mode = read_guard_mode(__file__)

        if is_agy:
            reason = payload.get("terminationReason")
            exec_num = payload.get("executionNum", 0)
            is_retry = bool(
                payload.get("continuationActive") is True
                or (isinstance(exec_num, int) and exec_num > 0)
            )
            if reason and reason != "NO_TOOL_CALL" and not is_retry:
                print(json.dumps({"decision": "allow"}))
                return 0
            raw_tp = _resolve_agy_transcript(payload)
            path = Path(raw_tp) if raw_tp else Path("")
            if path.is_file():
                entries = _entries(path)
                sid = str(payload.get("conversationId") or "")
                unverified, sb = _eval_verification_state(entries)
                if is_retry:
                    active_harness_block_reason(entries, cwd=cwd, session_id=sid, persist_on_allow=not unverified, unverified_edit=unverified, retry_pass=True)
                    print(json.dumps({"decision": "allow"}))
                    return 0
                ah_reason = active_harness_block_reason(entries, cwd=cwd, session_id=sid, persist_on_allow=not sb, unverified_edit=unverified)
                if ah_reason and guard_mode == "warn":
                    log_guard_warning(f"[claim-check] {ah_reason}")
                    ah_reason = None
                if sb and ah_reason:
                    print(json.dumps({"decision": "continue", "reason": f"{REASON}\n\nAlso required: {ah_reason}"}))
                elif sb:
                    print(json.dumps({"decision": "continue", "reason": REASON}))
                elif ah_reason:
                    print(json.dumps({"decision": "continue", "reason": ah_reason}))
                elif review_needs_refutation(entries):
                    print(json.dumps({"decision": "continue", "reason": REVIEW_REASON}))
                else:
                    print(json.dumps({"decision": "allow"}))
            else:
                print(json.dumps({"decision": "allow"}))
            return 0

        raw_tp = payload.get("transcript_path")
        if (not isinstance(raw_tp, str) or not raw_tp.strip()) and payload.get("session_id"):
            raw_tp = _resolve_codex_transcript(str(payload.get("session_id")))
        path = Path(raw_tp) if isinstance(raw_tp, str) and raw_tp.strip() else Path("")
        if not str(path) or not path.is_file():
            return 0
        entries = _entries(path)
        final = payload.get("last_assistant_message")
        sid = str(payload.get("session_id") or "")
        unverified, sb = _eval_verification_state(entries, final)
        if payload.get("stop_hook_active"):
            active_harness_block_reason(entries, final, cwd=cwd, session_id=sid, persist_on_allow=not unverified, unverified_edit=unverified, retry_pass=True)
            return 0
        ah_reason = active_harness_block_reason(entries, final, cwd=cwd, session_id=sid, persist_on_allow=not sb, unverified_edit=unverified)
        if ah_reason and guard_mode == "warn":
            log_guard_warning(f"[claim-check] {ah_reason}")
            ah_reason = None
        if sb and ah_reason:
            print(json.dumps({"decision": "block", "reason": f"{REASON}\n\nAlso required: {ah_reason}"}))
        elif sb:
            print(json.dumps({"decision": "block", "reason": REASON}))
        elif ah_reason:
            print(json.dumps({"decision": "block", "reason": ah_reason}))
        elif review_needs_refutation(entries, final):
            print(json.dumps({"decision": "block", "reason": REVIEW_REASON}))
    except Exception:
        if is_agy:
            print(json.dumps({"decision": "allow"}))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
