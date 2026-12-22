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
import importlib.util
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
from pathlib import Path

EDIT_TOOLS = frozenset({
    "Edit", "MultiEdit", "Write", "NotebookEdit",
    "edit_file", "write_file",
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
PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(?:Add|Update|Delete)\s+File:\s+(.+?)\s*$", re.M)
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
    "golden cases/registers) while an active spec-bearing change exists, without updating "
    "`changes/<slug>/specs/**/spec.md` or running `spec_check.py drift`. Sync the delta spec, run "
    "`spec_check.py drift`, or state explicitly why no spec update is needed (`no spec delta`, "
    "`spec unchanged`, `未改对外行为`, `纯实现修复`, or cite the covered `[REQ-...]`)."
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


HEREDOC_RE = re.compile(
    r"<<-?\s*(['\"]?)([A-Za-z0-9_-]+)\1([^\n]*)\n(.*?(?:\n|^))[ \t]*\2[ \t]*(?=\n|$)",
    re.S,
)
SHELL_WRITE_RE = re.compile(
    r"\bsed\s+(-[a-zA-Z]*i\b|--in-place)|\bperl\s+-[a-zA-Z]*i|\btee\b(?!\s+/dev/null)|"
    r"\bgit\s+(apply|am|checkout\s+--|restore)\b|\bpatch\s|"
    r"(?<![0-9&>])>>?\s*(?!&|/dev/null)[^\s|&;<>]+"
)
SCRIPT_WRITE_RE = re.compile(
    r"""\bopen\s*\([^)]*['"][wax]\+?b?['"]|\.(?:write_text|write_bytes)\s*\(|"""
    r"""\b(?:writeFileSync|writeFile|appendFileSync|appendFile|unlinkSync|rmSync)\s*\(|"""
    r"""\b(?:os\.(?:remove|unlink|replace|rename)|shutil\.(?:rmtree|copy2?|move)|fs\.(?:write|rm|unlink))\s*\("""
)
SCRIPT_LITERAL_WRITE_PATTERNS = (
    re.compile(r"""\bopen\s*\(\s*['"]([^'"]+)['"]\s*,\s*['"][wax]\+?b?['"]"""),
    re.compile(r"""\bPath\s*\(\s*['"]([^'"]+)['"]\s*\)\s*\.\s*(?:write_text|write_bytes|unlink)\s*\("""),
    re.compile(r"""\b(?:writeFileSync|writeFile|appendFileSync|appendFile|unlinkSync|rmSync)\s*\(\s*['"]([^'"]+)['"]"""),
    re.compile(r"""\b(?:os\.(?:remove|unlink|replace|rename)|shutil\.(?:rmtree|copy2?|move)|fs\.(?:writeFileSync|writeFile|rmSync|rm|unlinkSync|unlink))\s*\(\s*['"]([^'"]+)['"]"""),
)
DYNAMIC_SCRIPT_WRITE_RE = re.compile(
    r"""\bopen\s*\(\s*(?!['"])[^,)]+,\s*['"][wax]\+?b?['"]|"""
    r"""\b(?:writeFileSync|writeFile|appendFileSync|appendFile|unlinkSync|rmSync|os\.(?:remove|unlink|replace|rename)|fs\.(?:rm|unlink))\s*\(\s*(?!['"])|"""
    r"""\bPath\s*\(\s*(?!['"])[^)]+\)\s*\.\s*(?:write_text|write_bytes|unlink)\s*\("""
)
INTERPRETER_SEG_RE = re.compile(
    r"^\s*(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*)(?:(?:sudo|env|command|nohup|time|nice)\s+)*"
    r"(?:python(?:\d+(?:\.\d+)*)?|node|perl|ruby|php|osascript)\b.*\s-(?:[A-Za-z]*[ceE]|r|-)\b"
)
READ_ONLY_RE = re.compile(
    r"^\s*(ls|ll|cat|head|tail|less|more|grep|rg|ag|find|fd|pwd|echo|printf|wc|which|type|file|stat|"
    r"tree|du|df|env|date|whoami|cd|true|sed\s+-n|awk\s+'[^']*print|"
    r"git\s+(status|diff|log|show|branch|remote|rev-parse|ls-files|blame))\b"
)
SEGMENT_SPLIT = re.compile(r"&&|\|\||;|\n|\|")
REDIRECT_RE = re.compile(r"(?<![0-9>=-])>>?\s*(?!&)([^\s|&;<>]+)")
SCRATCH_TARGET_RE = re.compile(r"^(/dev/|/tmp/|/private/tmp/|/var/folders/|\$TMPDIR|\$\{TMPDIR)")
CONTENT_WRITERS_RE = re.compile(r"^\s*(echo|printf|cat|tee)\b")
DOC_SUFFIXES = (".md", ".mdx", ".rst", ".adoc")  # not .txt: requirements.txt, CMakeLists.txt are code
CAPTURE_SUFFIXES = (".log", ".out", ".err")  # redirecting a program's output here is capture, not an edit


def split_segments(cmd: str) -> list[str]:
    """Split a shell line on unquoted ;, |, ||, && and newlines (quotes and escapes respected)."""
    segs, cur, quote, i = [], [], None, 0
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
            while i < len(cmd) and cmd[i] != "\n":  # an unquoted comment runs to the end of the line
                i += 1
            continue
        elif ch in ("'", '"'):
            quote = ch
            cur.append(ch)
        elif ch == "\\" and i + 1 < len(cmd):
            cur += [ch, cmd[i + 1]]
            i += 1
        elif ch in ";|\n" or cmd.startswith("&&", i):
            if cmd.startswith(("&&", "||"), i):
                i += 1
            segs.append("".join(cur))
            cur = []
        elif ch == "&":
            prev_ch = cmd[i - 1] if i > 0 else ""
            next_ch = cmd[i + 1] if i + 1 < len(cmd) else ""
            if prev_ch in (">", "<") or next_ch == ">":
                cur.append(ch)
            else:
                segs.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
        i += 1
    segs.append("".join(cur))
    return [s for s in segs if s.strip()]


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


def _inline_script_writes_workspace(text: str, *, require_interpreter: bool = False) -> bool:
    """True when inline interpreter script writes outside scratch paths (/tmp, $TMPDIR, /dev)."""
    if require_interpreter and not INTERPRETER_SEG_RE.search(text):
        return False
    if not SCRIPT_WRITE_RE.search(text):
        return False
    raw_literals = [m.group(1) for pat in SCRIPT_LITERAL_WRITE_PATTERNS for m in pat.finditer(text) if m.group(1)]
    if any(not SCRATCH_TARGET_RE.match(p) for p in raw_literals):
        return True
    if DYNAMIC_SCRIPT_WRITE_RE.search(text) or not raw_literals:
        return True
    return False


def _file_op_mutates_workspace(seg: str) -> bool:
    """True for rm/cp/mv/touch/mkdir/... unless all target arguments are scratch paths (/tmp, $TMPDIR)."""
    if not re.match(
        r"^\s*(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*)(?:sudo\s+)?"
        r"(?:rm|cp|mv|touch|mkdir|rmdir|chmod|chown|ln|install|truncate)\b",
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
    if prog in ("cp", "ln", "install") and len(pos) >= 2:
        return not SCRATCH_TARGET_RE.match(pos[-1])
    return any(not SCRATCH_TARGET_RE.match(p) for p in pos)


def _segment_writes(seg: str) -> bool:
    """A segment edits files when it rewrites them in place, mutates workspace files, or puts content into a workspace file.
    Redirecting a program's output (`pytest > log`) or writing to a scratch path is not an edit."""
    if _archive_segment_kind(seg):
        return False
    if re.search(
        r"\bsed\s+(-[a-zA-Z]*i\b|--in-place)|\bperl\s+-[a-zA-Z]*i|"
        r"\bgit\s+(apply|am|checkout|restore|reset|clean|mv|rm)\b|\bpatch\s",
        seg,
    ):
        return True
    # File-mutating shell commands cannot launder unverified edits as a "verification run" (scratch /tmp excluded).
    if _file_op_mutates_workspace(seg):
        return True
    if _inline_script_writes_workspace(seg, require_interpreter=True):  # inline code (python -c, node -e) that writes workspace files
        return True
    tee = re.search(r"\btee\b(?:\s+-a)?\s+([^\s|&;<>]+)", seg)
    if tee and not SCRATCH_TARGET_RE.match(tee.group(1)):
        return True
    unquoted = _strip_quoted(seg)
    for m in REDIRECT_RE.finditer(seg):
        if unquoted[m.start()] == " ":
            continue
        target = m.group(1)
        if SCRATCH_TARGET_RE.match(target):
            continue
        if target.lower().endswith(CAPTURE_SUFFIXES) and not CONTENT_WRITERS_RE.match(seg):
            continue  # `pytest > test-output.log`: the program ran, its output was saved
        return True
    return False


def _shell_effect(cmd: str) -> tuple[bool, bool]:
    """(writes files, runs something non-read-only after its last write) for one shell command."""
    bodies = [m.group(4) for m in HEREDOC_RE.finditer(cmd)]
    marked = HEREDOC_RE.sub(lambda m: f" <<HEREDOC {m.group(3)} ", cmd)
    segments = split_segments(marked)
    write_idx = [i for i, seg in enumerate(segments) if _segment_writes(seg.replace("<<HEREDOC", ""))
                 or ("<<HEREDOC" in seg and REDIRECT_RE.search(seg)
                     and not all(SCRATCH_TARGET_RE.match(t) for t in REDIRECT_RE.findall(seg)))]
    if any(_inline_script_writes_workspace(b) for b in bodies):
        # The heredoc body runs in the segment that opened it.
        write_idx += [i for i, seg in enumerate(segments) if "<<HEREDOC" in seg] or [0]
    last_write = max(write_idx, default=-1)
    after = segments[last_write + 1:] if last_write >= 0 else segments
    runs = any(not READ_ONLY_RE.match(seg) and "<<HEREDOC" not in seg.split()[0:1] for seg in after)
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


def _extract_js_string_field(obj_raw: str, keys: tuple[str, ...]) -> str | None:
    key_pat = "|".join(re.escape(k) for k in keys)
    m = re.search(rf"""(?:["']?(?:{key_pat})["']?)\s*:\s*""", obj_raw)
    if not m:
        return None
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
    """Unpack Codex 0.177.4 Code Mode `custom_tool_call name='exec'` JS tool invocations (incl. backticks, write_stdin, eval(load))."""
    if not isinstance(raw_code, str):
        return []
    calls: list[tuple[str, object]] = []
    if "tools." in raw_code:
        for m in re.finditer(r"\btools\.(exec_command|apply_patch|write_stdin)\s*\(", raw_code):
            sub_name = m.group(1)
            arg_raw = _extract_balanced_arg(raw_code, m.end())
            if not arg_raw:
                continue
            if arg_raw.startswith("{"):
                try:
                    parsed_obj = json.loads(arg_raw)
                    if sub_name == "write_stdin":
                        ch = str(parsed_obj.get("chars") or "").strip()
                        if ch:
                            calls.append(("exec_command", {"cmd": ch}))
                    else:
                        calls.append((sub_name, parsed_obj))
                    continue
                except json.JSONDecodeError:
                    pass
                if sub_name == "exec_command":
                    val = _extract_js_string_field(arg_raw, ("cmd", "command"))
                    if val:
                        calls.append(("exec_command", {"cmd": val}))
                elif sub_name == "write_stdin":
                    val = _extract_js_string_field(arg_raw, ("chars",))
                    if val and val.strip():
                        calls.append(("exec_command", {"cmd": val.strip()}))
                elif sub_name == "apply_patch":
                    val = _extract_js_string_field(arg_raw, ("patch", "input"))
                    if val:
                        calls.append(("apply_patch", {"patch": val}))
            elif sub_name == "apply_patch":
                if arg_raw.startswith('"'):
                    try:
                        calls.append(("apply_patch", json.loads(arg_raw)))
                        continue
                    except json.JSONDecodeError:
                        pass
                calls.append(("apply_patch", arg_raw[1:-1]))
    if not calls and re.search(r"\beval\s*\(\s*load\s*\(", raw_code):
        # Codex REPL helper wrapper: inspect string arguments passed to eval(load(...))(...) instead of assuming verified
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
                inner = _extract_js_string_field(arg_raw, ("cmd", "command", "patch", "input")) or ""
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
        return PATCH_FILE_RE.findall(patch_text) if isinstance(patch_text, str) else []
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
            for k in ("file_path", "path", "Path", "TargetFile", "notebook_path")
            if isinstance(parsed.get(k), str)
        ]
    return []


def _edits_only_docs(name: str, args: object) -> bool:
    """True when an edit tool call names only documentation files (.md, .mdx, .rst, .adoc)."""
    paths = _extract_edited_paths(name, args)
    return bool(paths) and all(p.strip().lower().endswith(DOC_SUFFIXES) for p in paths)


def _result_text(obj: dict) -> str:
    texts: list[str] = []
    for k in ("content", "output", "stdout", "stderr"):
        val = obj.get(k)
        if isinstance(val, str):
            texts.append(val)
        elif isinstance(val, list):
            texts.extend(c.get("text", "") for c in val if isinstance(c, dict) and isinstance(c.get("text"), str))
    return "\n".join(texts)


def _is_valid_drift_report_output(obj: dict) -> bool:
    txt = _result_text(obj)
    return (
        "## Drift Report" in txt
        and "UNASKED:" not in txt
        and "MISSING_FILE_PLAN:" not in txt
        and "Traceback (most recent call last)" not in txt
    )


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
    step, last_edit, last_run, transcript_text = 0, -1.0, -1.0, ""

    def record(name: str, args: object, call_id: str | None = None) -> None:
        nonlocal last_edit, last_run
        if name == "exec":
            for sub_name, sub_args in _extract_codex_exec_calls(args):
                record(sub_name, sub_args, call_id)
            return
        failed = bool(call_id and call_id in failed_ids)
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
            if writes and not failed:
                last_edit = step
            if runs and not failed:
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
    return (
        (cand / "openspec").is_dir()
        or (cand / "specs" / "index.md").is_file()
        or (cand / "specs" / "changes").is_dir()
        or (cand / ".harness").is_dir()
        or ((cand / "specs").is_dir() and _has_root_proposal(cand))
    )


def _find_managed_root(cwd: str | None) -> Path | None:
    if not cwd:
        return None
    start = Path(cwd)
    if not start.exists():
        return None
    cur = start.resolve()
    for cand in (cur, *cur.parents):
        if _is_managed_repo(cand):
            return cand
        if (cand / ".git").exists():
            return None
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
        r = subprocess.run(
            ["git", "cat-file", "-e", f"HEAD:{rel_path}"],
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
    s = raw.strip().strip("'\"").replace("\\", "/")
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
        except ValueError:
            return ""
        norm = posixpath.normpath(rel)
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


def _is_prod_source_path(rel: str) -> bool:
    if not rel:
        return False
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_production_source"):
        return bool(mod.is_production_source(rel, allow_companion_configs=True))
    low = rel.lower()
    if low.startswith(("specs/", "openspec/", "changes/", "docs/", ".harness/", "tests/", "test/", "__tests__/")):
        return False
    return not low.endswith(DOC_SUFFIXES)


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
                p = raw_p.strip("`'\",;:.").rstrip("/").lstrip("./")
                if p and ("/" in p or "." in p or p.lower() in _EXTENSIONLESS_FILES):
                    out.add(p)
            for raw_p, _ in _FILE_OP_SUFFIX_RE.findall(scan):
                p = raw_p.strip("`'\",;:.").rstrip("/").lstrip("./")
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
                rel = p.resolve().relative_to(repo_root.resolve()).as_posix() if p.is_absolute() else raw_p.replace("\\", "/").lstrip("./")
            except ValueError:
                rel = raw_p.replace("\\", "/").lstrip("./")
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


def _shell_write_target_paths(
    seg: str,
    cwd_path: Path | None = None,
    loop_vars: dict[str, list[str]] | None = None,
) -> list[str]:
    """Extract only actual written file paths from a mutating shell segment (quoted-safe, redir-stripped)."""
    targets: list[str] = []
    lvars = loop_vars or {}
    unquoted = _strip_quoted(seg)

    # 1) Inline interpreter literal write paths (python -c / node -e)
    for pat in SCRIPT_LITERAL_WRITE_PATTERNS:
        for m in pat.finditer(seg):
            p = m.group(1).strip()
            if p and not SCRATCH_TARGET_RE.match(p):
                targets.append(p)

    # 2) Unquoted output redirections (> / >>)
    for m in REDIRECT_RE.finditer(seg):
        if m.start() < len(unquoted) and unquoted[m.start()] == " ":
            continue
        t = m.group(1).strip("'\"")
        if t and not SCRATCH_TARGET_RE.match(t) and not t.lower().endswith(CAPTURE_SUFFIXES):
            targets.extend(_expand_loop_target(t, lvars))

    input_redirs: list[str] = []
    for m_in in INPUT_REDIR_RE.finditer(seg):
        if m_in.start() < len(unquoted) and unquoted[m_in.start()] == " ":
            continue
        in_t = m_in.group(1) or m_in.group(2) or m_in.group(3) or ""
        if in_t:
            input_redirs.append(in_t)

    # Strip all unquoted redirections (including 2>&1, 2>/dev/null, > out) before tokenizing operands
    seg_no_redir = seg
    for rm in reversed(list(ALL_REDIR_STRIP_RE.finditer(seg))):
        if rm.start() < len(unquoted) and unquoted[rm.start()] == " ":
            continue
        seg_no_redir = seg_no_redir[: rm.start()] + " " + seg_no_redir[rm.end() :]

    # 3) Command-specific file operands (sed -i, perl -i, tee, cp, mv, git apply, patch)
    try:
        raw_toks = shlex.split(seg_no_redir)
    except ValueError:
        raw_toks = seg_no_redir.split()
    toks = _strip_shell_wrappers_and_keywords(raw_toks)
    if toks:
        cmd = Path(toks[0]).name
        args = toks[1:]
        if cmd == "tee":
            for a in args:
                if a.startswith("-") or SCRATCH_TARGET_RE.match(a):
                    continue
                targets.extend(_expand_loop_target(a, lvars))
        elif cmd in ("cp", "mv"):
            non_flags = [a for a in args if not a.startswith("-")]
            if len(non_flags) >= 2 and not SCRATCH_TARGET_RE.match(non_flags[-1]):
                targets.extend(_expand_loop_target(non_flags[-1], lvars))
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
                    if exp and not SCRATCH_TARGET_RE.match(exp):
                        targets.append(exp)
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
                    if exp and not SCRATCH_TARGET_RE.match(exp):
                        targets.append(exp)
        elif cmd == "git" and args and args[0] == "apply":
            patch_args = [a for a in args[1:] if not a.startswith("-")]
            for pf in (*patch_args, *input_redirs):
                targets.extend(_targets_from_patch_file(pf, cwd_path))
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


def _has_spec_index(repo_root: Path | None) -> bool:
    if repo_root is None:
        return False
    return (repo_root / "specs" / "index.md").is_file() or (repo_root / "openspec" / "specs" / "index.md").is_file()


def active_harness_block_reason(entries: list[dict], final_text: str | None = None,
                                cwd: str | None = None) -> str | None:
    """Check Active Harness Stop-hook gates: spec validation, living-spec audit, open [DEC-NN], archive audit, and Vibe Spec sync."""
    start = max((i for i, e in enumerate(entries) if _is_user_prompt(e)), default=-1)
    turn = entries[start + 1 :]
    failed_ids = _collect_failed_call_ids(turn)
    drift_ok_ids = _collect_drift_report_ids(turn)
    cwd_path = Path(cwd).resolve() if cwd and Path(cwd).exists() else (Path(cwd) if cwd else None)
    repo_root = _find_managed_root(cwd)
    step = 0
    last_spec_edit = -1.0
    last_spec_check = -1.0
    last_living_spec_edit = -1.0
    last_code_edit = -1.0
    last_merge_write = -1.0
    last_archive_mv = -1.0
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

    def _record_path_edit(raw_p: str, at_step: float, active_cwd: Path | None) -> bool:
        """Record a single edited path at `at_step`; returns True if path was a spec/living-spec file."""
        nonlocal last_spec_edit, last_living_spec_edit, last_code_edit, last_sync_edit, edited_delta_spec
        norm_p = raw_p.strip("<>'\"").replace("\\", "/")
        if not norm_p:
            return False
        rel_p = _norm_rel_path(norm_p, repo_root, active_cwd)
        if ".harness/emergency" in norm_p:
            agent_emergencies.add(rel_p or norm_p.lstrip("./"))
        if repo_root is not None:
            if not rel_p:
                return False  # out-of-repo scratch file (e.g. /var/folders/..., /tmp/...)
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
        if _is_living_spec_path(norm_p, repo_root, active_cwd):
            last_living_spec_edit = max(last_living_spec_edit, at_step)
            return True
        if _is_high_signal_sync_path(rel_p):
            edited_signal_files.add(rel_p)
            last_sync_edit = max(last_sync_edit, at_step)
        if _is_prod_source_path(rel_p):
            edited_prod_files.add(rel_p)
            last_sync_edit = max(last_sync_edit, at_step)
        if not rel_p.lower().endswith(DOC_SUFFIXES):
            last_code_edit = max(last_code_edit, at_step)
            edited_code_paths.add(rel_p)
        return False

    def inspect_cmd(cmd: str, failed: bool, call_id: str | None = None) -> None:
        nonlocal last_spec_edit, last_spec_check, last_living_spec_edit, last_code_edit
        nonlocal last_merge_write, last_archive_mv, last_audit, last_index_check
        nonlocal last_spec_drift, last_sync_edit, edited_delta_spec
        allow_drift_only = failed and bool(call_id and call_id in drift_ok_ids)
        if failed and not allow_drift_only:
            return
        cur_cwd = cwd_path
        loop_vars: dict[str, list[str]] = {}

        # Index interpreter heredoc bodies so they are recorded at their exact segment step
        heredoc_bodies: list[str] = []

        def _replace_heredoc(hm: re.Match) -> str:
            line_start = cmd.rfind("\n", 0, hm.start()) + 1
            opener = cmd[line_start : hm.start()]
            if HEREDOC_INTERPRETER_RE.match(opener):
                idx_h = len(heredoc_bodies)
                heredoc_bodies.append(hm.group(4))
                return f" <<HEREDOC_{idx_h} {hm.group(3)} "
            return f" <<HEREDOC {hm.group(3)} "

        marked = HEREDOC_RE.sub(_replace_heredoc, cmd)
        for seg_idx, seg in enumerate(split_segments(marked)):
            seg_step = step + seg_idx * 0.001
            # Record any interpreter heredoc literal writes attached to this exact segment
            if not failed:
                for hm_idx in re.findall(r"<<HEREDOC_(\d+)", seg):
                    body = heredoc_bodies[int(hm_idx)]
                    for pat in SCRIPT_LITERAL_WRITE_PATTERNS:
                        for pm in pat.finditer(body):
                            _record_path_edit(pm.group(1), seg_step, cur_cwd)
            # Track `for var in items...` for subsequent `do ... "$var"` segment
            m_for = re.match(r"^\s*for\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\s+(.+)$", seg)
            if m_for:
                try:
                    loop_vars[m_for.group(1)] = shlex.split(m_for.group(2))
                except ValueError:
                    loop_vars[m_for.group(1)] = m_for.group(2).split()
                continue

            try:
                raw_toks = shlex.split(seg)
            except ValueError:
                raw_toks = seg.split()
            stripped_toks = _strip_shell_wrappers_and_keywords(raw_toks)
            prog = Path(stripped_toks[0]).name if stripped_toks else ""

            if prog == "cd" and len(stripped_toks) >= 2:
                target_dir = stripped_toks[1]
                base = cur_cwd if cur_cwd is not None else repo_root
                if base is not None:
                    nd = Path(target_dir)
                    cur_cwd = (nd if nd.is_absolute() else (base / nd)).resolve()
                continue

            # Mid-implementation `spec_check.py drift` (exit 1 with clean `## Drift Report`) only updates drift timestamp
            if allow_drift_only:
                if prog not in NON_EXEC_SPEC_PROGS and SPEC_DRIFT_CMD_RE.search(seg):
                    last_spec_drift = max(last_spec_drift, seg_step)
                continue

            kind = _archive_segment_kind(seg)
            if kind == "mv":
                last_archive_mv = max(last_archive_mv, seg_step)
                continue
            if kind == "mkdir":
                continue

            is_spec_tool_seg = False
            if prog not in NON_EXEC_SPEC_PROGS:
                if SPEC_MERGE_WRITE_RE.search(seg):
                    last_merge_write = max(last_merge_write, seg_step)
                    is_spec_tool_seg = True
                if SPEC_CHECK_CMD_RE.search(seg):
                    last_spec_check = max(last_spec_check, seg_step)
                    is_spec_tool_seg = True
                if SPEC_DRIFT_CMD_RE.search(seg):
                    last_spec_drift = max(last_spec_drift, seg_step)
                    is_spec_tool_seg = True
                if SPEC_AUDIT_CMD_RE.search(seg):
                    last_audit = max(last_audit, seg_step)
                    is_spec_tool_seg = True
                if CHECK_INDEXES_CMD_RE.search(seg):
                    last_index_check = max(last_index_check, seg_step)
                    is_spec_tool_seg = True
            if is_spec_tool_seg:
                continue

            seg_clean = re.sub(r"<<HEREDOC(?:_\d+)?", "", seg)
            if _segment_writes(seg_clean):
                write_targets = _shell_write_target_paths(seg_clean, cwd_path=cur_cwd, loop_vars=loop_vars)
                matched_spec = False
                for raw_t in write_targets:
                    if _record_path_edit(raw_t, seg_step, cur_cwd):
                        matched_spec = True
                if not matched_spec:
                    last_code_edit = max(last_code_edit, seg_step)

    def record(name: str, args: object, call_id: str | None = None) -> None:
        if name == "exec":
            for sub_name, sub_args in _extract_codex_exec_calls(args):
                record(sub_name, sub_args, call_id)
            return
        failed = bool(call_id and call_id in failed_ids)
        parsed = _parse_args(args)
        if _is_edit_tool(name, parsed):
            if not failed:
                paths = _extract_edited_paths(name, parsed)
                for p in paths:
                    _record_path_edit(p, step, cwd_path)
            if _is_mcp_apply_edits(name) and isinstance(parsed, dict):
                vcmd = parsed.get("verify")
                if isinstance(vcmd, str) and vcmd.strip():
                    inspect_cmd(vcmd, failed, call_id=call_id)
        elif _is_mcp_run_checks(name) and isinstance(parsed, dict):
            raw_cmds = parsed.get("commands")
            if isinstance(raw_cmds, str):
                try:
                    raw_cmds = json.loads(raw_cmds)
                except json.JSONDecodeError:
                    raw_cmds = []
            for item in raw_cmds or []:
                cstr = item.get("command") if isinstance(item, dict) else (item if isinstance(item, str) else "")
                if cstr:
                    inspect_cmd(cstr, failed, call_id=call_id)
        elif name in RUN_TOOLS:
            cmd = _command_of(parsed)
            if cmd:
                inspect_cmd(cmd, failed, call_id=call_id)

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

    text = final_text if final_text is not None else transcript_text
    if not claims_success(text):
        return None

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
        if last_audit < 0:
            return ARCHIVE_AUDIT_REASON
        if _has_spec_index(repo_root) and last_index_check < 0:
            return ARCHIVE_AUDIT_REASON

    # [DEC-04]: High-SNR Vibe Spec sync Stop gate (single-file pure implementation bugfix stays 0-false-positive)
    if repo_root is not None and not edited_delta_spec and last_spec_drift < last_sync_edit:
        high_signal = (len(edited_prod_files) >= 2) or (
            bool(edited_prod_files)
            and bool(edited_signal_files)
            and len(edited_prod_files | edited_signal_files) >= 2
        )
        if high_signal and not (SPEC_SYNC_EXEMPT_RE.search(text) or REQ_ID_RE.search(text)):
            if _has_active_spec_bearing_change(repo_root, agent_emergencies):
                return SPEC_SYNC_REASON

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
                ah_reason = active_harness_block_reason(entries, cwd=cwd)
                sb = should_block(entries)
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
        ah_reason = active_harness_block_reason(entries, final, cwd=cwd)
        sb = should_block(entries, final)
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
