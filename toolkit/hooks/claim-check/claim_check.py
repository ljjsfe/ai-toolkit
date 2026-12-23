#!/usr/bin/env python3
"""Stop hook: block a completion claim made after editing files without running anything.

Fires when, in the current turn, the assistant edited or wrote workspace files, ran no
command (or browser verification tool) after the last edit, and its final message claims
success. Blocks once per stop and tells the agent to verify. Fails open on any error.

Supports Claude Code, Antigravity (agy), and Codex Stop hook payloads and transcripts.
A tripwire, not proof. A shell command counts as a run unless every part of it is read-only
(ls, cat, grep, git status, ...); a shell command that writes files (sed -i, redirection, tee,
git apply, a Python heredoc that writes) counts as an edit, and as a run only if a non-read-only
part follows the write.
"""
from __future__ import annotations

from datetime import datetime, timezone
import ast
import glob
import hashlib
import importlib.util
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path

EDIT_TOOLS = frozenset({
    "Edit", "MultiEdit", "Write", "NotebookEdit",
    "edit_file", "write_file",
    "write_to_file", "replace_file_content", "multi_replace_file_content",
    "apply_patch",
})
RUN_TOOLS = frozenset({
    "Bash",
    "run_command",
    "exec_command", "shell", "shell_command", "unified_exec",
})
RUN_TOOL_PREFIXES = (
    "mcp__playwright__", "mcp__chrome", "mcp__claude-in-chrome__",
    "mcp__claude_browser__", "browser_",
)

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
# A claim preceded closely in the same clause by a negation or conditional ("not verified",
# "haven't fixed", "if tests pass", "还没完成") is not an unverified completion claim.
NEGATION_EN = re.compile(
    r"\b(not|never|no|cannot|without|if|once|when|until|whether)\b|n't\b",
    re.IGNORECASE,
)
NEGATION_ZH = re.compile(r"[没未不尚若如]")
CLAUSE_SPLIT = re.compile(r"[.!?;:,\n—–。！？；：，、]")
INJECTED_PREFIXES = (
    "<task-notification",
    "<system-reminder",
    "<local-command",
    "<command-",
    "<SYSTEM_MESSAGE>",
    "<environment_context",
    "<permissions",
    "<collaboration_mode",
    "<hook_prompt",
    "<INSTRUCTIONS>",
    "# AGENTS.md instructions",
    "Caveat:",
    "[Request interrupted",
)
INJECTED_BLOCK_RE = re.compile(
    r"<(?:INSTRUCTIONS|environment_context|hook_prompt\b[^>]*|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*?"
    r"</(?:INSTRUCTIONS|environment_context|hook_prompt|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>",
    re.S,
)
TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024
# code-review iron law 6: a P0/P1 finding needs an independent refutation before it is reported.
# Prose alone was skipped in practice (gstack's /review evals); this enforces it where the transcript
# shows subagent calls (Claude Code). The skill's own fallback, a "self-checked" label, satisfies it.
SUBAGENT_TOOLS = frozenset({
    "Agent", "Task", "SendMessage",
    "invoke_subagent", "send_message", "swarm",
    "spawn_agent", "subagent", "dispatch_agent",
})
MCP_APPLY_EDITS_RE = re.compile(r"(?:^|[_-])(?:fast_)?apply_edits$")
MCP_RUN_CHECKS_RE = re.compile(r"(?:^|[_-])(?:fast_)?run_checks$")
PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(?:(?:Add|Update|Delete)\s+File|Move\s+to):\s+(.+?)\s*$", re.M)
HOOK_DENY_OUTPUT_RE = re.compile(r'"permissionDecision"\s*:\s*"deny"|"decision"\s*:\s*"deny"', re.I)
FAILED_OUTPUT_RE = re.compile(
    r"(?:^|\n)\s*(?:Exit code|Command exited with code|Process exited with code|VERIFY FAIL \(exit)\s*:?\s*[1-9]\d*|"
    r'"exit_code"\s*:\s*[1-9]\d*|exec_command failed:|'
    r'"permissionDecision"\s*:\s*"deny"|"decision"\s*:\s*"deny"|'
    r"apply_patch verification failed|Failed to (?:read file|find expected lines)",
    re.I,
)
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
LIVING_SPEC_PATH_RE = re.compile(r"^(?:openspec/)?specs/(?!changes(?:/|$)).+/spec\.md$")
LIVING_SPEC_REL_FALLBACK_RE = re.compile(r"(?:^|/)(?:openspec/)?specs/(?!changes(?:/|$))(?:[^/\s'\"]+/)*spec\.md$")
HEREDOC_INTERPRETER_RE = re.compile(
    r"^\s*(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*)(?:(?:sudo|env|command|nohup|time|nice)\s+)*"
    r"(?:python(?:\d+(?:\.\d+)*)?|node|bash|sh|zsh|perl|ruby|php|osascript)\b"
)
NON_EXEC_SPEC_PROGS = frozenset({"echo", "printf", "cat", "grep", "rg", "ag", "true", "false"})
ALL_REDIR_STRIP_RE = re.compile(r"""(?:\d+)?(?:&>>?|>>?|<>|<&|>&|<)\s*(?:"[^"]*"|'[^']*'|[^\s|&;<>'"]+)""")
INPUT_REDIR_RE = re.compile(r"""(?<![<])<\s*(?![<&])(?:"([^"]+)"|'([^']+)'|([^\s|&;<>'"\)]+))""")
SPEC_CHECK_CMD_RE = re.compile(r"\bspec_check\.py\s+validate\b")
SPEC_DRIFT_CMD_RE = re.compile(r"\bspec_check\.py\s+drift\b")
SPEC_MERGE_WRITE_RE = re.compile(r"\bspec_check\.py\s+merge\b[^\n;&|]*--write\b")
SPEC_AUDIT_CMD_RE = re.compile(r"\bspec_check\.py\s+audit\b")
CHECK_INDEXES_CMD_RE = re.compile(r"\bcheck_indexes\.py\b")
EMERGENCY_MAX_TTL_SECONDS = 24 * 3600 + 60
UNCHECKED_DEC_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[[^xX\]]\]\s*.*\[DEC-[A-Z0-9-]+\]", re.M)
HIGH_SIGNAL_SYNC_RE = re.compile(
    r"(?:^|/)(?:config|rules|rules-source)/|golden|(?:^|/)openapi[^/]*$|\.(?:proto|graphql)$|"
    r"(?:^|/)[^/]*register[^/]*\.md$|(?:^|/)issue-tracker\.md$",
    re.I,
)
SPEC_SYNC_EXEMPT_RE = re.compile(
    r"\bno\s+spec\s+delta\b|\bspec\s+unchanged\b|未改对外行为|纯实现修复",
    re.I,
)
REQ_ID_RE = re.compile(r"\[REQ-[A-Z0-9-]+\]")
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


def _negated(text: str, start: int) -> bool:
    """True when one of the three words (or three CJK characters) in the same clause negates it."""
    before = CLAUSE_SPLIT.split(text[:start])[-1]
    return bool(
        NEGATION_EN.search(" ".join(before.split()[-3:]))
        or NEGATION_ZH.search(before[-3:])
    )


def claims_success(text: str) -> bool:
    return bool(text) and any(not _negated(text, m.start()) for m in CLAIM.finditer(text))


def _unwrap_json_scalar(v: object) -> object:
    """Unwrap AGY compact transcript.jsonl double-JSON-encoded string values."""
    if isinstance(v, str) and len(v) >= 2:
        s = v.strip()
        if (s[0] == '"' and s[-1] == '"') or (s[0] in "[{" and s[-1] in "]}") or s in ("true", "false"):
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                return v
    return v


def _parse_args(args: object) -> object:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return args
    if isinstance(args, dict):
        return {k: _unwrap_json_scalar(v) for k, v in args.items()}
    return args


def _is_truthy_flag(v: object) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() == "true"
    return False


def _is_mcp_apply_edits(name: str) -> bool:
    return bool(MCP_APPLY_EDITS_RE.search(name))


def _is_mcp_run_checks(name: str) -> bool:
    return bool(MCP_RUN_CHECKS_RE.search(name))


def _is_edit_tool(name: str, args: object = None) -> bool:
    parsed = _parse_args(args)
    if _is_mcp_apply_edits(name):
        if isinstance(parsed, dict) and _is_truthy_flag(parsed.get("dryRun")):
            return False
        return True
    if name not in EDIT_TOOLS:
        return False
    # Antigravity writes conversation artifacts (plans/walkthroughs) via write_file/edit_file
    # with ArtifactMetadata set; those are UI artifacts, not workspace code edits.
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


_HEREDOC_OPENER_RE = re.compile(r"(?<!<)<<(-?)\s*(?!<)(['\"]?)([A-Za-z0-9_-]+)\2")
SHELL_PROGS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
INTERPRETER_PROGS_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)*)?|node|perl|ruby|php|osascript)$")
CAPTURE_ONLY_PROGS = frozenset({
    "pytest", "py.test", "unittest", "jest", "vitest", "mocha", "playwright", "cypress", "maestro", "tsx",
    "cargo", "go", "npm", "pnpm", "yarn", "bun", "make", "mvn", "gradle", "rspec", "phpunit",
    "mypy", "pyright", "tsc", "eslint", "ruff", "flake8", "pylint", "coverage",
    "git", "diff", "ls", "find", "rg", "grep", "ps", "env", "time", "wc", "du", "df",
})
CONFIG_TXT_BASENAMES = frozenset({
    "cmakelists.txt", "robots.txt", "humans.txt", "security.txt", "llms.txt",
})
BACKUP_SUFFIXES = (".bak", ".orig", ".tmp")
SHELL_WRITE_RE = re.compile(
    r"\bsed\s+(-[a-zA-Z]*i\b|--in-place)|\bperl\s+-[a-zA-Z]*i|\btee\b(?!\s+/dev/null)|"
    r"\bgit\s+(apply|am|checkout\s+--|restore)\b|\bpatch\s|"
    r"(?<![0-9&>])(?:&>>?|>>?|>\|\s*)(?!&|/dev/null)[^\s|&;<>]+"
)
SCRIPT_WRITE_RE = re.compile(
    r"""\bopen\s*\([^)]*['"](?:[wax]\+?b?|r\+b?|rb\+)['"]|\.(?:write_text|write_bytes|unlink|touch)\s*\(|"""
    r"""\b(?:writeFileSync|writeFile|appendFileSync|appendFile|unlinkSync|rmSync|renameSync|copyFileSync|cpSync)\s*\(|"""
    r"""\b(?:os\.(?:remove|unlink|replace|rename)|shutil\.(?:rmtree|copyfile|copy2?|move|copytree)|fs\.(?:write|rm|unlink|rename|copyFile|cp))\s*\("""
)
SCRIPT_LITERAL_WRITE_PATTERNS = (
    re.compile(r"""\bopen\s*\(\s*['"]([^'"]+)['"]\s*,\s*['"](?:[wax]\+?b?|r\+b?|rb\+)['"]"""),
    re.compile(r"""\bPath\s*\(\s*['"]([^'"]+)['"]\s*\)\s*\.\s*(?:write_text|write_bytes|unlink|touch)\s*\("""),
    re.compile(r"""\b(?:writeFileSync|writeFile|appendFileSync|appendFile|unlinkSync|rmSync)\s*\(\s*['"]([^'"]+)['"]"""),
    re.compile(r"""\b(?:os\.(?:remove|unlink)|shutil\.rmtree|fs\.(?:writeFileSync|writeFile|rmSync|rm|unlinkSync|unlink))\s*\(\s*['"]([^'"]+)['"]"""),
)
SCRIPT_TWO_ARG_DEST_PATTERNS = (
    re.compile(r"""\b(?:os\.(?:replace|rename)|shutil\.(?:copyfile|copy2?|move|copytree)|fs\.(?:renameSync|rename|copyFileSync|copyFile|cpSync|cp))\s*\(\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]+)['"]"""),
)
DYNAMIC_SCRIPT_WRITE_RE = re.compile(
    r"""\bopen\s*\(\s*(?!['"])[^,)]+,\s*['"](?:[wax]\+?b?|r\+b?|rb\+)['"]|"""
    r"""\b(?:writeFileSync|writeFile|appendFileSync|appendFile|unlinkSync|rmSync|os\.(?:remove|unlink)|fs\.(?:rm|unlink))\s*\(\s*(?!['"])|"""
    r"""\b(?:os\.(?:replace|rename)|shutil\.(?:copyfile|copy2?|move|copytree)|fs\.(?:renameSync|rename|copyFileSync|copyFile|cpSync|cp))\s*\([^)]*,\s*(?!['"])|"""
    r"""\bPath\s*\(\s*(?!['"])[^)]+\)\s*\.\s*(?:write_text|write_bytes|unlink|touch)\s*\("""
)
INTERPRETER_SEG_RE = re.compile(
    r"^\s*(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*)(?:(?:sudo|env|command|nohup|time|nice)\s+)*"
    r"(?:python(?:\d+(?:\.\d+)*)?|node|perl|ruby|php|osascript)\b.*\s-(?:[A-Za-z]*[ceE]|r|-)\b",
    re.S,
)
READ_ONLY_RE = re.compile(
    r"^\s*(ls|ll|cat|head|tail|less|more|grep|rg|ag|find|fd|pwd|echo|printf|wc|which|type|file|stat|"
    r"tree|du|df|env|date|whoami|cd|pushd|popd|true|:|sed\s+-n|awk\s+'[^']*print|"
    r"git\s+(status|diff|log|show|branch|remote|rev-parse|ls-files|blame|add|stage|commit|switch|checkout\s+-[bB]))\b"
)
MASKED_TEST_FAILURE_RE = re.compile(
    r"(?m)(?:^FAILED(?:\s|\(|:|$)|^FAIL(?:\s|:|$)|\b[1-9]\d*\s+failed\b|\b[1-9]\d*\s+failing\b|"
    r"\b[1-9]\d*\s+errors?\b|^\s*#\s*fail\s+[1-9]\d*\b|^\s*not ok\s+\d+\b|\berror TS\d+\b|\berror\[E\d+\]|"
    r"Traceback \(most recent call last\)|AssertionError:|ERRORS\s*\(|npm ERR!|\bBUILD FAILED\b|"
    r"Command failed|exit status [1-9]|EXIT_CODE=[1-9]|^\s*(?:[Ee][Xx][Ii][Tt](?:\s+[Cc][Oo][Dd][Ee])?)\s*[=:]\s*[1-9]\d*\s*$|\bpanic:|\b(?:build|compilation) failed\b)"
)
MASKED_TEST_PASS_RE = re.compile(
    r"(?m)(?:^OK(?:\s|\(|$)|^ok\s+\S|\b\d+\s+[Pp]ass(?:ed|ing)\b|\b0\s+[Ff]ailed\b|\b0\s+[Ff]ailures?\b|"
    r"\b0\s+[Ee]rrors?\b|^\s*#\s*pass\s+[1-9]\d*\b|^\s*#\s*fail\s+0\b|^PASS(?:\s|$)|\bPASSED\b|"
    r"test result:\s*ok\b|All checks passed|Success:\s*no issues|Tests:\s+\d+\s+passed|"
    r"\bbuilt in \d|\bCompiled successfully\b|\bSuccessfully compiled\b|\bBUILD SUCCESS(?:FUL)?\b|"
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
SEGMENT_SPLIT = re.compile(r"&&|\|\||;|\n|\|")
REDIRECT_RE = re.compile(r"""(?<![>=-])(?:&>>?|(?:[012])?(?:>>?|>\|\s*))\s*(?!&)(?:"([^"]+)"|'([^']+)'|([^\s|&;<>'"\)]+))""")
SCRATCH_TARGET_RE = re.compile(r"^(/dev/|/tmp/|/private/tmp/|/var/folders/|\$TMPDIR|\$\{TMPDIR)")
CONTENT_WRITERS_RE = re.compile(r"^\s*(echo|printf|cat|tee)\b")
DOC_SUFFIXES = (".md", ".mdx", ".rst", ".adoc")  # not .txt: requirements.txt, CMakeLists.txt are code
CAPTURE_SUFFIXES = (".log", ".out", ".err")  # redirecting a program's output here is capture, not an edit


def _expand_tilde(target: str) -> str:
    if target == "~" or target.startswith("~/"):
        return os.path.expanduser(target)
    return target


def _parse_heredocs(cmd: str) -> tuple[str, list[dict[str, str]]]:
    """Single-pass O(N) heredoc parser (immune to catastrophic backtracking on thousands of unclosed heredocs)."""
    if "<<" not in cmd:
        return cmd, []
    lines = cmd.splitlines(keepends=True)
    out_lines: list[str] = []
    heredocs: list[dict[str, str]] = []
    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        unq = _strip_quoted(ln)
        cpos = -1
        for ci, ch in enumerate(unq):
            if ch == "#" and (ci == 0 or unq[ci - 1].isspace()):
                cpos = ci
                break
        scan_unq = unq[:cpos] if cpos >= 0 else unq
        pending: list[tuple[int, int, str, str, str]] = []
        for m in _HEREDOC_OPENER_RE.finditer(ln[:len(scan_unq)]):
            if m.start() < len(scan_unq) and scan_unq[m.start()] == "<":
                pending.append((m.start(), m.end(), m.group(1), m.group(2), m.group(3)))
        if not pending:
            out_lines.append(ln)
            i += 1
            continue
        rebuilt = ln
        idx_map: list[tuple[int, str, str, str]] = []
        for start_p, end_p, dash, qch, delim in reversed(pending):
            hd_idx = len(heredocs) + len(pending) - 1 - len(idx_map)
            rebuilt = rebuilt[:start_p] + f" <<HEREDOC_{hd_idx} " + rebuilt[end_p:]
            idx_map.append((hd_idx, dash, qch, delim))
        idx_map.reverse()
        out_lines.append(rebuilt)
        i += 1
        opener_clean = ln.rstrip("\r\n")
        for hd_idx, dash, qch, delim in idx_map:
            body_chunks: list[str] = []
            while i < n:
                cand = lines[i].rstrip("\r\n")
                chk = cand.lstrip("\t") if dash == "-" else cand
                if chk.strip() == delim and (chk == delim or chk.strip(" \t") == delim):
                    i += 1
                    break
                body_chunks.append(lines[i])
                i += 1
            heredocs.append({
                "idx": str(hd_idx),
                "opener": opener_clean,
                "quote": qch,
                "delim": delim,
                "body": "".join(body_chunks),
            })
    return "".join(out_lines), heredocs


def split_segments_with_scopes(cmd: str) -> list[tuple[str, int, int, str]]:
    """Split a shell line into (segment, enter_subshells, exit_subshells, sep_after)."""
    raw_items: list[tuple[str, str]] = []
    cur: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(cmd):
        ch = cmd[i]
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
            elif ch == "\\" and quote == '"' and i + 1 < len(cmd):
                cur.append(cmd[i + 1])
                i += 1
        elif ch == "#" and (not cur or cur[-1].isspace()):
            while i < len(cmd) and cmd[i] != "\n":
                i += 1
            continue
        elif ch in ("'", '"'):
            quote = ch
            cur.append(ch)
        elif ch == "\\" and i + 1 < len(cmd):
            cur += [ch, cmd[i + 1]]
            i += 1
        elif ch == "|" and i > 0 and cmd[i - 1] == ">" and not cmd.startswith("||", i):
            cur.append(ch)
        elif ch in ";|\n" or cmd.startswith("&&", i):
            if cmd.startswith(("&&", "||"), i):
                sep = cmd[i : i + 2]
                i += 1
            else:
                sep = ch
            raw_items.append(("".join(cur), sep))
            cur = []
        elif ch == "&":
            prev_ch = cmd[i - 1] if i > 0 else ""
            next_ch = cmd[i + 1] if i + 1 < len(cmd) else ""
            if prev_ch in (">", "<") or next_ch == ">":
                cur.append(ch)
            else:
                raw_items.append(("".join(cur), "&"))
                cur = []
        else:
            cur.append(ch)
        i += 1
    raw_items.append(("".join(cur), ""))

    out: list[tuple[str, int, int, str]] = []
    for raw_s, sep in raw_items:
        s = raw_s.strip()
        if not s:
            continue
        enters = 0
        exits = 0
        while s.startswith("("):
            enters += 1
            s = s[1:].strip()
        while s.startswith("{") and (len(s) == 1 or s[1].isspace()):
            s = s[1:].strip()
        uq = _strip_quoted(s)
        open_c = uq.count("(")
        close_c = uq.count(")")
        while close_c > open_c and s.endswith(")"):
            exits += 1
            s = s[:-1].strip()
            close_c -= 1
        while s.endswith("}") and (len(s) == 1 or s[-2].isspace() or s[-2] == ";"):
            s = s[:-1].strip()
        if s or enters or exits:
            out.append((s, enters, exits, sep))
    return out


def split_segments(cmd: str) -> list[str]:
    """Split a shell line on unquoted ;, |, ||, && and newlines (quotes and escapes respected)."""
    return [seg for seg, _, _, _ in split_segments_with_scopes(cmd) if seg]


def _strip_quoted(seg: str) -> str:
    """Blank quoted string contents 1:1 so operators like >= inside python -c do not look like shell writes."""
    out: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(seg):
        ch = seg[i]
        if quote:
            if ch == quote:
                quote = None
                out.append(" ")
            elif ch == "\\" and quote == '"' and i + 1 < len(seg):
                out.append("  ")
                i += 1
            else:
                out.append(" ")
        elif ch in ("'", '"'):
            quote = ch
            out.append(" ")
        elif ch == "\\" and i + 1 < len(seg):
            out.append("  ")
            i += 1
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _archive_segment_kind(seg: str) -> str:
    """Return 'mv' for archiving a change into changes/archive/..., 'mkdir' for creating archive dir, else ''."""
    try:
        tokens = shlex.split(seg)
    except ValueError:
        tokens = seg.split()
    i = 0
    while i < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[i]):
        i += 1
    if i < len(tokens) and tokens[i] == "sudo":
        i += 1
    if i >= len(tokens):
        return ""
    prog = Path(tokens[i]).name
    rest = tokens[i + 1 :]
    if prog == "git" and rest and rest[0] == "mv":
        prog = "mv"
        rest = rest[1:]
    pos = [t.replace("\\", "/") for t in rest if not t.startswith("-")]
    if prog == "mkdir" and pos:
        return "mkdir" if all("changes/archive" in p for p in pos) else ""
    if prog == "mv" and len(pos) >= 2:
        if all(CHANGE_ARCHIVE_PATH_RE.search(p) for p in pos) and "changes/archive" in pos[-1]:
            return "mv"
    return ""


def _is_archive_mv_segment(seg: str) -> bool:
    return _archive_segment_kind(seg) == "mv"


def _is_archive_mkdir_segment(seg: str) -> bool:
    return _archive_segment_kind(seg) == "mkdir"


def _eval_py_path_exprs(
    node: ast.AST, env: dict[str, str | None], loop_lists: dict[str, list[str]] | None = None
) -> list[str] | None:
    ll = loop_lists or {}
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.Name):
        if node.id in ll:
            return list(ll[node.id])
        v = env.get(node.id)
        return [v] if v is not None else None
    if isinstance(node, ast.BinOp):
        lefts = _eval_py_path_exprs(node.left, env, ll)
        rights = _eval_py_path_exprs(node.right, env, ll)
        if not lefts or not rights or len(lefts) * len(rights) > 128:
            return None
        if isinstance(node.op, ast.Add):
            return [l + r for l in lefts for r in rights]
        if isinstance(node.op, ast.Div):
            return [posixpath.join(l.replace("\\", "/"), r.replace("\\", "/")) for l in lefts for r in rights]
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "sys" and node.attr == "executable":
        return ["python3"]
    if isinstance(node, ast.Call):
        fn = node.func
        fname = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
        if fname in ("Path", "PurePath", "PurePosixPath", "PosixPath", "str") or (fname == "join" and isinstance(fn, ast.Attribute)):
            part_lists = [_eval_py_path_exprs(a, env, ll) for a in node.args]
            if not part_lists or any(pl is None for pl in part_lists):
                return None
            acc = [""]
            for pl in part_lists:
                assert pl is not None
                if len(acc) * len(pl) > 128:
                    return None
                acc = [
                    posixpath.join(a, p.replace("\\", "/")) if a else p.replace("\\", "/")
                    for a in acc for p in pl
                ]
            return acc
        if fname in ("gettempdir", "mkdtemp", "mktemp"):
            return ["/tmp"]
        if fname == "expanduser" and isinstance(fn, ast.Attribute):
            bases = _eval_py_path_exprs(fn.value, env, ll)
            return [_expand_tilde(b) for b in bases] if bases else None
    return None


def _eval_py_path_expr(node: ast.AST, env: dict[str, str | None]) -> str | None:
    vals = _eval_py_path_exprs(node, env)
    return vals[0] if vals and len(vals) == 1 else None


def _is_py_write_mode(mode_str: str | None) -> bool:
    return bool(mode_str) and any(ch in mode_str for ch in ("w", "a", "x", "+"))


def _extract_python_ast_paths(code: str) -> tuple[bool, list[str]] | None:
    """Return (writes_workspace, extracted_workspace_paths) via Python AST, or None on SyntaxError."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    env: dict[str, str | None] = {}
    loop_lists: dict[str, list[str]] = {}
    module_aliases: dict[str, str] = {}
    imported_fs_ops: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local_n = alias.asname or alias.name.split(".", 1)[0]
                module_aliases[local_n] = alias.name.split(".", 1)[0]
        elif isinstance(node, ast.ImportFrom) and node.module in ("os", "shutil", "io", "codecs", "subprocess", "fileinput"):
            for alias in node.names:
                imported_fs_ops[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    writes = False
    paths: list[str] = []

    def _rec(raw_p: str | None) -> None:
        nonlocal writes
        if raw_p is None:
            writes = True
            return
        exp = _expand_tilde(raw_p)
        if not SCRATCH_TARGET_RE.match(exp):
            writes = True
            paths.append(exp)

    def _check_call(call: ast.Call) -> None:
        nonlocal writes
        fn = call.func
        attr = fn.attr if isinstance(fn, ast.Attribute) else ""
        name = fn.id if isinstance(fn, ast.Name) else ""
        raw_mod = fn.value.id if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) else ""
        mod_name = module_aliases.get(raw_mod, raw_mod)
        if name in imported_fs_ops:
            mod_name, attr = imported_fs_ops[name].split(".", 1)
        if name == "open" or (mod_name in ("io", "codecs") and attr == "open"):
            mode_val: str | None = "r"
            file_arg: ast.AST | None = call.args[0] if call.args else None
            if len(call.args) >= 2:
                mode_val = _eval_py_path_expr(call.args[1], env)
            for kw in call.keywords:
                if kw.arg == "mode":
                    mode_val = _eval_py_path_expr(kw.value, env)
                elif kw.arg in ("file", "filename"):
                    file_arg = kw.value
            if mode_val is None or _is_py_write_mode(mode_val):
                if file_arg is not None:
                    vals = _eval_py_path_exprs(file_arg, env, loop_lists)
                    if vals:
                        for lv in vals:
                            _rec(lv)
                    else:
                        writes = True
                else:
                    writes = True
            return
        if mod_name == "os" and attr == "open":
            is_ro = len(call.args) >= 2 and isinstance(call.args[1], ast.Attribute) and call.args[1].attr == "O_RDONLY"
            if not is_ro:
                vals = _eval_py_path_exprs(call.args[0], env, loop_lists) if call.args else None
                if vals:
                    for lv in vals:
                        _rec(lv)
                else:
                    writes = True
            return
        if attr == "open" and isinstance(fn, ast.Attribute):
            mode_val = _eval_py_path_expr(call.args[0], env) if call.args else "r"
            for kw in call.keywords:
                if kw.arg == "mode":
                    mode_val = _eval_py_path_expr(kw.value, env)
            if mode_val is None or _is_py_write_mode(mode_val):
                vals = _eval_py_path_exprs(fn.value, env, loop_lists)
                if vals:
                    for lv in vals:
                        _rec(lv)
                else:
                    writes = True
            return
        if attr in ("write_text", "write_bytes", "unlink", "touch", "rmdir") and isinstance(fn, ast.Attribute):
            vals = _eval_py_path_exprs(fn.value, env, loop_lists)
            if vals:
                for lv in vals:
                    _rec(lv)
            else:
                writes = True
            return
        if attr in ("remove", "unlink", "rmtree") and mod_name in ("os", "shutil"):
            _rec(_eval_py_path_expr(call.args[0], env) if call.args else None)
            return
        if attr in ("rename", "replace", "move", "copy", "copy2", "copyfile", "copytree"):
            if mod_name in ("os", "shutil") and len(call.args) >= 2:
                _rec(_eval_py_path_expr(call.args[1], env))
            elif mod_name in ("os", "shutil"):
                writes = True
            elif attr in ("rename", "replace") and len(call.args) == 1 and isinstance(fn, ast.Attribute):
                if _eval_py_path_expr(fn.value, env) is not None:
                    _rec(_eval_py_path_expr(call.args[0], env))
            return

    def _walk_stmts(stmts: list[ast.stmt]) -> None:
        for st in stmts:
            if isinstance(st, ast.Assign):
                for sub in ast.walk(st.value):
                    if isinstance(sub, ast.Call):
                        _check_call(sub)
                val = _eval_py_path_expr(st.value, env)
                for tgt in st.targets:
                    if isinstance(tgt, ast.Name):
                        env[tgt.id] = val
                        loop_lists.pop(tgt.id, None)
            elif isinstance(st, ast.For):
                if isinstance(st.target, ast.Name) and isinstance(st.iter, (ast.List, ast.Tuple)):
                    vals = [_eval_py_path_expr(el, env) for el in st.iter.elts]
                    if vals and all(isinstance(x, str) for x in vals):
                        loop_lists[st.target.id] = [x for x in vals if x is not None]
                        env[st.target.id] = None
                    else:
                        loop_lists.pop(st.target.id, None)
                        env[st.target.id] = None
                elif isinstance(st.target, ast.Name):
                    loop_lists.pop(st.target.id, None)
                    env[st.target.id] = None
                _walk_stmts(st.body)
                _walk_stmts(st.orelse)
            elif isinstance(st, ast.With):
                for item in st.items:
                    for sub in ast.walk(item.context_expr):
                        if isinstance(sub, ast.Call):
                            _check_call(sub)
                _walk_stmts(st.body)
            elif isinstance(st, ast.If):
                for sub in ast.walk(st.test):
                    if isinstance(sub, ast.Call):
                        _check_call(sub)
                _walk_stmts(st.body)
                _walk_stmts(st.orelse)
            elif isinstance(st, ast.Try):
                _walk_stmts(st.body)
                for h in st.handlers:
                    _walk_stmts(h.body)
                _walk_stmts(st.orelse)
                _walk_stmts(st.finalbody)
            elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _walk_stmts(st.body)
            else:
                for sub in ast.walk(st):
                    if isinstance(sub, ast.Call):
                        _check_call(sub)

    _walk_stmts(tree.body)
    return writes, paths


def _extract_inline_script_info(text: str, *, is_python: bool = False) -> tuple[bool, list[str]]:
    """Return (writes_workspace, literal_paths) for an inline interpreter snippet or scratch script."""
    if is_python:
        ast_res = _extract_python_ast_paths(text)
        if ast_res is not None:
            return ast_res
    if not SCRIPT_WRITE_RE.search(text):
        return False, []
    paths: list[str] = []
    matched_spans: list[tuple[int, int]] = []
    for pat in SCRIPT_TWO_ARG_DEST_PATTERNS:
        for m in pat.finditer(text):
            matched_spans.append(m.span())
            dst = m.group(2)
            if dst and not SCRATCH_TARGET_RE.match(_expand_tilde(dst)):
                paths.append(_expand_tilde(dst))
    for pat in SCRIPT_LITERAL_WRITE_PATTERNS:
        for m in pat.finditer(text):
            matched_spans.append(m.span())
            p = m.group(1)
            if p and not SCRATCH_TARGET_RE.match(_expand_tilde(p)):
                paths.append(_expand_tilde(p))
    has_unmatched = any(
        not any(s <= mw.start() < e or mw.start() <= s < mw.end() for s, e in matched_spans)
        for mw in SCRIPT_WRITE_RE.finditer(text)
    )
    writes = bool(paths) or has_unmatched or bool(DYNAMIC_SCRIPT_WRITE_RE.search(text))
    return writes, paths


def _inline_script_writes_workspace(text: str, *, require_interpreter: bool = False) -> bool:
    """True when inline interpreter script writes outside scratch paths (/tmp, $TMPDIR, /dev)."""
    if require_interpreter and not INTERPRETER_SEG_RE.search(text):
        return False
    is_py = False
    code = text
    if require_interpreter:
        try:
            toks = _strip_shell_wrappers_and_keywords(shlex.split(text))
        except ValueError:
            toks = _strip_shell_wrappers_and_keywords(text.split())
        if toks and Path(toks[0]).name.startswith("python"):
            is_py = True
            for idx, t in enumerate(toks[1:], 1):
                if (t == "-c" or (t.startswith("-") and not t.startswith("--") and "c" in t[1:])) and idx + 1 < len(toks):
                    code = toks[idx + 1]
                    break
    else:
        is_py = not re.search(r"\b(?:writeFileSync|writeFile|appendFileSync|unlinkSync|rmSync|fs\.)\b", text)
    writes, _ = _extract_inline_script_info(code, is_python=is_py)
    return writes


def _effective_capture_prog(tokens: list[str]) -> str:
    if not tokens:
        return ""
    toks = list(tokens)
    while len(toks) >= 2:
        p0 = Path(toks[0]).name
        if p0 in ("uv", "poetry", "pipenv", "pdm", "hatch", "rye") and toks[1] == "run":
            toks = toks[2:]
            continue
        if p0 in ("bundle", "pnpm", "yarn") and toks[1] == "exec":
            toks = toks[2:]
            continue
        if p0 == "npx":
            toks = toks[1:]
            continue
        break
    if not toks:
        return ""
    prog = Path(toks[0]).name
    if re.match(r"^python(?:\d+(?:\.\d+)*)?$", prog):
        idx = 1
        while idx < len(toks):
            t = toks[idx]
            if t == "-m" and idx + 1 < len(toks):
                return toks[idx + 1].split(".", 1)[0]
            if t in ("-W", "-X"):
                idx += 2
                continue
            if t.startswith("-"):
                idx += 1
                continue
            break
    return prog


def _is_output_capture_redirect(seg: str, tokens: list[str], target: str) -> bool:
    low = target.lower()
    if low.endswith(CAPTURE_SUFFIXES) and not CONTENT_WRITERS_RE.match(seg):
        return True
    if low.endswith(".txt") and not CONTENT_WRITERS_RE.match(seg):
        base = Path(low).name
        if base in CONFIG_TXT_BASENAMES or base.startswith(("requirements", "constraints")):
            return False
        if any(s in f"/{low}" for s in ("/specs/", "/openspec/", "/changes/", "/.harness/")):
            return False
        if _effective_capture_prog(tokens) in CAPTURE_ONLY_PROGS:
            return True
    return False


def _extract_nested_shell_scripts(toks: list[str]) -> list[str]:
    if not toks:
        return []
    prog = Path(toks[0]).name
    rest = toks[1:]
    scripts: list[str] = []
    if prog in SHELL_PROGS:
        for idx, t in enumerate(rest):
            if t.startswith("-") and not t.startswith("--") and "c" in t[1:] and idx + 1 < len(rest):
                scripts.append(rest[idx + 1])
                break
    elif prog == "eval" and rest:
        scripts.append(" ".join(rest))
    return scripts


def _scratch_script_of_segment(
    toks: list[str], scratch_scripts: dict[str, str], created_scratch: set[str]
) -> tuple[str, str | None, bool] | None:
    """If segment executes a scratch script (`/tmp/x.py`, `/tmp/x.sh`), return (prog, content_or_None, was_created)."""
    if not toks:
        return None
    prog = Path(toks[0]).name
    if not (INTERPRETER_PROGS_RE.match(prog) or prog in SHELL_PROGS):
        return None
    rest = toks[1:]
    script_arg: str | None = None
    idx = 0
    while idx < len(rest):
        t = rest[idx]
        if t in ("-m", "-c", "-e", "-E", "-r", "-W", "-X", "-O", "-I"):
            if t in ("-m", "-c", "-e", "-E", "-r"):
                return None
            idx += 2
            continue
        if t.startswith("-"):
            idx += 1
            continue
        script_arg = t
        break
    if not script_arg:
        return None
    sa = _expand_tilde(script_arg)
    # Carbon P0-1: Never treat spec_check.py / check_indexes.py (even in /tmp isolated HOME) as untrusted scratch scripts!
    if Path(sa).name in ("spec_check.py", "check_indexes.py"):
        return None
    if not SCRATCH_TARGET_RE.match(sa):
        return None
    # If script wasn't created in scratch this command and sits inside an active git repo / managed workspace (e.g. /tmp worktree), skip
    if sa not in created_scratch:
        sp_cand = Path(sa)
        try:
            sp_res = sp_cand.resolve()
            if any((anc / ".git").exists() or (anc / "specs").is_dir() or (anc / "openspec").is_dir() for anc in sp_res.parents):
                return None
        except (OSError, RuntimeError):
            pass
    body = scratch_scripts.get(sa)
    if body is None:
        p = Path(sa)
        try:
            if p.is_file() and p.stat().st_size <= 2_000_000:
                body = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            body = None
    return prog, body, sa in created_scratch


_BENIGN_RM_BASENAME_RE = re.compile(
    r"^(?:\.coverage(?:\..+)?|coverage\.xml|cobertura\.xml|junit[^/]*\.xml|test-results[^/]*\.xml|report\.xml|"
    r"\.ds_store|thumbs\.db|out\.txt|results\.txt|test[-_]?results[^/]*\.txt|pytest[-_]?out[^/]*\.txt|"
    r"playwright[-_]?[^/]*\.txt|output[^/]*\.txt)$",
    re.I,
)
_BENIGN_RM_DIRS = frozenset({
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox", ".cache", "htmlcov", ".nyc_output",
    ".venv", "venv", "node_modules",
    ".next", ".nuxt", ".svelte-kit", ".parcel-cache", ".turbo", ".eggs",
})
_ROOT_BUILD_RM_DIRS = frozenset({"dist", "build", "out", "target", "coverage"})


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
        if base in _BENIGN_RM_DIRS or base.endswith(".egg-info"):
            return True
    else:
        if any(p in _BENIGN_RM_DIRS or p.endswith(".egg-info") for p in parts):
            return True
        if (parts and parts[0] in _ROOT_BUILD_RM_DIRS) or (
            len(parts) >= 3 and parts[0] in ("packages", "apps", "services") and parts[2] in _ROOT_BUILD_RM_DIRS
        ):
            return True
    return bool(_BENIGN_RM_BASENAME_RE.match(base))


def _file_op_mutates_workspace(seg: str) -> bool:
    """True for rm/cp/mv/touch/... mutating source files (excludes scratch /tmp, benign log/cache rm, mkdir/chmod/chown)."""
    if not re.match(
        r"^\s*(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*)(?:sudo\s+)?"
        r"(?:rm|cp|mv|touch|rmdir|ln|install|truncate)\b",
        seg,
    ):
        return False
    try:
        tokens = shlex.split(seg)
    except ValueError:
        tokens = seg.split()
    i = 0
    while i < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[i]):
        i += 1
    if i < len(tokens) and tokens[i] == "sudo":
        i += 1
    if i >= len(tokens):
        return False
    prog = Path(tokens[i]).name
    pos: list[str] = []
    after_dd = False
    for tok in tokens[i + 1 :]:
        if not after_dd and tok == "--":
            after_dd = True
            continue
        if not after_dd and tok.startswith("-") and tok != "-":
            continue
        pos.append(tok)
    if not pos:
        return True
    if prog == "rm":
        return any(not _is_benign_rm_target(p) for p in pos)
    if prog in ("cp", "ln", "install") and len(pos) >= 2:
        return not SCRATCH_TARGET_RE.match(pos[-1])
    return any(not SCRATCH_TARGET_RE.match(p) for p in pos)


def _git_seg_mutates_workspace(seg: str) -> bool:
    """True for workspace-mutating git subcommands (excludes `git checkout -b`, `git switch -c`, `git reset -q/--soft`)."""
    m = re.search(r"\bgit\b(?:\s+-[cC]\s+\S+)*\s+(apply|am|checkout|restore|reset|clean|mv|rm)\b(.*)", seg)
    if not m:
        return False
    sub = m.group(1)
    tail = m.group(2)
    try:
        rest = shlex.split(tail)
    except ValueError:
        rest = tail.split()
    if sub == "checkout":
        if any(t in ("-b", "-B", "--orphan") for t in rest):
            return False
        return True
    if sub == "reset":
        if "--hard" in rest or "--merge" in rest:
            return True
        return False
    return True


_HOST_FLAG_PROGS = frozenset({
    "psql", "mysql", "mariadb", "redis-cli", "ssh", "scp", "sftp", "curl",
    "pg_isready", "mongosh", "mongo", "nc", "telnet", "ping", "rsync", "sqlite3",
})
_PKG_MGR_VALUE_FLAGS = frozenset({
    "-C", "--dir", "--prefix", "--filter", "-F", "--workspace", "-w", "--cwd",
})


def _is_non_verification_segment(seg: str) -> bool:
    """True for read-only commands, no-ops, pure git staging/commits, or spec_check/check_indexes metadata runs."""
    clean = re.sub(r"<<HEREDOC_\d+", " ", seg).strip()
    if not clean or re.match(r"^\s*<<HEREDOC_\d+", seg):
        return True
    if READ_ONLY_RE.match(clean):
        return True
    if _archive_segment_kind(clean):
        return True
    if _match_spec_tool_segment(clean) is not None:
        return True
    # Pure `mkdir`/`chmod`/`chown`/`rm <benign log>` after tests are housekeeping, not verification
    try:
        toks = _strip_shell_wrappers_and_keywords(shlex.split(clean))
    except ValueError:
        toks = _strip_shell_wrappers_and_keywords(clean.split())
    if not toks:
        return True
    prog = Path(toks[0]).name
    if prog in ("mkdir", "chmod", "chown", "true", ":"):
        return True
    # Opus P2: `--version`, `--help`, `--collect-only`, `--co`, `--list-tests` do not execute tests
    # Opus P2 #3: `-h` means host for DB/network CLIs (`psql -h`, `redis-cli -h`); `-V` means verbose for `ctest -V`
    non_verif_flags = {"--version", "--help", "--collect-only", "--co", "--list-tests"}
    if prog not in _HOST_FLAG_PROGS:
        non_verif_flags.add("-h")
    if prog != "ctest":
        non_verif_flags.add("-V")
    if any(t in non_verif_flags for t in toks[1:]):
        return True
    if prog == "rm":
        pos = [t for t in toks[1:] if not t.startswith("-")]
        if pos and all(_is_benign_rm_target(p) for p in pos):
            return True
    if prog == "git" and len(toks) >= 2:
        # Exclude `git reset -q` / `git checkout -b` / `git switch -c` from counting as verification runs
        g_sub = next((t for t in toks[1:] if not t.startswith("-")), "")
        if g_sub in ("reset", "switch", "add", "stage", "commit", "branch", "tag", "stash", "config"):
            return True
        if g_sub == "checkout" and any(t in ("-b", "-B") for t in toks[1:]):
            return True
    return False


def _is_silent_verify_segment(seg: str) -> bool:
    """True for compilers/linters (`tsc`, `go vet`, `go build`, `eslint`, `ruff`, `mypy`, `cargo check`) that print empty stdout on pass."""
    clean = re.sub(r"<<HEREDOC_\d+", " ", seg).strip()
    try:
        toks = _strip_shell_wrappers_and_keywords(shlex.split(clean))
    except ValueError:
        toks = _strip_shell_wrappers_and_keywords(clean.split())
    if not toks:
        return False
    prog = _effective_capture_prog(toks)
    if prog in SILENT_VERIFY_PROGS:
        return True
    # Unwrap wrapper prefix to inspect subcommands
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
    """True when a trailing pipe/reader drops the end of a stream (`head`, `sed -n`, `awk`), which could hide errors after npm banners."""
    for t_seg, _, _, _ in trailing:
        clean = re.sub(r"<<HEREDOC_\d+", " ", t_seg).strip()
        try:
            toks = _strip_shell_wrappers_and_keywords(shlex.split(clean))
        except ValueError:
            toks = _strip_shell_wrappers_and_keywords(clean.split())
        if not toks:
            continue
        p = Path(toks[0]).name
        if p in ("head", "awk") or (p == "sed" and "-n" in toks[1:]):
            return True
    return False


def _strip_pkg_mgr_banners(out_s: str) -> str:
    """Strip npm/pnpm/bun/yarn script echo banner lines (`> pkg@1.0.0 lint`, `> eslint .`, `yarn run v...`, `$ eslint .`)."""
    kept: list[str] = []
    for ln in out_s.splitlines():
        s = ln.strip()
        if not s:
            continue
        if re.match(r"^(?:>\s+\S|yarn\s+run\s+v\d|\$\s+\S)", s):
            continue
        kept.append(ln)
    return "\n".join(kept)


def _normalize_tool_output(out_s: str) -> str:
    """Normalize Claude Code empty-output placeholder `(Bash completed with no output)` to empty string (Opus P1-2)."""
    s = out_s.strip()
    if s.lower() in _EMPTY_OUTPUT_PLACEHOLDERS:
        return ""
    return out_s


def _format_printf_args(args: list[str]) -> str | None:
    """Best-effort render of `printf <fmt> [args...]` to detect forged pass text like `printf '%d passed\\n' 1` (Carbon P1-2)."""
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
    """Remove output lines produced by trailing literal `echo`/`printf` segments (blocks `; echo OK`, `printf '%d passed' 1`)."""
    lines = out_s.splitlines()
    for t_seg, _, _, _ in trailing_segs:
        clean = re.sub(r"<<HEREDOC_\d+", " ", t_seg).strip()
        try:
            toks = _strip_shell_wrappers_and_keywords(shlex.split(clean))
        except ValueError:
            toks = _strip_shell_wrappers_and_keywords(clean.split())
        if not toks or Path(toks[0]).name not in ("echo", "printf"):
            continue
        if "$?" in clean or "${?}" in clean:
            continue
        prog_e = Path(toks[0]).name
        args = [a for a in toks[1:] if not (prog_e == "echo" and a in ("-n", "-e", "-E"))]
        if prog_e == "printf":
            rendered = _format_printf_args(args)
            if rendered is None:
                # Unparseable printf format without `$?`: cannot trust trailing output lines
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


def _cmd_exit_mask_kind(cmd: str) -> str:
    """Classify whether a verification segment's exit code can be masked: 'none', 'pipe', or 'seq'."""
    marked, _ = _parse_heredocs(cmd)
    segs = split_segments_with_scopes(marked)
    last_w = -1
    for idx, (seg, _, _, _) in enumerate(segs):
        seg_clean = re.sub(r"<<HEREDOC_\d+", " ", seg)
        if seg_clean.strip() and _segment_writes(seg_clean):
            last_w = idx
    kind = "none"
    for idx in range(last_w + 1, len(segs)):
        seg, _, _, sep = segs[idx]
        if not seg.strip() or _is_non_verification_segment(seg):
            continue
        if sep == "||":
            return "seq"
        if sep in (";", "\n") and idx + 1 < len(segs):
            return "seq"
        if sep == "|":
            kind = "pipe"
    return kind


def _cmd_masks_exit_code(cmd: str) -> bool:
    """True when shell pipelines/fallbacks/chains (`| tail`, `|| true`, `; tail`, `; git status`) can hide a failing test exit code."""
    return _cmd_exit_mask_kind(cmd) != "none"


def _verification_run_accepted(cmd: str, out_s: str, has_out: bool) -> bool:
    """Verify that a shell verification command was not masked into hiding a failure (Opus P1-2/P1-3/P1-6 & Carbon P1-1/P1-2)."""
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

    # Opus P2: Reject negated (`! pytest`) or backgrounded (`pytest &`) commands that mask real failure exit codes
    for i in verif_indices:
        s_raw = after[i][0].strip()
        unq_s = _strip_quoted(s_raw).strip()
        if after[i][3] == "&" or re.match(r"^!\s+", s_raw) or re.search(r"(?<![>&])&\s*$", unq_s):
            return False

    any_masked = any(
        after[i][3] in ("|", "||") or (after[i][3] in (";", "\n") and i + 1 < len(after))
        for i in verif_indices
    )
    if not any_masked:
        return True

    # 1. Explicit failure marker in output always rejects masked verification
    if norm_out and MASKED_TEST_FAILURE_RE.search(norm_out):
        return False
    if not has_out:
        return True

    # 1b. Carbon P1-2: Any earlier masked verification segment (`;`/`\n`/`||`) that redirected its output to a file
    #     never read by a subsequent segment (e.g. `pytest > t.log 2>&1; ruff check .`) hides its failure -> reject!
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
                reads_any = any(
                    any(Path(r).name in t_seg for r in redirs_i if r != "/dev/null")
                    for t_seg, _, _, _ in later
                )
                if not reads_any:
                    return False

    # 2. If the LAST segment in a `;`/`\n` chain IS itself an unmasked verification command
    #    (e.g. `npm run lint; npm run build`, `go vet ./... \n go build ./...`), its exit code was 0 and no failure output appeared!
    last_idx = len(after) - 1
    if (
        last_idx in verif_indices
        and after[last_idx][3] not in ("|", "||")
        and not any(after[i][3] == "||" for i in verif_indices)
    ):
        return True

    # 3. Last verification segment was masked by trailing pipe / fallback / non-verification command
    v_idx = verif_indices[-1]
    v_seg, _, _, v_sep = after[v_idx]
    trailing = after[v_idx + 1 :]

    # Carbon P1-1 & Opus P1-3: If a trailing `echo`/`printf` prints real `$?`, parse ONLY the last non-empty line (`0`, `exit=0`, `Exit code: 0`)
    for t_seg, _, _, _ in trailing:
        t_clean = re.sub(r"<<HEREDOC_\d+", " ", t_seg).strip()
        if re.match(r"^\s*(?:echo|printf)\b", t_clean) and ("$?" in t_clean or "${?}" in t_clean):
            non_empty = [ln.strip() for ln in norm_out.splitlines() if ln.strip()]
            if not non_empty:
                return False
            m_rc = re.match(r"^(?:[A-Za-z_][A-Za-z0-9 _-]*\s*[=:]\s*)?(\d+)$", non_empty[-1])
            return bool(m_rc and int(m_rc.group(1)) == 0)

    # Strip forged literal `echo`/`printf` outputs (`; echo "OK"`, `; printf '%d passed\n' 1`, `; echo 0`) before pass check
    eff_out = _strip_echoed_literals(norm_out, trailing)

    if eff_out.strip() and MASKED_TEST_PASS_RE.search(eff_out):
        return True

    # Silent-on-pass compilers/linters (`tsc --noEmit > tsc.log 2>&1; cat tsc.log`, `npm run lint 2>&1 | tail -20`)
    if _is_silent_verify_segment(v_seg) and v_sep != "||":
        unq_v = _strip_quoted(v_seg)
        v_redirs = [
            (m.group(1) or m.group(2) or m.group(3) or "").strip("'\"")
            for m in REDIRECT_RE.finditer(v_seg)
            if not (m.start() < len(unq_v) and unq_v[m.start()] == " ")
        ]
        v_redirs = [r for r in v_redirs if r]
        hides_output = bool(v_redirs)
        reads_redir = any(
            any(Path(r).name in t_seg for r in v_redirs if r != "/dev/null")
            for t_seg, _, _, _ in trailing
        )
        # Opus P1-4: Strip npm/pnpm/yarn script echo banners ONLY when trailing does not truncate the tail (`| head` stays blocked!)
        silent_out = eff_out if _trailing_truncates_tail(trailing) else _strip_pkg_mgr_banners(eff_out)
        if silent_out.strip() == "" and (not hides_output or reads_redir):
            return True

    return False


def _segment_writes(
    seg: str,
    scratch_scripts: dict[str, str] | None = None,
    created_scratch: set[str] | None = None,
    _depth: int = 0,
) -> bool:
    """A segment edits files when it rewrites them in place, mutates workspace files, or puts content into a workspace file.
    Redirecting a program's output (`pytest > log`, `pytest > results.txt`) or writing to a scratch path is not an edit."""
    if _depth > 3 or _archive_segment_kind(seg):
        return False
    if re.search(r"\bsed\s+(-[a-zA-Z]*i\b|--in-place)|\bperl\s+-[a-zA-Z]*i|\bpatch\s", seg) or _git_seg_mutates_workspace(seg):
        return True
    # File-mutating shell commands cannot launder unverified edits as a "verification run" (scratch /tmp excluded).
    if _file_op_mutates_workspace(seg):
        return True
    if _inline_script_writes_workspace(seg, require_interpreter=True):
        return True
    try:
        raw_toks = shlex.split(seg)
    except ValueError:
        raw_toks = seg.split()
    toks = _strip_shell_wrappers_and_keywords(raw_toks)
    prog = Path(toks[0]).name if toks else ""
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
    tee = re.search(r"\btee\b(?:\s+-a)?\s+([^\s|&;<>]+)", seg)
    if tee and not SCRATCH_TARGET_RE.match(tee.group(1)):
        return True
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


def _shell_effect(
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
        seg_hd_ids = re.findall(r"<<HEREDOC_(\d+)", seg)
        seg_clean = re.sub(r"<<HEREDOC_\d+", " ", seg)
        unq = _strip_quoted(seg_clean)
        redirs: list[str] = []
        for m in REDIRECT_RE.finditer(seg_clean):
            if m.start() < len(unq) and unq[m.start()] == " ":
                continue
            t = m.group(1) or m.group(2) or m.group(3) or ""
            if t:
                redirs.append(t)
        try:
            toks = _strip_shell_wrappers_and_keywords(shlex.split(seg_clean))
        except ValueError:
            toks = _strip_shell_wrappers_and_keywords(seg_clean.split())
        prog = Path(toks[0]).name if toks else ""
        # Capture scratch scripts written via heredoc or echo/printf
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
            # Check heredoc writes to non-scratch redirect OR interpreter heredoc body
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


def _command_of(args: object) -> str | None:
    """The shell command from a tool call's arguments (Claude `command`, agy `CommandLine`, Codex `cmd`)."""
    args = _parse_args(args)
    if isinstance(args, str):
        return args.strip() or None
    if not isinstance(args, dict):
        return None
    for key in ("command", "CommandLine", "cmd"):
        v = args.get(key)
        if isinstance(v, bool):
            v = "true" if v else "false"
        if isinstance(v, list):
            # Codex passes argv, usually ["bash", "-lc", "<script>"]: the script is what ran.
            if len(v) >= 3 and str(v[0]).rsplit("/", 1)[-1] in ("bash", "sh", "zsh") and str(v[1]).startswith("-") and "c" in str(v[1]):
                v = str(v[-1])
            else:
                v = " ".join(str(x) for x in v)
        if isinstance(v, str) and v.strip():
            return v
    return None


def _extract_balanced_arg(text: str, start_idx: int) -> str | None:
    n = len(text)
    while start_idx < n and text[start_idx].isspace():
        start_idx += 1
    if start_idx >= n:
        return None
    ch0 = text[start_idx]
    if ch0 == "{":
        depth, quote, esc = 0, None, False
        for i in range(start_idx, n):
            c = text[i]
            if quote:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == quote:
                    quote = None
            elif c in ("'", '"', "`"):
                quote = c
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return text[start_idx : i + 1]
        return None
    if ch0 in ('"', "'", "`"):
        esc = False
        for i in range(start_idx + 1, n):
            c = text[i]
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == ch0:
                return text[start_idx : i + 1]
    return None


def _eval_js_str_expr(expr: str, js_vars: dict[str, str]) -> str | None:
    s = expr.strip()
    if not s:
        return None
    parts: list[str] = []
    i, n = 0, len(s)
    while i < n:
        while i < n and s[i].isspace():
            i += 1
        if i >= n:
            break
        ch = s[i]
        if ch in ('"', "'", "`"):
            lit = _extract_balanced_arg(s, i)
            if not lit:
                return None
            if ch == "`" and "${" in lit:
                return None
            if ch == '"':
                try:
                    parts.append(json.loads(lit))
                except json.JSONDecodeError:
                    parts.append(lit[1:-1])
            else:
                parts.append(lit[1:-1])
            i += len(lit)
        else:
            m_id = re.match(r"[A-Za-z_$][A-Za-z0-9_$]*", s[i:])
            if not m_id or m_id.group(0) not in js_vars:
                return None
            parts.append(js_vars[m_id.group(0)])
            i += len(m_id.group(0))
        while i < n and s[i].isspace():
            i += 1
        if i < n:
            if s[i] == "+":
                i += 1
            else:
                return None
    return "".join(parts) if parts else None


def _collect_js_vars(raw_code: str) -> dict[str, str]:
    js_vars: dict[str, str] = {}
    for m in re.finditer(r"\b(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=", raw_code):
        vname = m.group(1)
        pos = m.end()
        n = len(raw_code)
        quote: str | None = None
        esc = False
        end = pos
        while end < n:
            c = raw_code[end]
            if quote:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == quote:
                    quote = None
            elif c in ('"', "'", "`"):
                quote = c
            elif c in (";", "\n"):
                break
            end += 1
        val = _eval_js_str_expr(raw_code[pos:end].strip(), js_vars)
        if val is not None:
            js_vars[vname] = val
    return js_vars


def _extract_balanced_call_arg(text: str, start_idx: int) -> str | None:
    n = len(text)
    depth = 1
    quote: str | None = None
    esc = False
    for i in range(start_idx, n):
        c = text[i]
        if quote:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == quote:
                quote = None
        elif c in ('"', "'", "`"):
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[start_idx:i].strip()
    return None


def _extract_js_string_field(obj_raw: str, keys: tuple[str, ...], js_vars: dict[str, str] | None = None) -> str | None:
    key_pat = "|".join(re.escape(k) for k in keys)
    m = re.search(rf"""(?:["']?(?:{key_pat})["']?)\s*:\s*""", obj_raw)
    if not m:
        return None
    n = len(obj_raw)
    pos = m.end()
    quote: str | None = None
    esc = False
    depth = 0
    end = pos
    while end < n:
        c = obj_raw[end]
        if quote:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == quote:
                quote = None
        elif c in ('"', "'", "`"):
            quote = c
        elif c in "{[(":
            depth += 1
        elif c in "}])":
            if depth == 0:
                break
            depth -= 1
        elif c == "," and depth == 0:
            break
        end += 1
    rhs = obj_raw[pos:end].strip()
    if rhs:
        val = _eval_js_str_expr(rhs, js_vars or {})
        if val is not None:
            return val
    lit = _extract_balanced_arg(obj_raw, m.end())
    if not lit or len(lit) < 2:
        return None
    if lit[0] == '"':
        try:
            return json.loads(lit)
        except json.JSONDecodeError:
            return lit[1:-1]
    return lit[1:-1]


def _extract_codex_exec_calls(raw_code: object) -> list[tuple[str, object]]:
    """Unpack Codex Code Mode `exec` JS calls (dot/bracket, const/let vars, `+` concat, backticks, workdir, write_stdin, eval(load))."""
    if not isinstance(raw_code, str):
        return []
    js_vars = _collect_js_vars(raw_code)
    calls: list[tuple[str, object]] = []
    if "tools" in raw_code:
        call_pat = re.compile(
            r"""\btools(?:\.(exec_command|apply_patch|write_stdin)|\[\s*(['"`])(exec_command|apply_patch|write_stdin)\2\s*\])\s*\("""
        )
        for m in call_pat.finditer(raw_code):
            sub_name = m.group(1) or m.group(3)
            arg_expr = _extract_balanced_call_arg(raw_code, m.end())
            if not arg_expr:
                continue
            if arg_expr.startswith("{"):
                try:
                    parsed_obj = json.loads(arg_expr)
                    if sub_name == "write_stdin":
                        ch = str(parsed_obj.get("chars") or "").strip()
                        if ch:
                            calls.append(("exec_command", {"cmd": ch, "session_id": parsed_obj.get("session_id")}))
                    else:
                        calls.append((sub_name, parsed_obj))
                    continue
                except json.JSONDecodeError:
                    pass
                wd = _extract_js_string_field(arg_expr, ("workdir", "cwd", "Cwd"), js_vars)
                if sub_name == "exec_command":
                    val = _extract_js_string_field(arg_expr, ("cmd", "command"), js_vars)
                    if val:
                        obj: dict[str, str] = {"cmd": val}
                        if wd:
                            obj["workdir"] = wd
                        calls.append(("exec_command", obj))
                elif sub_name == "write_stdin":
                    val = _extract_js_string_field(arg_expr, ("chars",), js_vars)
                    if val and val.strip():
                        calls.append(("exec_command", {"cmd": val.strip()}))
                elif sub_name == "apply_patch":
                    val = _extract_js_string_field(arg_expr, ("patch", "input"), js_vars)
                    if val:
                        calls.append(("apply_patch", {"patch": val}))
            else:
                eval_arg = _eval_js_str_expr(arg_expr, js_vars)
                if eval_arg is not None:
                    if sub_name == "apply_patch":
                        calls.append(("apply_patch", eval_arg))
                    elif sub_name == "exec_command":
                        calls.append(("exec_command", {"cmd": eval_arg}))
                    elif sub_name == "write_stdin" and eval_arg.strip():
                        calls.append(("exec_command", {"cmd": eval_arg.strip()}))
    if not calls and re.search(r"\beval\s*\(\s*load\s*\(", raw_code):
        if "*** Begin Patch" in raw_code:
            calls.append(("apply_patch", raw_code))
        for m_ev in re.finditer(r"\beval\s*\(\s*load\s*\([^)]*\)\s*\)\s*\(", raw_code):
            arg_raw = _extract_balanced_arg(raw_code, m_ev.end())
            if not arg_raw:
                continue
            inner = ""
            if arg_raw.startswith('"'):
                try:
                    inner = json.loads(arg_raw)
                except json.JSONDecodeError:
                    inner = arg_raw[1:-1]
            elif arg_raw.startswith(("'", "`")):
                inner = arg_raw[1:-1]
            elif arg_raw.startswith("{"):
                inner = _extract_js_string_field(arg_raw, ("cmd", "command", "patch", "input"), js_vars) or ""
            if inner:
                if "*** Begin Patch" in inner:
                    calls.append(("apply_patch", inner))
                else:
                    calls.append(("exec_command", {"cmd": inner}))
    return calls


def _resolve_codex_transcript(session_id: str) -> str:
    if not session_id:
        return ""
    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    sess_dir = codex_home / "sessions"
    if not sess_dir.is_dir():
        return ""
    try:
        matches = sorted(sess_dir.rglob(f"*{session_id}*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        return str(matches[0]) if matches else ""
    except OSError:
        return ""


def _entries(path: Path, max_bytes: int = TRANSCRIPT_TAIL_BYTES) -> list[dict]:
    rows = []
    size = path.stat().st_size
    with path.open("rb") as fb:
        if size > max_bytes:
            fb.seek(size - max_bytes)
            fb.readline()
        raw_text = fb.read().decode("utf-8", errors="replace")
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            if isinstance(row, dict):
                rows.append(row)
        except json.JSONDecodeError:
            continue
    return rows


def _extract_codex_user_text(payload: dict) -> str:
    parts = payload.get("content", [])
    if not isinstance(parts, list):
        return ""
    meta = payload.get("content_item_metadata")
    kept: list[str] = []
    for idx, c in enumerate(parts):
        if not isinstance(c, dict) or c.get("type") not in ("input_text", "text"):
            continue
        if isinstance(meta, list) and idx < len(meta) and isinstance(meta[idx], dict):
            prov = meta[idx].get("provenance")
            if isinstance(prov, dict) and prov.get("type") not in (None, "user"):
                continue
        txt = c.get("text", "")
        if not isinstance(txt, str):
            continue
        cleaned = INJECTED_BLOCK_RE.sub("", txt).strip()
        if not cleaned or cleaned.startswith(INJECTED_PREFIXES):
            continue
        kept.append(cleaned)
    return "\n".join(kept).strip()


def _is_user_prompt(entry: dict) -> bool:
    """A prompt typed by the user across Claude Code, Antigravity, or Codex transcripts."""
    etype = entry.get("type")

    # Antigravity transcript.jsonl
    if etype == "USER_INPUT":
        if entry.get("source") != "USER_EXPLICIT":
            return False
        content = entry.get("content", "")
        return isinstance(content, str) and not content.lstrip().startswith(INJECTED_PREFIXES)

    # Codex rollout JSONL
    if etype == "event_msg":
        payload = entry.get("payload", {})
        if isinstance(payload, dict) and payload.get("type") == "user_message":
            msg = payload.get("message", "")
            return isinstance(msg, str) and not msg.lstrip().startswith(INJECTED_PREFIXES)
        return False
    if etype == "response_item":
        payload = entry.get("payload", {})
        if not isinstance(payload, dict) or payload.get("type") != "message" or payload.get("role") != "user":
            return False
        return bool(_extract_codex_user_text(payload))

    # Claude Code transcript JSONL
    if etype != "user" or entry.get("isMeta") or entry.get("isCompactSummary"):
        return False
    msg = entry.get("message")
    if not isinstance(msg, dict):
        return False
    content = msg.get("content")
    if isinstance(content, list):
        if any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
            return False
        texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
        content = "".join(texts)
    return isinstance(content, str) and bool(content.strip()) and not content.lstrip().startswith(INJECTED_PREFIXES)


def review_needs_refutation(entries: list[dict], final_text: str | None = None) -> bool:
    """A Claude Code, Antigravity, or Codex turn whose final review report has P0/P1 findings without a subagent."""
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
                    texts = [
                        c.get("text", "") for c in parts
                        if isinstance(c, dict) and c.get("type") in ("output_text", "text")
                    ]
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
        return [p.strip() for p in PATCH_FILE_RE.findall(patch_text)] if isinstance(patch_text, str) else []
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
    """True when an edit tool call names only documentation or change-metadata files (.md, .mdx, .rst, .adoc, .openspec.yaml)."""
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


def _is_valid_drift_report_output(obj: dict) -> bool:
    return _is_valid_drift_report_text(_result_text(obj))


def _collect_call_outputs(turn: list[dict]) -> dict[str, str]:
    """Map call_id -> combined output text for every tool result observed in `turn`."""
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
            pending_agy_ids = []
            for tc_idx, tc in enumerate(e.get("tool_calls") or []):
                if isinstance(tc, dict):
                    cid = tc.get("id") or tc.get("call_id") or f"agy:{row_idx}:{tc_idx}"
                    pending_agy_ids.append(str(cid))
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


def _result_failed(obj: dict) -> bool:
    if obj.get("is_error") is True or obj.get("isError") is True:
        return True
    explicit_ok = False
    for k in ("exit_code", "exitCode", "return_code", "returncode"):
        v = obj.get(k)
        if isinstance(v, int) and not isinstance(v, bool):
            if v != 0:
                return True
            explicit_ok = True
    if obj.get("is_error") is False or obj.get("isError") is False:
        explicit_ok = True
    if str(obj.get("status", "")).lower() in ("error", "failed", "canceled", "invalid"):
        return True
    joined = _result_text(obj)
    if not joined:
        return False
    if explicit_ok:
        return bool(HOOK_DENY_OUTPUT_RE.search(joined))
    return bool(FAILED_OUTPUT_RE.search(joined))


def _collect_drift_report_ids(turn: list[dict]) -> set[str]:
    """Call IDs whose output contains a clean `## Drift Report` (even if exit 1 from unfinished slices)."""
    ok_ids: set[str] = set()
    pending_agy_ids: list[str] = []
    for row_idx, e in enumerate(turn):
        etype = e.get("type")
        if etype == "user":
            msg = e.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and c.get("type") == "tool_result" and _is_valid_drift_report_output(c):
                        cid = c.get("tool_use_id") or c.get("id")
                        if isinstance(cid, str):
                            ok_ids.add(cid)
        elif etype == "PLANNER_RESPONSE":
            pending_agy_ids = []
            for tc_idx, tc in enumerate(e.get("tool_calls") or []):
                if isinstance(tc, dict):
                    cid = tc.get("id") or tc.get("call_id") or f"agy:{row_idx}:{tc_idx}"
                    pending_agy_ids.append(str(cid))
        elif etype in ("TOOL_RESULT", "tool_result", "GENERIC"):
            cid = e.get("tool_call_id") or e.get("call_id") or e.get("id")
            if not isinstance(cid, str) and pending_agy_ids:
                cid = pending_agy_ids.pop(0)
            if isinstance(cid, str) and _is_valid_drift_report_output(e):
                ok_ids.add(cid)
        elif etype == "response_item":
            p = e.get("payload", {})
            if isinstance(p, dict) and p.get("type") in ("function_call_output", "custom_tool_call_output"):
                if _is_valid_drift_report_output(p):
                    cid = p.get("call_id") or p.get("id")
                    if isinstance(cid, str):
                        ok_ids.add(cid)
    return ok_ids


def _collect_failed_call_ids(turn: list[dict]) -> set[str]:
    failed: set[str] = set()
    pending_agy_ids: list[str] = []
    for row_idx, e in enumerate(turn):
        etype = e.get("type")
        if etype == "user":
            msg = e.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and c.get("type") == "tool_result" and _result_failed(c):
                        cid = c.get("tool_use_id") or c.get("id")
                        if isinstance(cid, str):
                            failed.add(cid)
        elif etype == "PLANNER_RESPONSE":
            pending_agy_ids = []
            for tc_idx, tc in enumerate(e.get("tool_calls") or []):
                if isinstance(tc, dict):
                    cid = tc.get("id") or tc.get("call_id") or f"agy:{row_idx}:{tc_idx}"
                    pending_agy_ids.append(str(cid))
        elif etype in ("TOOL_RESULT", "tool_result", "GENERIC"):
            cid = e.get("tool_call_id") or e.get("call_id") or e.get("id")
            if not isinstance(cid, str) and pending_agy_ids:
                cid = pending_agy_ids.pop(0)
            if isinstance(cid, str) and _result_failed(e):
                failed.add(cid)
        elif etype == "response_item":
            p = e.get("payload", {})
            if isinstance(p, dict) and p.get("type") in ("function_call_output", "custom_tool_call_output"):
                if _result_failed(p):
                    cid = p.get("call_id") or p.get("id")
                    if isinstance(cid, str):
                        failed.add(cid)
    return failed


def _severe_findings(text: str) -> bool:
    """A line that reports a P0/P1 at a file:line, and is not a 'no P0/P1' statement."""
    for line in text.splitlines():
        if (SEVERE_FINDING.search(line) and re.search(r"[\w./-]+:\d+|\bline\s+\d+", line)
                and not re.search(r"\bno\s+(open\s+)?P[01]\b|\bzero\s+P[01]\b|P[01]\s*:\s*(none|0)\b", line, re.I)):
            return True
    return False


def should_block(entries: list[dict], final_text: str | None = None) -> bool:
    """final_text: the last assistant message as given to the hook; falls back to the transcript."""
    start = max((i for i, e in enumerate(entries) if _is_user_prompt(e)), default=-1)
    turn = entries[start + 1 :]
    failed_ids = _collect_failed_call_ids(turn)
    drift_ok_ids = _collect_drift_report_ids(turn)
    call_outputs = _collect_call_outputs(turn)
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
        if _is_edit_tool(name, parsed) and _edits_only_docs(name, parsed):
            return  # prose edits (README, notes) need no command run before "done"
        if _is_edit_tool(name, parsed):
            if not failed:
                last_edit = step
        elif _is_run_tool(name):
            cmd = _command_of(parsed) if name in RUN_TOOLS else None
            if cmd is None:  # unknown arguments or a browser tool: count it as a run
                if not failed:
                    last_run = step
                return
            writes, runs = _shell_effect(cmd)
            if writes and (not failed or (bool(call_id and call_id in drift_ok_ids) and not hook_denied)):
                last_edit = step
            if runs and not failed:
                # Opus P0-2, P1-1, P1-3, P1-6 & Carbon P1-1: Verify masked/piped/chained verification runs accurately
                has_out = bool(call_id and call_id in call_outputs)
                out_s = call_outputs.get(call_id, "") if has_out else ""
                if not _verification_run_accepted(cmd, out_s, has_out):
                    return
                last_run = step + 0.5 if writes else step

    for row_idx, e in enumerate(turn):
        etype = e.get("type")

        # Claude Code assistant entry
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

        # Antigravity PLANNER_RESPONSE entry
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

        # Codex rollout response_item entry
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
                    texts = [
                        c.get("text", "") for c in parts
                        if isinstance(c, dict) and c.get("type") in ("output_text", "text")
                    ]
                    if texts:
                        transcript_text = "".join(texts)

    text = final_text if final_text is not None else transcript_text
    return last_edit >= 0 and last_run < last_edit and claims_success(text)


def _has_root_proposal(cand: Path) -> bool:
    ch = cand / "changes"
    if not ch.is_dir():
        return False
    try:
        return any(
            d.is_dir() and d.name != "archive" and not d.name.startswith(".") and (d / "proposal.md").is_file()
            for d in ch.iterdir()
        )
    except OSError:
        return False


def _is_managed_repo(cand: Path) -> bool:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_managed_repo"):
        return bool(mod.is_managed_repo(cand))
    if (
        cand.parent.name == "changes"
        or (cand.parent.name == "archive" and cand.parent.parent.name == "changes")
    ) and not (
        (cand / ".git").exists()
        or (cand / "openspec").is_dir()
        or (cand / ".harness").is_dir()
        or (cand / "specs" / "index.md").is_file()
        or (cand / "specs" / "changes").is_dir()
    ) and (
        cand.parent.name == "archive"
        or cand.name == "archive"
        or cand.parent.parent.name in ("specs", "openspec")
        or (cand / "proposal.md").is_file()
        or (cand / ".openspec.yaml").is_file()
    ):
        return False
    if (
        (cand / "openspec").is_dir()
        or (cand / "specs" / "index.md").is_file()
        or (cand / "specs" / "changes").is_dir()
        or (cand / ".harness").is_dir()
        or ((cand / "specs").is_dir() and _has_root_proposal(cand))
    ):
        return True
    if (cand / "specs").is_dir():
        try:
            return any((cand / "specs").rglob("spec.md"))
        except OSError:
            return False
    return False


def _find_managed_root(cwd: str | Path | None) -> Path | None:
    if not cwd:
        return None
    start = Path(cwd)
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "find_managed_root"):
        try:
            return mod.find_managed_root(start)
        except Exception:
            pass
    cur = start
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    if not cur.exists():
        return None
    try:
        cur = cur.resolve()
    except (OSError, RuntimeError):
        return None
    if cur.is_file():
        cur = cur.parent
    for cand in (cur, *cur.parents):
        if _is_managed_repo(cand):
            return cand
        if (cand / ".git").exists():
            return None
    return None


def _git_toplevel_prefix(repo_root: Path) -> str:
    try:
        r = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=repo_root, capture_output=True, text=True, check=False, timeout=2)
        if r.returncode != 0 or not r.stdout.strip():
            return ""
        top = Path(r.stdout.strip()).resolve()
        rel = repo_root.resolve().relative_to(top).as_posix()
        return "" if rel == "." else rel
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        return ""


def _strip_dot_slash(s: str) -> str:
    return re.sub(r"^(?:\./)+", "", s).lstrip("/")


def _git_dirty_files(repo_root: Path) -> set[str] | None:
    try:
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false", "status", "--porcelain", "-z", "-uall"],
            cwd=repo_root, capture_output=True, check=False, timeout=2,
        )
        if r.returncode != 0:
            return None
        prefix = _git_toplevel_prefix(repo_root)
        prefix_slash = f"{prefix}/" if prefix else ""
        dirty: set[str] = set()
        parts = r.stdout.decode("utf-8", errors="replace").split("\x00")
        i = 0
        while i < len(parts):
            rec = parts[i]
            i += 1
            if len(rec) < 4:
                continue
            status = rec[:2]
            path_part = rec[3:]
            if "R" in status or "C" in status:
                i += 1
            if path_part:
                norm_p = _strip_dot_slash(posixpath.normpath(unicodedata.normalize("NFC", path_part.replace("\\", "/"))))
                if prefix_slash:
                    if norm_p.startswith(prefix_slash):
                        dirty.add(norm_p[len(prefix_slash):])
                else:
                    dirty.add(norm_p)
        return dirty
    except (OSError, subprocess.SubprocessError):
        return None


def _git_show_head(repo_root: Path, rel_path: str) -> str | None:
    try:
        prefix = _git_toplevel_prefix(repo_root)
        git_rel = f"{prefix}/{rel_path}" if prefix else rel_path
        r = subprocess.run(["git", "show", f"HEAD:{git_rel}"], cwd=repo_root, capture_output=True, text=True, check=False, timeout=2)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _guard_session_receipt_path(repo_root: Path, session_id: str) -> Path | None:
    if not session_id:
        return None
    override = os.environ.get("TOOLKIT_GUARD_DIR")
    gdir = Path(override) if override else Path(f"/tmp/toolkit-guard-{os.getuid()}")
    try:
        if not gdir.is_dir() or gdir.is_symlink() or gdir.stat().st_uid != os.getuid():
            return None
        key = f"sess:{repo_root}:{session_id}"
        return gdir / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()[:24]}.json"
    except OSError:
        return None


def _read_guard_session_receipt(repo_root: Path, session_id: str) -> dict | None:
    p = _guard_session_receipt_path(repo_root, session_id)
    if p is None or not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _write_guard_session_receipt(repo_root: Path, session_id: str, data: dict) -> None:
    p = _guard_session_receipt_path(repo_root, session_id)
    if p is None:
        return
    try:
        p.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(p, 0o600)
    except OSError:
        pass


def _file_sha256(p: Path) -> str:
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else ""
    except OSError:
        return ""


def _read_guard_baseline_dirty(repo_root: Path, session_id: str) -> set[str] | None:
    """Read `baseline_dirty` saved by guard_check for this session (enables 0-FP Stop-time git reconciliation)."""
    data = _read_guard_session_receipt(repo_root, session_id)
    if isinstance(data, dict) and isinstance(data.get("baseline_dirty"), list):
        return {str(x) for x in data["baseline_dirty"] if isinstance(x, str)}
    return None


def _parse_iso_timestamp(raw: str) -> datetime | None:
    s = raw.strip().strip("'\"")
    if not s:
        return None
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _git_file_exists_in_head(repo_root: Path, rel_path: str) -> bool:
    try:
        prefix = _git_toplevel_prefix(repo_root)
        git_rel = f"{prefix}/{rel_path}" if prefix else rel_path
        r = subprocess.run(
            ["git", "cat-file", "-e", f"HEAD:{git_rel}"],
            cwd=repo_root, capture_output=True, text=True, timeout=2, check=False,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _emergency_active(repo_root: Path, agent_created_emergencies: set[str] | None = None) -> bool:
    emerg_dir = repo_root / ".harness" / "emergency"
    if not emerg_dir.is_dir():
        return False
    blocked = agent_created_emergencies or set()
    has_git = (repo_root / ".git").exists()
    now = datetime.now(timezone.utc)
    for p in emerg_dir.glob("*.md"):
        try:
            rel = p.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            rel = f".harness/emergency/{p.name}"
        if any(rel == b or p.name == b or rel.startswith(b.rstrip("/") + "/") for b in blocked):
            continue
        if has_git and not _git_file_exists_in_head(repo_root, rel):
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not re.search(r"^\s*status\s*:\s*['\"]?active['\"]?\s*$", txt, re.I | re.M):
            continue
        m_exp = re.search(r"^\s*expires_at\s*:\s*(.+?)\s*$", txt, re.I | re.M)
        if not m_exp:
            continue
        exp_dt = _parse_iso_timestamp(m_exp.group(1))
        if exp_dt is not None and 0 < (exp_dt - now).total_seconds() <= EMERGENCY_MAX_TTL_SECONDS:
            return True
    return False


def _change_is_parked(change: Path) -> bool:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "parse_change_meta"):
        try:
            return str(mod.parse_change_meta(change).get("phase") or "").lower() in ("parked", "draft")
        except Exception:
            pass
    meta = change / ".openspec.yaml"
    if not meta.is_file():
        return False
    try:
        txt = meta.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return bool(re.search(r"^\s*phase\s*:\s*['\"]?(?:parked|draft)['\"]?\s*(?:#.*)?$", txt, re.I | re.M))


_FP_PATH_CHARS = r"\w./@()+\[\]$-"
_EXTENSIONLESS_FILES = frozenset({
    "dockerfile", "makefile", "gemfile", "rakefile", "procfile",
    "justfile", "brewfile", "vagrantfile", "caddyfile", "containerfile",
    "license", "readme", "changelog",
})
_FILE_OP_PREFIX_RE = re.compile(
    rf"(?:\*\*|`)?\[(Create|Modify|Delete)\](?:\*\*|`)?\s*(?::|—|–|-|\|)?\s*`?([{_FP_PATH_CHARS}]+)`?",
    re.I,
)
_FILE_OP_SUFFIX_RE = re.compile(
    rf"`?([{_FP_PATH_CHARS}]+)`?\s*(?::|—|–|-|\|)?\s*(?:\*\*|`)?\[(Create|Modify|Delete)\](?:\*\*|`)?",
    re.I,
)


_SPEC_CHECK_SENTINEL = object()
_SPEC_CHECK_CACHE: object = _SPEC_CHECK_SENTINEL


def _load_spec_check():
    global _SPEC_CHECK_CACHE
    if _SPEC_CHECK_CACHE is not _SPEC_CHECK_SENTINEL:
        return _SPEC_CHECK_CACHE
    candidates = [
        Path(__file__).resolve().parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py",
        Path.home() / ".agents" / "skills" / "spec" / "scripts" / "spec_check.py",
    ]
    for cand in candidates:
        if cand.is_file():
            spec = importlib.util.spec_from_file_location("_toolkit_spec_check_claim", cand)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = mod
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    sys.modules.pop(spec.name, None)
                    continue
                _SPEC_CHECK_CACHE = mod
                return mod
    _SPEC_CHECK_CACHE = None
    return None


def _norm_rel_path(raw: str, repo_root: Path | None, cwd_path: Path | None = None) -> str:
    """Resolve `raw` to a repo-relative POSIX path using `cwd_path`; return '' for out-of-repo / scratch paths."""
    s = unicodedata.normalize("NFC", _expand_tilde(raw.strip().strip("'\"")).replace("\\", "/"))
    if not s:
        return ""
    if repo_root is not None:
        if s.startswith("$") and SCRATCH_TARGET_RE.match(s):
            return ""
        p = Path(s)
        if not p.is_absolute():
            p = (cwd_path if cwd_path is not None else repo_root) / p
        try:
            rel = p.resolve().relative_to(repo_root.resolve()).as_posix()
        except (ValueError, OSError, RuntimeError):
            return ""
        norm = posixpath.normpath(unicodedata.normalize("NFC", rel))
    else:
        if SCRATCH_TARGET_RE.match(s):
            return ""
        norm = posixpath.normpath(s)
    while norm.startswith("./"):
        norm = norm[2:]
    return "" if norm in ("", ".") or norm.startswith("..") else norm


def _is_living_spec_path(raw: str, repo_root: Path | None, cwd_path: Path | None = None) -> bool:
    rel = _norm_rel_path(raw, repo_root, cwd_path)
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
    if not rel:
        return False
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_production_source"):
        try:
            return bool(mod.is_production_source(rel, allow_companion_configs=True, repo_root=repo_root))
        except TypeError:
            return bool(mod.is_production_source(rel, allow_companion_configs=True))
    low = rel.lower()
    if low.startswith(("specs/", "openspec/", "changes/", "docs/", ".harness/", "tests/", "test/", "__tests__/")):
        return False
    if low.endswith(DOC_SUFFIXES) or low.endswith(BACKUP_SUFFIXES):
        return False
    return True


def _file_plan_matches(rel: str, declared: set[str]) -> bool:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "file_plan_matches"):
        return bool(mod.file_plan_matches(rel, declared))
    return rel in declared


def _strip_markdown_fences(text: str) -> str:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "strip_fences"):
        return "\n".join(mod.strip_fences(text.splitlines()))
    out: list[str] = []
    fence: str | None = None
    for ln in text.splitlines():
        m = re.match(r"^\s*(`{3,}|~{3,})", ln)
        if m:
            if fence is None:
                fence = m.group(1)[0]
            elif m.group(1)[0] == fence:
                fence = None
            continue
        if fence is None:
            out.append(ln)
    return "\n".join(out)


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


def _change_declared_files(change: Path) -> set[str]:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "_extract_file_ops"):
        try:
            return {_norm_rel_path(rel_p, None) for _, _, rel_p in mod._extract_file_ops(change) if rel_p}
        except Exception:
            pass
    out: set[str] = set()
    files = [change / f for f in ("design.md", "tasks.md", "proposal.md") if (change / f).is_file()]
    tickets_dir = change / "ai-hero" / "tickets"
    if tickets_dir.is_dir():
        files.extend(sorted(tickets_dir.glob("*.md")))
    for f in files:
        try:
            txt = _strip_markdown_fences(f.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        for ln in txt.splitlines():
            scan = re.sub(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[.\]\s*(?:\d+(?:\.\d+)+[A-Za-z]*\s+)?", "", ln)
            for _, raw_p in _FILE_OP_PREFIX_RE.findall(scan):
                p = _strip_dot_slash(raw_p.strip("`'\",;:.").rstrip("/"))
                if p and ("/" in p or "." in p or p.lower() in _EXTENSIONLESS_FILES):
                    out.add(p)
            for raw_p, _ in _FILE_OP_SUFFIX_RE.findall(scan):
                p = _strip_dot_slash(raw_p.strip("`'\",;:.").rstrip("/"))
                if p and ("/" in p or "." in p or p.lower() in _EXTENSIONLESS_FILES) and not re.fullmatch(r"\d+(?:\.\d+)+[A-Za-z]*", p):
                    out.add(p)
    return out


def _has_active_spec_bearing_change(
    repo_root: Path,
    agent_created_emergencies: set[str] | None = None,
) -> bool:
    """True when the repo has an active non-parked change that is neither `skip_specs: true` nor `No spec delta`."""
    if _emergency_active(repo_root, agent_created_emergencies):
        return False
    if not _is_managed_repo(repo_root):
        return False
    mod = _load_spec_check()
    seen: set[Path] = set()
    for changes_root in (
        repo_root / "openspec" / "changes",
        repo_root / "specs" / "changes",
        repo_root / "changes",
    ):
        if not changes_root.is_dir():
            continue
        for d in sorted(changes_root.iterdir()):
            if not d.is_dir() or d.name == "archive" or d.name.startswith("."):
                continue
            resolved = d.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            if not any((d / f).exists() for f in ("proposal.md", ".openspec.yaml", "tasks.md", "specs")):
                continue
            if _change_is_parked(d):
                continue
            skip_specs = False
            if mod is not None and hasattr(mod, "parse_change_meta"):
                try:
                    skip_specs = mod.parse_change_meta(d).get("skip_specs") is True
                except Exception:
                    skip_specs = False
            elif (d / ".openspec.yaml").is_file():
                try:
                    skip_specs = bool(re.search(
                        r"^\s*skip_specs\s*:\s*['\"]?true['\"]?\s*$",
                        (d / ".openspec.yaml").read_text(encoding="utf-8", errors="replace"),
                        re.I | re.M,
                    ))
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
    if _emergency_active(repo_root, agent_created_emergencies):
        return False
    if not _is_managed_repo(repo_root):
        return False
    candidates = [
        repo_root / "openspec" / "changes",
        repo_root / "specs" / "changes",
        repo_root / "changes",
    ]
    seen: set[Path] = set()
    open_changes: list[Path] = []
    approved_changes: list[Path] = []
    for changes_root in candidates:
        if not changes_root.is_dir():
            continue
        for d in sorted(changes_root.iterdir()):
            if not d.is_dir() or d.name == "archive" or d.name.startswith("."):
                continue
            resolved = d.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            if _change_is_parked(d):
                continue
            prop = d / "proposal.md"
            if prop.is_file():
                if _proposal_has_open_decisions(prop):
                    open_changes.append(d)
                else:
                    approved_changes.append(d)
    if not open_changes:
        return False
    if edited_code_paths:
        norm_edited: set[str] = set()
        for raw_p in edited_code_paths:
            p = Path(raw_p)
            try:
                rel = p.resolve().relative_to(repo_root.resolve()).as_posix() if p.is_absolute() else _strip_dot_slash(raw_p.replace("\\", "/"))
            except ValueError:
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


def _targets_from_patch_file(patch_path_str: str, cwd_path: Path | None) -> list[str]:
    if not patch_path_str or patch_path_str == "-":
        return []
    p = Path(patch_path_str)
    if not p.is_absolute() and cwd_path is not None:
        p = cwd_path / p
    if not p.is_file():
        return []
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    targets: list[str] = []
    last_minus = ""
    for ln in text.splitlines():
        if ln.startswith("--- "):
            raw = ln[4:].split("\t", 1)[0].strip()
            if raw.startswith(("a/", "b/")):
                raw = raw[2:]
            last_minus = "" if raw == "/dev/null" else raw
        elif ln.startswith("+++ "):
            raw = ln[4:].split("\t", 1)[0].strip()
            if raw == "/dev/null":
                if last_minus:
                    targets.append(last_minus)
            else:
                if raw.startswith(("a/", "b/")):
                    raw = raw[2:]
                if raw:
                    targets.append(raw)
            last_minus = ""
    return targets


def _strip_shell_wrappers_and_keywords(toks: list[str]) -> list[str]:
    i = 0
    while i < len(toks):
        t = toks[i]
        if t in ("if", "then", "elif", "else", "do", "while", "until", "!", "done", "fi"):
            i += 1
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
            i += 1
            continue
        if Path(t).name in ("sudo", "env", "command", "nohup", "time", "nice"):
            i += 1
            continue
        break
    return toks[i:]


def _expand_loop_target(tok: str, loop_vars: dict[str, list[str]]) -> list[str]:
    m = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", tok)
    if m and m.group(1) in loop_vars:
        return list(loop_vars[m.group(1)])
    return [tok]


def _expand_braces(pattern: str, limit: int = 128) -> list[str]:
    if "{" not in pattern or "," not in pattern:
        return [pattern]
    results = [pattern]
    while True:
        next_res: list[str] = []
        changed = False
        for item in results:
            mb = re.search(r"\{([^{}]+,[^{}]+)\}", item)
            if not mb:
                next_res.append(item)
                continue
            changed = True
            for opt in mb.group(1).split(","):
                next_res.append(item[: mb.start()] + opt + item[mb.end() :])
                if len(next_res) > limit:
                    return [pattern]
        results = next_res
        if not changed:
            return results


def _expand_target_globs(raw: str, cwd_path: Path | None) -> list[str]:
    out: list[str] = []
    for item in _expand_braces(_expand_tilde(raw)):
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


def _tool_cwd(parsed: object, base_cwd: Path | None) -> Path | None:
    if not isinstance(parsed, dict):
        return base_cwd
    for k in ("workdir", "Cwd", "cwd"):
        raw = parsed.get(k)
        if isinstance(raw, str) and raw.strip():
            p = Path(_expand_tilde(raw.strip()))
            return p if (p.is_absolute() or base_cwd is None) else (base_cwd / p)
    return base_cwd


def _git_subcommand_with_cwd(toks: list[str], cwd: Path | None) -> tuple[str, list[str], Path | None] | None:
    if not toks or Path(toks[0]).name != "git":
        return None
    cur = cwd
    i = 1
    while i < len(toks):
        t = toks[i]
        if t == "-C" and i + 1 < len(toks):
            p = Path(_expand_tilde(toks[i + 1]))
            cur = p if (p.is_absolute() or cur is None) else (cur / p)
            i += 2
            continue
        if t.startswith("-C") and len(t) > 2:
            p = Path(_expand_tilde(t[2:]))
            cur = p if (p.is_absolute() or cur is None) else (cur / p)
            i += 1
            continue
        if t in ("-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix"):
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        return t, toks[i + 1 :], cur
    return None


def _match_spec_tool_segment(seg: str) -> str | None:
    """Strictly verify that `seg` actually invokes `spec_check.py <subcmd>` or `check_indexes.py` (never ls/echo/git -m/--help)."""
    unq = _strip_quoted(seg)
    seg_no_redir = seg
    for rm in reversed(list(ALL_REDIR_STRIP_RE.finditer(seg))):
        if rm.start() < len(unq) and unq[rm.start()] == " ":
            continue
        seg_no_redir = seg_no_redir[: rm.start()] + " " + seg_no_redir[rm.end() :]
    try:
        raw_toks = shlex.split(seg_no_redir)
    except ValueError:
        raw_toks = seg_no_redir.split()
    toks = _strip_shell_wrappers_and_keywords(raw_toks)
    if not toks:
        return None
    # Unwrap `uv run ...` / `poetry run ...`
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
    # spec_check.py <subcmd> ...
    subcmd = next((a for a in rest if not a.startswith("-")), "")
    if subcmd == "validate":
        return "validate"
    if subcmd == "drift":
        return "drift"
    if subcmd == "audit":
        return "audit"
    if subcmd == "merge" and "--write" in rest:
        return "merge_write"
    if subcmd in ("status", "overlap"):
        return subcmd
    return None


def _spec_output_satisfies(kind: str, out_txt: str | None, masked_exit: bool) -> bool:
    """Validate captured stdout/stderr of spec_check/check_indexes (blocks FAILED behind `| tail` or `|| true`)."""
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
        # Opus P1-4: Only match index tool's own error lines — do NOT trip on `merge --write`'s
        # `warning: ... living spec is out of sync` when chained in one command!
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
    """Extract actual written file paths from a mutating shell segment (quoted-safe, redir-stripped, glob/brace/AST-aware)."""
    targets: list[str] = []
    lvars = loop_vars or {}
    unquoted = _strip_quoted(seg)

    # Strip all unquoted redirections before tokenizing operands
    seg_no_redir = seg
    redir_targets: list[str] = []
    for m in REDIRECT_RE.finditer(seg):
        if m.start() < len(unquoted) and unquoted[m.start()] == " ":
            continue
        t = (m.group(1) or m.group(2) or m.group(3) or "").strip("'\"")
        if t:
            redir_targets.append(t)

    input_redirs: list[str] = []
    for m_in in INPUT_REDIR_RE.finditer(seg):
        if m_in.start() < len(unquoted) and unquoted[m_in.start()] == " ":
            continue
        in_t = m_in.group(1) or m_in.group(2) or m_in.group(3) or ""
        if in_t:
            input_redirs.append(in_t)

    for rm in reversed(list(ALL_REDIR_STRIP_RE.finditer(seg))):
        if rm.start() < len(unquoted) and unquoted[rm.start()] == " ":
            continue
        seg_no_redir = seg_no_redir[: rm.start()] + " " + seg_no_redir[rm.end() :]

    try:
        raw_toks = shlex.split(seg_no_redir)
    except ValueError:
        raw_toks = seg_no_redir.split()
    toks = _strip_shell_wrappers_and_keywords(raw_toks)
    cmd = Path(toks[0]).name if toks else ""
    args = toks[1:] if toks else []

    # 1) Unquoted output redirections (> / >> / >| / &>)
    for t in redir_targets:
        for exp in _expand_loop_target(t, lvars):
            exp_t = _expand_tilde(exp)
            if not exp_t or SCRATCH_TARGET_RE.match(exp_t) or _is_output_capture_redirect(seg, toks, exp_t):
                continue
            targets.extend(_expand_target_globs(exp_t, cwd_path))

    # 2) Inline interpreter writes (python -c AST / node -e regex) + scratch script execution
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
        if s_info is not None:
            s_prog, s_body, _ = s_info
            if s_body is not None and s_prog not in SHELL_PROGS:
                _, sc_paths = _extract_inline_script_info(s_body, is_python=s_prog.startswith("python"))
                targets.extend(sc_paths)

    # 3) Command-specific file operands
    if toks:
        if cmd == "tee":
            for a in args:
                if a.startswith("-") or SCRATCH_TARGET_RE.match(_expand_tilde(a)):
                    continue
                for exp in _expand_loop_target(a, lvars):
                    targets.extend(_expand_target_globs(exp, cwd_path))
        elif cmd in ("rm", "unlink", "truncate"):
            for a in args:
                if a.startswith("-") or SCRATCH_TARGET_RE.match(_expand_tilde(a)):
                    continue
                for exp in _expand_loop_target(a, lvars):
                    targets.extend(_expand_target_globs(exp, cwd_path))
        elif cmd in ("cp", "mv", "ln", "install"):
            non_flags = [a for a in args if not a.startswith("-")]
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
        elif cmd == "sed":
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
                    patch_args = [a for a in sub_args if not a.startswith("-")]
                    for pf in (*patch_args, *input_redirs):
                        targets.extend(_targets_from_patch_file(pf, g_cwd))
                elif sub_name == "rm":
                    for a in sub_args:
                        if not a.startswith("-"):
                            for exp in _expand_loop_target(a, lvars):
                                for gp in _expand_target_globs(exp, g_cwd):
                                    p_obj = Path(gp)
                                    targets.append(str(g_cwd / p_obj) if (g_cwd is not None and not p_obj.is_absolute()) else gp)
                elif sub_name == "mv":
                    pos = [a for a in sub_args if not a.startswith("-")]
                    for p_mv in pos:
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
    """Return paths reverted to HEAD by `git checkout -- <paths>` or `git restore <paths>`."""
    try:
        raw_toks = shlex.split(seg)
    except ValueError:
        raw_toks = seg.split()
    toks = _strip_shell_wrappers_and_keywords(raw_toks)
    gsub = _git_subcommand_with_cwd(toks, cur_cwd)
    if not gsub:
        return []
    sub_name, sub_args, g_cwd = gsub
    reverted: list[str] = []
    if sub_name == "checkout" and "--" in sub_args:
        dd = sub_args.index("--")
        before_dd = [t for t in sub_args[:dd] if not t.startswith("-")]
        if not before_dd or before_dd == ["HEAD"]:
            for p_raw in sub_args[dd + 1 :]:
                p_obj = Path(_expand_tilde(p_raw))
                reverted.append(str(g_cwd / p_obj) if (g_cwd is not None and not p_obj.is_absolute()) else p_raw)
    elif sub_name == "restore":
        staged_only = any(t in ("--staged", "-S") for t in sub_args) and not any(t in ("--worktree", "-W") for t in sub_args)
        has_non_head_src = False
        pos_rs: list[str] = []
        idx = 0
        after_dd = False
        while idx < len(sub_args):
            tok = sub_args[idx]
            if not after_dd and tok == "--":
                after_dd = True
                idx += 1
                continue
            if not after_dd and tok in ("-s", "--source") and idx + 1 < len(sub_args):
                if sub_args[idx + 1] != "HEAD":
                    has_non_head_src = True
                idx += 2
                continue
            if not after_dd and tok.startswith("--source="):
                if tok.split("=", 1)[1] != "HEAD":
                    has_non_head_src = True
                idx += 1
                continue
            if not after_dd and tok.startswith("-"):
                idx += 1
                continue
            pos_rs.append(tok)
            idx += 1
        if not staged_only and not has_non_head_src:
            for p_raw in pos_rs:
                p_obj = Path(_expand_tilde(p_raw))
                reverted.append(str(g_cwd / p_obj) if (g_cwd is not None and not p_obj.is_absolute()) else p_raw)
    return reverted


def _has_spec_index(repo_root: Path | None) -> bool:
    if repo_root is None:
        return False
    return (repo_root / "specs" / "index.md").is_file() or (repo_root / "openspec" / "specs" / "index.md").is_file()


def _parse_yaml_simple_exact(text: str) -> dict[str, object]:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "parse_simple_yaml_text"):
        return dict(mod.parse_simple_yaml_text(text))
    data: dict[str, object] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        k, _, v = line.partition(":")
        k = k.strip()
        if not k or " " in k:
            continue
        v = re.sub(r"\s+#.*$", "", v).strip().strip("'\"")
        low = v.lower()
        data[k] = True if low == "true" else (False if low == "false" else v)
    return data


_RECONCILE_CACHE_SEGS = frozenset({
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox", ".cache", "htmlcov", ".nyc_output",
    ".venv", "venv", "node_modules",
    ".next", ".nuxt", ".svelte-kit", ".parcel-cache", ".turbo", ".eggs",
})
_RECONCILE_NOISE_BASENAME_RE = re.compile(
    r"^(?:\.coverage(?:\..+)?|coverage\.xml|cobertura\.xml|junit[^/]*\.xml|test-results[^/]*\.xml|report\.xml|"
    r"\.ds_store|thumbs\.db|out\.txt|results\.txt|test[-_]?results[^/]*\.txt|pytest[-_]?out[^/]*\.txt|"
    r"playwright[-_]?[^/]*\.txt|output[^/]*\.txt)$",
    re.I,
)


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
    if any(p in _RECONCILE_CACHE_SEGS or p.endswith(".egg-info") for p in parts):
        return True
    base = posixpath.basename(rel)
    if _RECONCILE_NOISE_BASENAME_RE.match(base):
        return True
    return rel.lower().endswith((".pyc", ".pyo"))


def _git_committed_files_since(
    repo_root: Path,
    baseline_head: str,
    baseline_reflog_len: int | None = None,
) -> set[str]:
    """Return workspace-relative paths modified by THIS session's local commits since `baseline_head`.

    Uses `HEAD` reflog delta (`baseline_reflog_len`) intersected with net `baseline_head..HEAD` tree diff so:
    - `switch -c feat -> commit -> switch main -> merge feat` is caught (Opus P1-1),
    - `git reset --hard` and `git revert` clear reverted files (Opus P1-2),
    - `git pull`, local worktree `git merge --squash` / `git cherry-pick`, and `git switch` cause zero false positives (Opus P1-8),
    - `git commit --amend` and `git push` cannot launder session commits.
    """
    if not baseline_head:
        return set()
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
            # Legacy fallback without baseline_reflog_len: use OLDEST occurrence in recent window so
            # `switch -c feat -> commit -> switch main -> merge feat` does not stop early at `switch main` (Opus P1-1)
            matches = [i for i, (sha, _) in enumerate(rows[:200]) if sha == baseline_head]
            if matches:
                n_new = matches[-1]

        if n_new == 0:
            return set()

        if n_new > 0:
            out: set[str] = set()
            session_created_shas: set[str] = set()
            for i in range(n_new):
                cur_sha, gs = rows[i]
                prev_sha = rows[i + 1][0] if (i + 1) < len(rows) else ""
                if not gs.startswith(("commit:", "commit (amend):", "commit (initial):", "cherry-pick:")):
                    continue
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

            if not out:
                return set()

            # Opus P1-2: Intersect with net `baseline_head..HEAD` tree diff so `git reset --hard` / `git revert` clears reverted files
            r_net = subprocess.run(
                ["git", "-c", "core.quotepath=false", "diff", "--name-only", "-z", baseline_head, "HEAD"],
                cwd=repo_root, capture_output=True, check=False, timeout=2,
            )
            if r_net.returncode == 0:
                out &= _parse_z_paths(r_net.stdout)
            if not out:
                return set()

            # Opus P1-8: Exclude files whose HEAD blob matches an external (non-session) branch/remote tip
            # (handles `git merge --squash <worktree-branch> && git commit` & `git cherry-pick <external-branch>`,
            # while NEVER exempting branches created in this session whose tip is in `session_created_shas`!)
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
                    r_sha = r_sha.strip()
                    r_name = r_name.strip()
                    if not r_sha or r_name == cur_ref or r_sha == baseline_head or r_sha in session_created_shas or r_sha in seen_tips:
                        continue
                    seen_tips.add(r_sha)
                    ext_tips.append(r_sha)
                    if len(ext_tips) >= 20:
                        break
            if ext_tips:
                git_paths = [f"{prefix}/{p}" if prefix else p for p in sorted(out)]

                def _ls_blob_oids(treeish: str, paths: list[str]) -> dict[str, str]:
                    lr = subprocess.run(
                        ["git", "-c", "core.quotepath=false", "ls-tree", "-z", treeish, "--", *paths],
                        cwd=repo_root, capture_output=True, check=False, timeout=2,
                    )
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

                head_oids = _ls_blob_oids("HEAD", git_paths)
                matched_ext: set[str] = set()
                if head_oids:
                    rem = set(head_oids.keys())
                    for tip in ext_tips:
                        if not rem:
                            break
                        rem_git = [f"{prefix}/{p}" if prefix else p for p in sorted(rem)]
                        tip_oids = _ls_blob_oids(tip, rem_git)
                        for p in list(rem):
                            if tip_oids.get(p) == head_oids[p]:
                                matched_ext.add(p)
                                rem.discard(p)
                out -= matched_ext
            return out

        # Fallback when reflog is unavailable or truncated: local unpushed commits since ancestor baseline_head
        anc = subprocess.run(
            ["git", "merge-base", "--is-ancestor", baseline_head, "HEAD"],
            cwd=repo_root, capture_output=True, check=False, timeout=2,
        )
        if anc.returncode != 0:
            return set()
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false", "log", "--format=", "--name-only", "-z", f"{baseline_head}..HEAD", "--not", "--remotes"],
            cwd=repo_root, capture_output=True, check=False, timeout=2,
        )
        return _parse_z_paths(r.stdout) if r.returncode == 0 else set()
    except (OSError, subprocess.SubprocessError):
        return set()


def _git_ls_tree_ref(repo_root: Path, ref: str, rel_dir: str) -> list[str]:
    try:
        prefix = _git_toplevel_prefix(repo_root)
        git_rel = f"{prefix}/{rel_dir}" if prefix else rel_dir
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false", "ls-tree", "-r", "--name-only", ref, "--", git_rel],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        if r.returncode != 0:
            return []
        prefix_slash = f"{prefix}/" if prefix else ""
        out: list[str] = []
        for ln in r.stdout.splitlines():
            p = ln.strip()
            if not p:
                continue
            if prefix_slash and p.startswith(prefix_slash):
                p = p[len(prefix_slash):]
            out.append(p)
        return out
    except (OSError, subprocess.SubprocessError):
        return []


def _archive_dir_digest(arch_ch: Path) -> str:
    """Deterministic SHA-256 over all files inside an archived change directory ("" if missing)."""
    if not arch_ch.is_dir():
        return ""
    h = hashlib.sha256()
    try:
        items: list[tuple[str, Path]] = []
        for p in arch_ch.rglob("*"):
            if p.is_file():
                items.append((p.relative_to(arch_ch).as_posix(), p))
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
    """Verify an archived change legitimately originated from an active change (Carbon P0-2, Opus P0-2, P1-5 & P1-8).

    Returns (is_verified_archive, declared_file_plan, is_verified_brownfield_no_fp).
    Never trusts fabricated, deleted, or tampered `changes/archive/*` directories!
    """
    try:
        arch_rel = arch_ch.relative_to(repo_root).as_posix() if not arch_ch.exists() else arch_ch.resolve().relative_to(repo_root.resolve()).as_posix()
    except (ValueError, OSError, RuntimeError):
        return False, set(), False
    m_ar = re.match(r"^((?:openspec/|specs/)?changes)/archive/([^/]+)$", arch_rel, re.I)
    if not m_ar:
        return False, set(), False
    ch_root, arch_name = m_ar.group(1), m_ar.group(2)
    # Deleted archive directory (e.g. `rm -rf changes/archive/<slug>`) is ALWAYS tampering (Carbon P1-1 / Opus P1-6)
    if not arch_ch.is_dir():
        return False, set(), False
    # If this archive dir ALREADY existed in baseline_head, modifying it in this session is historical tampering!
    if baseline_head and _git_ls_tree_ref(repo_root, baseline_head, arch_rel):
        return False, set(), False
    # Opus P0-2: Already-reconciled archive from an earlier turn of THIS session -> valid iff content digest is intact!
    if reconciled_archives and arch_rel in reconciled_archives:
        cur_dig = _archive_dir_digest(arch_ch)
        if cur_dig and cur_dig == reconciled_archives.get(arch_rel):
            declared = _change_declared_files(arch_ch)
            return True, declared, False
        return False, set(), False
    prop = arch_ch / "proposal.md"
    if not prop.is_file() or _proposal_has_open_decisions(prop):
        return False, set(), False
    if _check_archived_change_completeness([arch_ch], repo_root):
        return False, set(), False

    stripped_slug = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", arch_name)
    cand_slugs = [stripped_slug] + ([arch_name] if arch_name != stripped_slug else [])

    # 1) Primary (git): active change existed in `baseline_head` and is now removed from active changes/
    if baseline_head:
        for slug in cand_slugs:
            orig_rel = f"{ch_root}/{slug}"
            if (repo_root / orig_rel).exists():
                continue
            base_prop = _git_show_ref(repo_root, baseline_head, f"{orig_rel}/proposal.md")
            if base_prop is None:
                continue
            # Extract File Plan directly from UNMODIFIED `baseline_head` snapshot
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
            # Opus P1-8: Check if the archived change was a pre-existing brownfield (`legacy_unscoped` or >max_deltas/>4 caps) in `baseline_head`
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
            base_reqs = 0
            for sf in spec_files:
                stxt = _git_show_ref(repo_root, baseline_head, sf) or ""
                base_reqs += len(re.findall(r"(?m)^\s*###\s+Requirement\s*:", _strip_markdown_fences(stxt)))
            if base_reqs > max_lim or len(spec_files) > 4:
                return True, set(), True
            return True, set(), False

    # 2) Pre-session uncommitted active change (`proposal.md` already existed in `baseline_dirty`) or non-git turn mv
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

    # 3) Opus P0-2: Same-session full lifecycle (`create -> approve -> implement -> merge/audit -> archive mv` in one session)
    #    Valid ONLY on the real `mv`/`git mv` turn (`from_turn_mv=True`), NOT created in the same turn,
    #    and backed by merged delta specs (already verified above) or explicit `skip_specs: true` + completed tasks!
    if from_turn_mv:
        same_turn_set = same_turn_created_proposals or set()
        for slug in cand_slugs:
            orig_rel = f"{ch_root}/{slug}"
            if (repo_root / orig_rel).exists():
                continue
            if orig_rel in same_turn_set or slug in same_turn_set:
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
                declared = _change_declared_files(arch_ch)
                return True, declared, False
    return False, set(), False


def _git_show_ref(repo_root: Path, ref: str, rel_path: str) -> str | None:
    try:
        prefix = _git_toplevel_prefix(repo_root)
        git_rel = f"{prefix}/{rel_path}" if prefix else rel_path
        r = subprocess.run(
            ["git", "show", f"{ref}:{git_rel}"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _archived_meta_matches(repo_root: Path, rel: str, before: dict[str, object]) -> bool:
    """True when a deleted active `.openspec.yaml` was moved intact into `<changes_root>/archive/*<slug>/`."""
    m = re.match(r"^((?:openspec/|specs/)?changes)/(?!archive(?:/|$))([^/]+)/\.openspec\.yaml$", rel, re.I)
    if not m:
        return False
    arch_root = repo_root / m.group(1) / "archive"
    slug = m.group(2)
    if not arch_root.is_dir():
        return False
    try:
        for cand_dir in sorted(arch_root.iterdir()):
            if not cand_dir.is_dir():
                continue
            if cand_dir.name != slug and not cand_dir.name.endswith(f"-{slug}"):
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
) -> tuple[str | None, bool, dict[str, str]]:
    """Stop-time ground-truth git reconciliation against guard_check's session baseline_dirty.

    Returns (immediate_block_reason_or_None, added_new_prod_or_signal_dirty, verified_archive_digests).
    Uses per-file content hashes persisted across turns so merged+audited living specs,
    same-session archived changes, and already-verified prior-turn code edits never cause
    cross-turn Stop false positives (Opus P0-2, P1-1).
    """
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

    # Opus P0-2 & Carbon P1-1: Verify any archive created earlier in this session is still intact (catches `rm -rf` of uncommitted session archive!)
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
    committed_since = _git_committed_files_since(repo_root, baseline_head, baseline_reflog_len=baseline_reflog_len) if baseline_head else set()
    newly_dirty = {
        r for r in ((cur_dirty - baseline) | committed_since)
        if r not in captured_outs and not _is_reconcile_noise(r, repo_root=repo_root)
    }
    if not newly_dirty:
        return None, False, {}

    mod = _load_spec_check()
    # 1. Protected `.openspec.yaml` tampering check vs session baseline_head (or HEAD), honoring intact archive moves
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

    # Collect active changes for living-spec, ratchet, & File Plan reconciliation
    active_changes: list[Path] = []
    seen_ch: set[Path] = set()
    for cr in (repo_root / "openspec" / "changes", repo_root / "specs" / "changes", repo_root / "changes"):
        if not cr.is_dir():
            continue
        for d in sorted(cr.iterdir()):
            if not d.is_dir() or d.name == "archive" or d.name.startswith("."):
                continue
            rd = d.resolve()
            if rd in seen_ch or _change_is_parked(d):
                continue
            if any((d / f).exists() for f in ("proposal.md", ".openspec.yaml", "tasks.md", "specs")):
                seen_ch.add(rd)
                active_changes.append(d)

    # 1b. [DRAIN-ONLY] ratchet check vs session baseline_head on active changes (Carbon Design #3)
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

    # 2. Direct living-spec edits caught on disk or in session commits (skip living specs already reconciled, incl. retired `__DELETED__`!)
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
        if last_audit < 0 or (_has_spec_index(repo_root) and last_index_check < 0):
            return LIVING_SPEC_AUDIT_REASON, False, {}

    # 3. Approved in-progress & verified archived File Plan reconciliation (Carbon P0-1/P0-2/P1-1/P1-3, Opus P0-2/P1-5/P1-6/P1-8)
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
        try:
            rad = ad.resolve()
        except (OSError, RuntimeError):
            rad = ad
        if ad.is_dir() and rad not in seen_arch:
            seen_arch.add(rad)
            recently_archived.append((ad, True))
    for rel in sorted(newly_dirty):
        m_ar = re.match(r"^((?:openspec/|specs/)?changes/archive/[^/]+)/", rel, re.I)
        if m_ar:
            ad = repo_root / m_ar.group(1)
            try:
                rad = ad.resolve() if ad.exists() else ad
            except (OSError, RuntimeError):
                rad = ad
            if rad not in seen_arch:
                seen_arch.add(rad)
                recently_archived.append((ad, False))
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
            try:
                arch_rel_s = arch_ch.resolve().relative_to(repo_root.resolve()).as_posix()
                dig = _archive_dir_digest(arch_ch)
                if dig:
                    verified_archive_digests[arch_rel_s] = dig
            except (ValueError, OSError, RuntimeError):
                pass
        elif baseline_head and not from_mv:
            # Opus P2 & Carbon P1-1 / Opus P1-6: Reject direct creation, modification, or deletion (`rm -rf`) of `changes/archive/*`
            try:
                arch_rel_s = arch_ch.relative_to(repo_root).as_posix() if not arch_ch.exists() else arch_ch.resolve().relative_to(repo_root.resolve()).as_posix()
            except (ValueError, OSError, RuntimeError):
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
            is_struct = bool(mod.is_structural_boundary(rel)) if (mod and hasattr(mod, "is_structural_boundary")) else False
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
        # Carbon P1-2 + Carbon Design #2: Tier 0 & degraded_single_file Stop ground-truth backup!
        unreconciled_struct: list[str] = []
        unreconciled_prod: list[str] = []
        for rel in sorted(newly_dirty):
            if _is_already_reconciled_prod(rel):
                continue
            if archived_approved_fp and _file_plan_matches(rel, archived_approved_fp):
                continue
            is_struct = bool(mod.is_structural_boundary(rel)) if (mod and hasattr(mod, "is_structural_boundary")) else False
            if is_struct:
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
        # Opus P2 #5: Pure single-file rename (old file deleted + new file with identical baseline content) counts as 1 file under Tier 0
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
        # Carbon P1-3: On an archive turn for a change with an explicit File Plan, allow 0 extra undeclared prod files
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

    # 4. Feed ONLY prod/signal files modified in THIS turn (hash differs from reconciled_prod) into [DEC-04] sync tracking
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
    """Persist content hashes of legitimately reconciled dirty + session-committed files & archives across turns (Opus P0-1, P0-2, P1-1)."""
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
    committed_since = _git_committed_files_since(repo_root, baseline_head, baseline_reflog_len=baseline_reflog_len) if baseline_head else set()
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
    try:
        toks = _strip_shell_wrappers_and_keywords(shlex.split(seg))
    except ValueError:
        toks = _strip_shell_wrappers_and_keywords(seg.split())
    if not toks:
        return None
    prog = Path(toks[0]).name
    args = toks[1:]
    if prog == "git":
        args = [a for a in args if a != "mv" or False]
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] in ("-C", "-c") else 1
        if i >= len(args) or args[i] != "mv":
            return None
        args = args[i + 1 :]
    elif prog != "mv":
        return None
    pos = [a for a in args if not a.startswith("-")]
    if len(pos) < 2:
        return None
    dst_raw = _expand_tilde(pos[-1])
    dst_p = Path(dst_raw)
    if not dst_p.is_absolute() and cur_cwd is not None:
        dst_p = cur_cwd / dst_p
    if dst_p.name == "archive" and dst_p.is_dir():
        cand = dst_p / Path(pos[-2]).name
        if cand.is_dir():
            return cand
    return dst_p if dst_p.is_dir() else None


def _check_archived_change_completeness(arch_dirs: list[Path], repo_root: Path | None) -> str | None:
    """Opus P1-5 & Carbon Design #5: Verify archived change deltas were actually merged and free of ESCALATE/UNCOVERED_REQ."""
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
                    sample = "; ".join(hard[:3])
                    return (
                        f"Blocked archive of `{ad.name}`: unresolved drift items remain ({sample}). "
                        "Complete or split them out before archiving."
                    )
            except Exception:
                pass
    return None


def active_harness_block_reason(entries: list[dict], final_text: str | None = None,
                                cwd: str | None = None, session_id: str = "",
                                persist_on_allow: bool = True) -> str | None:
    """Check Active Harness Stop-hook gates: spec validation, living-spec audit, open [DEC-NN], archive audit, Vibe Spec sync, and git ground truth."""
    start = max((i for i, e in enumerate(entries) if _is_user_prompt(e)), default=-1)
    turn = entries[start + 1 :]
    failed_ids = _collect_failed_call_ids(turn)
    drift_ok_ids = _collect_drift_report_ids(turn)
    call_outputs = _collect_call_outputs(turn)
    cwd_path = Path(cwd).resolve() if cwd and Path(cwd).exists() else (Path(cwd) if cwd else None)
    repo_root = _find_managed_root(cwd)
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
        nonlocal repo_root
        if repo_root is not None:
            return repo_root
        p = Path(_expand_tilde(raw_p.strip("<>'\"")))
        if not p.is_absolute() and active_cwd is not None:
            p = active_cwd / p
        found = _find_managed_root(p)
        if found is not None:
            repo_root = found
        return repo_root

    def _record_path_edit(raw_p: str, at_step: float, active_cwd: Path | None) -> bool:
        """Record a single edited path at `at_step`; returns True if path was a spec/living-spec file."""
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
        rel_p = _norm_rel_path(norm_p, rr, eff_cwd)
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
        if _is_living_spec_path(norm_p, rr, active_cwd):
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
                    # `false && <cmd>` never executes `<cmd>`
                    prev_sep = sep_after
                    continue

                seg_hd_ids = re.findall(r"<<HEREDOC_(\d+)", seg)
                seg_clean = re.sub(r"<<HEREDOC_\d+", " ", seg)

                # Capture scratch scripts written via heredoc or echo/printf in this segment
                unq = _strip_quoted(seg_clean)
                try:
                    raw_toks = shlex.split(seg_clean)
                except ValueError:
                    raw_toks = seg_clean.split()
                stripped_toks = _strip_shell_wrappers_and_keywords(raw_toks)
                prog = Path(stripped_toks[0]).name if stripped_toks else ""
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

                # Record interpreter heredoc writes attached to this exact segment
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

                # Track `for var in items...`
                m_for = re.match(r"^\s*for\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\s+(.+)$", seg_clean)
                if m_for:
                    try:
                        loop_vars[m_for.group(1)] = shlex.split(m_for.group(2))
                    except ValueError:
                        loop_vars[m_for.group(1)] = m_for.group(2).split()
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
                        try:
                            cur_cwd = (nd if nd.is_absolute() else (base / nd)).resolve()
                        except (OSError, RuntimeError):
                            pass
                    prev_sep = sep_after
                    prev_was_false = False
                    continue
                if prog == "pushd" and len(stripped_toks) >= 2:
                    dir_stack.append(cur_cwd)
                    target_dir = _expand_tilde(stripped_toks[1])
                    base = cur_cwd if cur_cwd is not None else repo_root
                    if base is not None and "$" not in target_dir:
                        nd = Path(target_dir)
                        try:
                            cur_cwd = (nd if nd.is_absolute() else (base / nd)).resolve()
                        except (OSError, RuntimeError):
                            pass
                    prev_sep = sep_after
                    prev_was_false = False
                    continue
                if prog == "popd":
                    if dir_stack:
                        cur_cwd = dir_stack.pop()
                    prev_sep = sep_after
                    prev_was_false = False
                    continue

                # Recurse into nested `bash -c` / `sh -c` / `eval` AND shell scratch scripts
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

                # Check strict spec_check.py / check_indexes.py invocation + output verification
                spec_kind = _match_spec_tool_segment(seg_clean)
                masked_exit = sep_after in ("|", "||")
                if allow_drift_only:
                    if spec_kind == "drift" and _spec_output_satisfies("drift", out_txt, masked_exit):
                        last_spec_drift = max(last_spec_drift, seg_step)
                        prev_sep = sep_after
                        prev_was_false = False
                        continue
                    # Do NOT skip subsequent `;`/`\n`/`||` write segments in a compound failing command!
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
                        if _spec_output_satisfies(spec_kind, out_txt, masked_exit):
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
                        elif spec_kind == "init":
                            m_init = re.search(r"\binit\s+([^\s'\";&|]+)", seg_clean)
                            if m_init and not m_init.group(1).startswith("-"):
                                turn_created_proposals.add(m_init.group(1))
                        prev_sep = sep_after
                        prev_was_false = False
                        continue

                # Handle `git checkout -- <paths>` / `git restore <paths>` revert pruning (Carbon P1-4)
                reverted_raw = _extract_git_head_revert_paths_from_seg(seg_clean, cur_cwd)
                if reverted_raw:
                    for rv in reverted_raw:
                        rr = _ensure_repo_root_for_path(rv, cur_cwd)
                        r_rel = _norm_rel_path(rv, rr, cur_cwd)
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
                    is_in_place_edit = bool(re.match(r"^\s*(?:sed|perl|patch)\b", seg_clean))
                    matched_spec = False
                    for raw_t in write_targets:
                        if _record_path_edit(raw_t, seg_step, cur_cwd):
                            matched_spec = True
                        if not is_in_place_edit:
                            rr_t = repo_root or _find_managed_root(cur_cwd)
                            rel_t = _norm_rel_path(raw_t, rr_t, cur_cwd)
                            m_pt = re.match(r"^((?:openspec/|specs/)?changes/([^/]+))/proposal\.md$", rel_t or "", re.I)
                            if m_pt and m_pt.group(2).lower() != "archive":
                                turn_created_proposals.add(m_pt.group(1))
                                turn_created_proposals.add(m_pt.group(2))
                    if not matched_spec and write_targets:
                        last_code_edit = max(last_code_edit, seg_step)
                    elif not matched_spec and not write_targets:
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
                        rel_pr = _norm_rel_path(p, rr_p, eff_cwd)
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
                    texts = [
                        c.get("text", "") for c in parts
                        if isinstance(c, dict) and c.get("type") in ("output_text", "text")
                    ]
                    if texts:
                        transcript_text = "".join(texts)

    idx_ok = (not _has_spec_index(repo_root)) or (last_index_check >= max(last_merge_write, last_living_spec_edit))
    audited_living = (
        (last_merge_write >= 0 and last_audit >= last_merge_write and idx_ok)
        or (last_living_spec_edit >= 0 and last_audit >= last_living_spec_edit and idx_ok)
    )
    # Opus P1-5 & Carbon Design #5: Unmerged / incomplete archive is ALWAYS caught regardless of final wording
    if last_archive_mv >= 0 and archive_mv_dests and not _emergency_active(repo_root, agent_emergencies):
        arch_err = _check_archived_change_completeness(archive_mv_dests, repo_root)
        if arch_err:
            return arch_err

    # Filter out proposals that already existed in an earlier turn (Opus P0-2: prevent single-turn fake archive while allowing Turn 2 Write)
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
    if not claims_success(text):
        verified_arch_nonclaim: dict[str, str] = {}
        if persist_on_allow and repo_root is not None and session_id and archive_mv_dests:
            srec_nc = _read_guard_session_receipt(repo_root, session_id)
            if isinstance(srec_nc, dict) and isinstance(srec_nc.get("baseline_dirty"), list):
                b_dirty_nc = {str(x) for x in srec_nc["baseline_dirty"] if isinstance(x, str)}
                b_head_nc = str(srec_nc.get("baseline_head") or "").strip()
                r_arch_nc = srec_nc.get("reconciled_archives") if isinstance(srec_nc.get("reconciled_archives"), dict) else {}
                mod_nc = _load_spec_check()
                for ad in archive_mv_dests:
                    v_ok, _, _ = _verified_archived_change_info(
                        repo_root, b_head_nc, b_dirty_nc, ad, mod_nc,
                        from_turn_mv=True, reconciled_archives=r_arch_nc,
                        same_turn_created_proposals=same_turn_created_proposals,
                    )
                    if v_ok:
                        try:
                            arel = ad.resolve().relative_to(repo_root.resolve()).as_posix()
                            dig = _archive_dir_digest(ad)
                            if dig:
                                verified_arch_nonclaim[arel] = dig
                        except (ValueError, OSError, RuntimeError):
                            pass
        if persist_on_allow and repo_root is not None and session_id and (audited_living or verified_arch_nonclaim):
            _persist_reconciled_git_state(
                repo_root, session_id, audited_living=audited_living, include_prod=False,
                verified_archives=verified_arch_nonclaim,
            )
        return None

    # Ground-truth git reconciliation (Opus P2 architecture): catches shell bypasses that actually mutated disk
    turn_had_sync_edits = last_sync_edit >= 0
    verified_archive_digests: dict[str, str] = {}
    if repo_root is not None and session_id:
        git_block, added_dirty_prod, verified_archive_digests = _git_reconcile_block_reason(
            repo_root, session_id, agent_emergencies,
            last_merge_write=last_merge_write, last_audit=last_audit, last_index_check=last_index_check,
            edited_prod_files=edited_prod_files, edited_signal_files=edited_signal_files,
            archive_mv_dests=archive_mv_dests,
            same_turn_created_proposals=same_turn_created_proposals,
        )
        if git_block:
            return git_block
        # Even if `should_block` (missing test) blocks this turn, lock verified archive digest so Turn 2-retry won't misflag it!
        if verified_archive_digests and not persist_on_allow:
            _persist_reconciled_git_state(
                repo_root, session_id, audited_living=False, include_prod=False,
                verified_archives=verified_archive_digests,
            )
        # On a pure merge/archive turn with no source edits in THIS turn, don't re-trigger [DEC-04] from prior turns' dirty files
        if added_dirty_prod and not turn_had_sync_edits and last_merge_write < 0 and last_archive_mv < 0:
            last_sync_edit = float(step)

    if last_spec_edit >= 0 and last_spec_check < last_spec_edit:
        archived_after_edit = last_archive_mv >= last_spec_edit
        merged_and_audited = last_merge_write >= last_spec_edit and last_audit >= last_merge_write
        if not (archived_after_edit or merged_and_audited):
            return SPEC_VALIDATE_REASON

    # H1: Direct edits to living specs (`specs/<cap>/spec.md`) require post-edit `spec_check.py audit` (+ `check_indexes.py`)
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

    # [DEC-04] + Carbon Design #1 & P1-3: High-SNR + cross-turn cumulative Vibe Spec sync Stop gate
    # (removes blind `[REQ-...]` auto-exemption; preserves 0 false positives on 1-file pure bugfix!)
    is_pure_merge_or_archive_turn = (last_merge_write >= 0 or last_archive_mv >= 0) and not turn_had_sync_edits
    srec_sync = _read_guard_session_receipt(repo_root, session_id) if (repo_root is not None and session_id) else None
    prev_unsynced_prod = set(srec_sync.get("unsynced_prod_files", [])) if isinstance(srec_sync, dict) else set()
    prev_unsynced_turns = int(srec_sync.get("unsynced_code_turns", 0)) if isinstance(srec_sync, dict) else 0
    synced_this_turn = edited_delta_spec or is_pure_merge_or_archive_turn or (last_spec_drift >= last_sync_edit and last_spec_drift >= 0)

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
        # Allowed (either single-file <=2 turns or explicit verbal exemption): persist cumulative watermark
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


def _is_antigravity(payload: dict) -> bool:
    return any(k in payload for k in ("hookEventName", "transcriptPath", "terminationReason", "executionNum"))


def main() -> int:
    is_agy = False
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        is_agy = _is_antigravity(payload)
        cwd = payload.get("cwd") or (payload.get("workspacePaths") or [None])[0]

        if is_agy:
            reason = payload.get("terminationReason")
            exec_num = payload.get("executionNum", 0)
            if (
                (reason and reason != "NO_TOOL_CALL")
                or payload.get("continuationActive") is True
                or (isinstance(exec_num, int) and exec_num > 0)
            ):
                print(json.dumps({"decision": "allow"}))
                return 0
            raw_tp = payload.get("transcriptPath")
            path = Path(raw_tp) if isinstance(raw_tp, str) and raw_tp.strip() else Path("")
            if path.name == "transcript.jsonl":
                full = path.with_name("transcript_full.jsonl")
                if full.is_file():
                    path = full
            if not path.is_file():
                art_dir = payload.get("artifactDirectoryPath")
                if isinstance(art_dir, str) and art_dir.strip():
                    logs = Path(art_dir) / ".system_generated" / "logs"
                    for fname in ("transcript_full.jsonl", "transcript.jsonl"):
                        cand = logs / fname
                        if cand.is_file():
                            path = cand
                            break
            if path.is_file():
                entries = _entries(path)
                sid = str(payload.get("conversationId") or "")
                sb = should_block(entries)
                ah_reason = active_harness_block_reason(entries, cwd=cwd, session_id=sid, persist_on_allow=not sb)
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

        if payload.get("stop_hook_active"):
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
        sb = should_block(entries, final)
        ah_reason = active_harness_block_reason(entries, final, cwd=cwd, session_id=sid, persist_on_allow=not sb)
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
