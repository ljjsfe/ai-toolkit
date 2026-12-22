#!/usr/bin/env python3
"""PreToolUse physical guard hook for Claude Code, Codex, and Antigravity (agy).

Split-mode architecture:
  - Rule 1 (ALWAYS enforced): blocks `git add -A/--all`, `git commit -a/--all`,
    force-push to `main`/`master` (including `HEAD` on main/master and `+refspec`),
    and direct writes/deletes to `.env*` (except safe templates) or private keys.
  - Rules 2 & 3 (Active Harness Tier 0 / Tier 1 in spec-managed repos):
    Controlled by `TOOLKIT_GUARD_MODE` (default: `enforce`; set `TOOLKIT_GUARD_MODE=warn`
    for observation-only warnings logged to stderr and `TOOLKIT_GUARD_LOG`).
      * Tier 0 counting uses `git status --porcelain` minus session baseline dirty files
        (plus current-turn uncommitted edits), avoiding full-transcript replay and
        handling Codex Code Mode (`exec`), partial commits, and `/tmp` scripts cleanly.
      * Tier 1 enforces deterministic same-turn proposal/change creation locks,
        `spec_check.py validate --require-signoff`, and File Plan scope without
        brittle natural-language sentiment regexes.

Fails open on malformed stdin or unexpected errors.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

EDIT_TOOLS = frozenset({
    "Edit", "MultiEdit", "Write", "NotebookEdit",
    "edit_file", "write_file",
    "apply_patch",
})
EXEC_TOOLS = frozenset({
    "Bash", "run_command", "exec_command", "shell", "shell_command", "unified_exec",
})
MCP_APPLY_EDITS_RE = re.compile(r"(?:^|[_-])(?:fast_)?apply_edits$")
MCP_RUN_CHECKS_RE = re.compile(r"(?:^|[_-])(?:fast_)?run_checks$")
PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(?:(Add|Update|Delete)\s+File|(Move)\s+to):\s+(.+?)\s*$", re.M)
UNCHECKED_DEC_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[[^xX\]]\]\s*.*\[DEC-[A-Z0-9-]+\]", re.M)
CHECKED_DEC_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[[xX]\]\s*.*\[DEC-[A-Z0-9-]+\]", re.M)
UNCHECKED_BOX_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[[^xX\]]\]\s*(.*)$")

INJECTED_PREFIXES = (
    "<task-notification", "<system-reminder", "<local-command", "<command-",
    "<SYSTEM_MESSAGE>", "<environment_context", "<permissions", "<collaboration_mode",
    "<hook_prompt", "<INSTRUCTIONS>", "# AGENTS.md instructions",
    "Caveat:", "[Request interrupted",
)
INJECTED_BLOCK_RE = re.compile(
    r"<(?:INSTRUCTIONS|environment_context|hook_prompt\b[^>]*|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*?"
    r"</(?:INSTRUCTIONS|environment_context|hook_prompt|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>",
    re.S,
)
HOOK_DENY_OUTPUT_RE = re.compile(r'"permissionDecision"\s*:\s*"deny"|"decision"\s*:\s*"deny"', re.I)
FAILED_OUTPUT_RE = re.compile(
    r"(?:^|\n)\s*(?:Exit code|Command exited with code|Process exited with code|VERIFY FAIL \(exit)\s*:?\s*[1-9]\d*|"
    r'"exit_code"\s*:\s*[1-9]\d*|exec_command failed:|'
    r'"permissionDecision"\s*:\s*"deny"|"decision"\s*:\s*"deny"|'
    r"apply_patch verification failed|Failed to (?:read file|find expected lines)",
    re.I,
)
PROTECTED_BRANCH_TARGETS = frozenset({"main", "master", "refs/heads/main", "refs/heads/master"})

SECRET_BASENAME_RE = re.compile(
    r"^(?:\.env(?:\..+)?|id_rsa(?:\.pub)?|id_ed25519(?:\.pub)?|.*\.pem|.*\.key|.*\.p12|.*\.pfx)$",
    re.I,
)
SAFE_ENV_BASENAME_RE = re.compile(r"^\.env\.(?:example|sample|template|dist|schema)$", re.I)

NON_PROD_PREFIXES = (
    "specs/", "openspec/", "changes/", "docs/", ".harness/", "tests/", "test/", "__tests__/",
    "build/", "dist/", "out/", "target/", ".cache/", "coverage/",
)
TEST_DIR_SEG_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|androidTest|unitTests?|integrationTests?|e2e)/",
    re.I,
)
COMPANION_CONFIG_BASENAMES = frozenset({
    "pyproject.toml", "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
    "bun.lock", "bun.lockb", "poetry.lock", "uv.lock", "cargo.toml", "cargo.lock",
    "go.mod", "go.sum", "gemfile", "gemfile.lock", "requirements.txt", "requirements-dev.txt",
    "setup.cfg", "setup.py", "tsconfig.json", "makefile", ".gitignore", ".editorconfig",
    ".prettierrc", ".eslintrc", "ruff.toml", "pytest.ini", "tox.ini", "license", "changelog",
    "credits.md", "readme", "conftest.py",
})
DOC_SUFFIXES = (".md", ".mdx", ".rst", ".adoc", ".diff", ".patch", ".log", ".out", ".err", ".csv", ".tsv", ".stamp")
CAPTURE_SUFFIXES = (".log", ".out", ".err")
SCRATCH_TARGET_RE = re.compile(r"^(?:/dev/|/tmp/|/private/tmp/|/var/folders/|\$TMPDIR(?:/|$)|\$\{TMPDIR\}(?:/|$))")
CONTENT_WRITERS_RE = re.compile(r"^\s*(?:echo|printf|cat|tee)\b")
TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:test_[^/]+|[^/]+_test\.[^/]+|[^/]+\.(?:test|spec)\.[^/]+|[A-Za-z0-9_]+(?:Test|Tests|IT|Spec)\.[^/]+)$",
)
STRUCTURAL_BOUNDARY_RE = re.compile(
    r"(?:^|/)migrations/|\.sql$|(?:^|/)schema\.[^/]+$|\.tf(?:vars)?$|(?:^|/)Dockerfile[^/]*$|(?:^|/)\.github/workflows/",
    re.I,
)
CHANGE_PROPOSAL_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)/proposal\.md$")
CHANGE_ANY_ARTIFACT_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)(?:/|$)")
CHANGE_NON_LOCKING_ARTIFACT_RE = re.compile(
    r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)/(?:handoff\.md$|learnings\.md$|design\.md$|workers(?:/|$))"
)
CHANGE_META_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)/\.openspec\.yaml$")
CHANGE_DELTA_SPEC_RE = re.compile(r"^(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)/specs/(.+)/spec\.md$")
CHANGE_DELTA_SPECS_DIR_RE = re.compile(r"^(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)/specs(?:/(.+))?$")
LIVING_SPEC_PATH_RE = re.compile(r"^(?:openspec/)?specs/(?!changes(?:/|$)).+/spec\.md$")
LIVING_SPEC_DIR_RE = re.compile(r"^(?:openspec/)?specs(?:/(?!changes(?:/|$)).+)?$")
EMERGENCY_FILE_RE = re.compile(r"(?:^|/)\.harness/emergency(?:/|$)")
FORBIDDEN_META_KEY_LINE_RE = re.compile(r"^\s*(?:legacy_unscoped|max_deltas)\s*:", re.I)
FORBIDDEN_META_SHELL_RE = re.compile(r"\b(?:legacy_unscoped|max_deltas)\b", re.I)
REQ_HDR_RE = re.compile(r"^\s*###\s+Requirement\s*:", re.M)

_FP_PATH_CHARS = r"\w./@()+\[\]$-"
FILE_OP_PREFIX_RE = re.compile(
    rf"(?:\*\*|`)?\[(Create|Modify|Delete)\](?:\*\*|`)?\s*(?::|—|–|-|\|)?\s*`?([{_FP_PATH_CHARS}]+)`?",
    re.I,
)
FILE_OP_SUFFIX_RE = re.compile(
    rf"`?([{_FP_PATH_CHARS}]+)`?\s*(?::|—|–|-|\|)?\s*(?:\*\*|`)?\[(Create|Modify|Delete)\](?:\*\*|`)?",
    re.I,
)
_EXTENSIONLESS_FILES = frozenset({
    "dockerfile", "makefile", "gemfile", "rakefile", "procfile",
    "justfile", "brewfile", "vagrantfile", "caddyfile", "containerfile",
    "license", "readme", "changelog",
})

INTERPRETER_PROGS_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)*)?|node|perl|ruby|php|osascript)$")
HEREDOC_INTERPRETER_RE = re.compile(
    r"^\s*(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*)(?:(?:sudo|env|command|nohup|time|nice)\s+)*"
    r"(?:python(?:\d+(?:\.\d+)*)?|node|bash|sh|zsh|perl|ruby|php|osascript)\b"
)
HEREDOC_RE = re.compile(
    r"<<-?\s*(['\"]?)([A-Za-z0-9_-]+)\1([^\n]*)\n(.*?(?:\n|^))[ \t]*\2[ \t]*(?=\n|$)",
    re.S,
)
REDIRECT_RE = re.compile(r"""(?<![2>=-])>>?\s*(?!&)(?:"([^"]+)"|'([^']+)'|([^\s|&;<>'"\)]+))""")
INPUT_REDIRECT_RE = re.compile(r"""(?<![<])<\s*(?![<&])(?:"([^"]+)"|'([^']+)'|([^\s|&;<>'"\)]+))""")

# Strict inline-script write detection (invoked ONLY on interpreter -c/-e/heredoc segments)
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

RECEIPT_TTL_SECONDS = 24 * 3600
EMERGENCY_MAX_TTL_SECONDS = 24 * 3600 + 60
TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024  # 4 MB tail window keeps 485 MB logs <30ms & <15 MB RSS


# ---- shell parsing helpers -----------------------------------------------------------------

def _split_segments(cmd: str) -> list[str]:
    """Split a shell command on unquoted ;, |, ||, && and newlines (respecting quotes/escapes)."""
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
            while i < len(cmd) and cmd[i] != "\n":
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


def _strip_quoted_text(seg: str) -> str:
    """Replace quoted string contents with spaces 1:1 (preserving exact length) so operators inside quotes are ignored."""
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


def _strip_quotes(tok: str) -> str:
    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"'):
        return tok[1:-1]
    return tok


def _shlex_tokens(seg: str) -> list[str]:
    try:
        return shlex.split(seg)
    except ValueError:
        return [_strip_quotes(t) for t in seg.split()]


def _strip_subshell_parens(seg: str) -> str:
    s = seg.strip()
    while len(s) >= 2 and s[0] in ("(", "{") and s[-1] in (")", "}"):
        s = s[1:-1].strip()
    while s.startswith(("(", "{")):
        s = s[1:].strip()
    while s.endswith((")", "}")) and s.count(")") > s.count("("):
        s = s[:-1].strip()
    return s


def _strip_env_and_sudo(tokens: list[str]) -> list[str]:
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("if", "then", "elif", "else", "do", "while", "until", "!", "done", "fi"):
            i += 1
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
            i += 1
            continue
        base = Path(tok).name
        if base in ("sudo", "env", "command", "nohup", "time", "nice", "timeout", "gtimeout", "xargs", "npx"):
            i += 1
            if base in ("sudo", "env", "nice", "timeout", "gtimeout", "xargs"):
                while i < len(tokens) and tokens[i].startswith("-"):
                    opt = tokens[i]
                    i += 1
                    if opt in ("-u", "-g", "-C", "-n", "-I", "-L", "-P", "-d", "-s", "-k", "--signal", "--kill-after") and i < len(tokens):
                        i += 1
                if base in ("timeout", "gtimeout") and i < len(tokens) and re.match(r"^\d+(?:\.\d+)?[smhd]?$", tokens[i]):
                    i += 1
            continue
        break
    return tokens[i:]


def _extract_nested_shell_scripts(tokens: list[str]) -> list[str]:
    """Extract inner commands from `sh|bash|zsh -c/-lc <script>`, `eval <script>`, and `find ... -exec <cmd> {}`."""
    if not tokens:
        return []
    prog = Path(tokens[0]).name
    rest = tokens[1:]
    scripts: list[str] = []
    if prog in ("bash", "sh", "zsh", "dash", "ksh"):
        for idx, t in enumerate(rest):
            if t.startswith("-") and not t.startswith("--") and "c" in t[1:] and idx + 1 < len(rest):
                scripts.append(rest[idx + 1])
                break
    elif prog == "eval" and rest:
        scripts.append(" ".join(rest))
    elif prog == "find":
        i = 0
        while i < len(rest):
            if rest[i] in ("-exec", "-execdir"):
                end = i + 1
                while end < len(rest) and rest[end] not in (";", "+"):
                    end += 1
                inner = rest[i + 1 : end]
                if inner:
                    scripts.append(" ".join(shlex.quote(x) for x in inner))
                i = end + 1
            else:
                i += 1
    return scripts


def _non_flag_args(tokens: list[str]) -> list[str]:
    out: list[str] = []
    after_dd = False
    for tok in tokens:
        if not after_dd and tok == "--":
            after_dd = True
            continue
        if not after_dd and tok.startswith("-") and tok != "-":
            continue
        out.append(tok)
    return out


def _git_subcommand(tokens: list[str]) -> tuple[str, list[str]] | None:
    if not tokens or Path(tokens[0]).name != "git":
        return None
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix"):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok, tokens[i + 1 :]
    return None


def _not_scratch(target: str, cwd: Path | None = None, repo_root: Path | None = None) -> bool:
    if not target:
        return False
    if repo_root is not None and not target.startswith("$"):
        p = Path(target)
        if not p.is_absolute() and cwd is not None:
            p = cwd / p
        try:
            p.resolve().relative_to(repo_root.resolve())
            return True
        except ValueError:
            pass
    return not SCRATCH_TARGET_RE.match(target)


def _is_interpreter_inline_segment(tokens: list[str]) -> bool:
    """True only when the command invokes an interpreter (python/node/perl/ruby/php) with -c/-e/-E/-r/-."""
    if not tokens:
        return False
    prog = Path(tokens[0]).name
    if not INTERPRETER_PROGS_RE.match(prog):
        return False
    for tok in tokens[1:]:
        if tok in ("-c", "-e", "-E", "-r", "-"):
            return True
        if tok.startswith("-") and not tok.startswith("--") and any(ch in tok[1:] for ch in ("c", "e", "E")):
            return True
    return False


def _extract_inline_script_targets(text: str, cwd: Path | None = None, repo_root: Path | None = None) -> list[tuple[str, str]]:
    """Extract write targets from an interpreter inline script or heredoc body."""
    if not SCRIPT_WRITE_RE.search(text):
        return []
    out: list[tuple[str, str]] = []
    saw_literal = False
    for pat in SCRIPT_LITERAL_WRITE_PATTERNS:
        for m in pat.finditer(text):
            raw_p = m.group(1)
            if raw_p:
                saw_literal = True
                if _not_scratch(raw_p, cwd=cwd, repo_root=repo_root):
                    out.append(("update", raw_p))
    if DYNAMIC_SCRIPT_WRITE_RE.search(text) or not saw_literal:
        out.append(("update", "<inline-script-write>"))
    return out


def _targets_from_patch_file(path_str: str, cwd: Path | None) -> list[str]:
    p = Path(path_str)
    if not p.is_absolute() and cwd is not None:
        p = cwd / p
    try:
        if not p.is_file() or p.stat().st_size > 2_000_000:
            return []
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    targets: list[str] = []
    last_minus = ""
    for ln in text.splitlines():
        if ln.startswith("--- "):
            raw_m = ln[4:].strip().split("\t", 1)[0].strip()
            if raw_m.startswith(("a/", "b/")):
                raw_m = raw_m[2:]
            last_minus = raw_m if raw_m != "/dev/null" else ""
            continue
        if ln.startswith("+++ "):
            raw = ln[4:].strip().split("\t", 1)[0].strip()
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


def _extract_shell_write_targets(
    cmd: str, cwd: Path | None = None, repo_root: Path | None = None, _depth: int = 0
) -> list[tuple[str, str]]:
    """Extract (mode, target) pairs from shell redirects, file commands, wrappers, and interpreter inline writes."""
    if _depth > 3:
        return []
    out: list[tuple[str, str]] = []
    interpreter_heredoc_bodies: list[str] = []
    for m in HEREDOC_RE.finditer(cmd):
        line_start = cmd.rfind("\n", 0, m.start()) + 1
        opener_line = cmd[line_start : m.start()]
        if HEREDOC_INTERPRETER_RE.match(opener_line):
            interpreter_heredoc_bodies.append(m.group(4))
    cleaned_cmd = HEREDOC_RE.sub(lambda m: f" {m.group(3)} ", cmd)

    for raw_seg in _split_segments(cleaned_cmd):
        seg = _strip_subshell_parens(raw_seg)
        if not seg:
            continue
        unquoted = _strip_quoted_text(seg)
        # 1. Redirections (> / >>)
        for m in REDIRECT_RE.finditer(seg):
            if m.start() < len(unquoted) and unquoted[m.start()] == " ":
                continue
            target = m.group(1) or m.group(2) or m.group(3) or ""
            if not _not_scratch(target, cwd=cwd, repo_root=repo_root):
                continue
            if target.lower().endswith(CAPTURE_SUFFIXES) and not CONTENT_WRITERS_RE.match(seg):
                continue
            out.append(("update", target))

        input_redirs: list[str] = []
        for m_in in INPUT_REDIRECT_RE.finditer(seg):
            if m_in.start() < len(unquoted) and unquoted[m_in.start()] == " ":
                continue
            in_t = m_in.group(1) or m_in.group(2) or m_in.group(3) or ""
            if in_t:
                input_redirs.append(in_t)

        # Strip unquoted redirections before tokenizing command arguments
        seg_no_redir = seg
        for m in reversed(list(REDIRECT_RE.finditer(seg))):
            if m.start() < len(unquoted) and unquoted[m.start()] == " ":
                continue
            seg_no_redir = seg_no_redir[: m.start()] + " " + seg_no_redir[m.end() :]
        uq2 = _strip_quoted_text(seg_no_redir)
        for m_in in reversed(list(INPUT_REDIRECT_RE.finditer(seg_no_redir))):
            if m_in.start() < len(uq2) and uq2[m_in.start()] == " ":
                continue
            seg_no_redir = seg_no_redir[: m_in.start()] + " " + seg_no_redir[m_in.end() :]

        tokens = _strip_env_and_sudo(_shlex_tokens(seg_no_redir))
        for nested in _extract_nested_shell_scripts(tokens):
            out.extend(_extract_shell_write_targets(nested, cwd=cwd, repo_root=repo_root, _depth=_depth + 1))

        if tokens:
            prog = Path(tokens[0]).name
            rest = tokens[1:]
            def _keep(t: str) -> bool:
                return _not_scratch(t, cwd=cwd, repo_root=repo_root)
            if prog == "tee":
                for t in _non_flag_args(rest):
                    if t != "-" and _keep(t) and not t.lower().endswith(CAPTURE_SUFFIXES):
                        out.append(("update", t))
            elif prog in ("rm", "unlink", "truncate"):
                for t in _non_flag_args(rest):
                    if _keep(t):
                        out.append(("delete", t))
            elif prog == "touch":
                for t in _non_flag_args(rest):
                    if _keep(t):
                        out.append(("create", t))
            elif prog in ("cp", "mv", "ln", "install", "rsync"):
                pos = _non_flag_args(rest)
                if len(pos) >= 2:
                    if prog == "mv":
                        for src in pos[:-1]:
                            if _keep(src):
                                out.append(("delete", src))
                    if _keep(pos[-1]):
                        out.append(("update", pos[-1]))
            elif prog == "curl":
                for idx_t, t in enumerate(rest):
                    if t in ("-o", "--output") and idx_t + 1 < len(rest):
                        dest = rest[idx_t + 1]
                        if dest != "-" and _keep(dest):
                            out.append(("update", dest))
                    elif t.startswith("--output="):
                        dest = t.split("=", 1)[1]
                        if dest and dest != "-" and _keep(dest):
                            out.append(("update", dest))
            elif prog == "wget":
                for idx_t, t in enumerate(rest):
                    if t in ("-O", "--output-document") and idx_t + 1 < len(rest):
                        dest = rest[idx_t + 1]
                        if dest != "-" and _keep(dest):
                            out.append(("update", dest))
                    elif t.startswith("--output-document="):
                        dest = t.split("=", 1)[1]
                        if dest and dest != "-" and _keep(dest):
                            out.append(("update", dest))
            elif prog == "dd":
                for t in rest:
                    if t.startswith("of=") and len(t) > 3 and _keep(t[3:]):
                        out.append(("update", t[3:]))
            elif prog == "patch":
                patch_inputs = list(input_redirs)
                pos_files: list[str] = []
                skip_next = False
                for idx_t, t in enumerate(rest):
                    if skip_next:
                        skip_next = False
                        continue
                    if t in ("-i", "--input") and idx_t + 1 < len(rest):
                        patch_inputs.append(rest[idx_t + 1])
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
                extracted: list[str] = []
                for p_in in patch_inputs:
                    extracted.extend(_targets_from_patch_file(p_in, cwd))
                if pos_files:
                    for t in pos_files[:1]:
                        if _keep(t):
                            out.append(("update", t))
                elif extracted:
                    for t in extracted:
                        if _keep(t):
                            out.append(("update", t))
                else:
                    out.append(("update", "<inline-script-write>"))
            elif prog in ("perl", "ruby"):
                has_inplace = any(t.startswith("-") and not t.startswith("--") and "i" in t[1:] for t in rest)
                if has_inplace:
                    files: list[str] = []
                    skip_next, saw_expr = False, False
                    for t in rest:
                        if skip_next:
                            skip_next = False
                            continue
                        if t in ("-e", "-E", "-I", "-M", "-m", "-r"):
                            saw_expr = saw_expr or t in ("-e", "-E")
                            skip_next = True
                            continue
                        if not t.startswith("-"):
                            files.append(t)
                    targets = files if saw_expr else files[1:]
                    if not targets or any("{}" in t for t in targets):
                        out.append(("update", "<inline-script-write>"))
                    else:
                        for t in targets:
                            if _keep(t):
                                out.append(("update", t))
            elif prog in ("awk", "gawk"):
                has_inplace = any(t == "-iinplace" for t in rest) or any(
                    t == "-i" and idx + 1 < len(rest) and rest[idx + 1] == "inplace" for idx, t in enumerate(rest)
                )
                if has_inplace:
                    files, skip_next, saw_f = [], False, False
                    for t in rest:
                        if skip_next:
                            skip_next = False
                            continue
                        if t in ("-i", "-F", "-v", "-f"):
                            saw_f = saw_f or t == "-f"
                            skip_next = True
                            continue
                        if not t.startswith("-"):
                            files.append(t)
                    targets = files if saw_f else files[1:]
                    if not targets or any("{}" in t for t in targets):
                        out.append(("update", "<inline-script-write>"))
                    else:
                        for t in targets:
                            if _keep(t):
                                out.append(("update", t))
            elif prog in ("ruff", "eslint", "prettier", "gofmt", "black", "isort"):
                has_write = (
                    prog in ("black", "isort") and not any(t in ("--check", "--diff") for t in rest)
                ) or any(t in ("--fix", "--unsafe-fixes", "--write", "-w") for t in rest)
                if has_write:
                    pos = [t for t in _non_flag_args(rest) if t not in ("check", "format")]
                    if pos:
                        for t in pos:
                            if _keep(t):
                                out.append(("update", t))
                    else:
                        out.append(("update", "<inline-script-write>"))
            elif prog == "sed":
                has_inplace = any(
                    t == "--in-place" or t.startswith("--in-place=")
                    or (t.startswith("-") and not t.startswith("--") and "i" in t[1:])
                    for t in rest
                )
                if has_inplace:
                    files, skip_next, saw_expr = [], False, False
                    for idx, t in enumerate(rest):
                        if skip_next:
                            skip_next = False
                            continue
                        if t in ("-e", "-f"):
                            saw_expr = True
                            skip_next = True
                            continue
                        if t == "-i":
                            if idx + 1 < len(rest) and (rest[idx + 1] == "" or rest[idx + 1].startswith(".")):
                                skip_next = True
                            continue
                        if not t.startswith("-"):
                            files.append(t)
                    targets = files if saw_expr else files[1:]
                    if not targets or any("{}" in t for t in targets):
                        out.append(("update", "<inline-script-write>"))
                    else:
                        for t in targets:
                            if _keep(t):
                                out.append(("update", t))
            elif prog == "git":
                sub = _git_subcommand(tokens)
                if sub:
                    sub_name, sub_args = sub
                    if sub_name == "rm":
                        for t in _non_flag_args(sub_args):
                            if _keep(t):
                                out.append(("delete", t))
                    elif sub_name == "mv":
                        pos = _non_flag_args(sub_args)
                        if len(pos) >= 2:
                            for src in pos[:-1]:
                                if _keep(src):
                                    out.append(("delete", src))
                            if _keep(pos[-1]):
                                out.append(("update", pos[-1]))
                    elif sub_name == "apply":
                        patch_targets: list[str] = []
                        for p_in in (*_non_flag_args(sub_args), *input_redirs):
                            patch_targets.extend(_targets_from_patch_file(p_in, cwd))
                        if patch_targets:
                            for t in patch_targets:
                                if _keep(t):
                                    out.append(("update", t))
                        else:
                            out.append(("update", "<inline-script-write>"))
                    elif sub_name == "checkout" and "--" in sub_args:
                        dd = sub_args.index("--")
                        for t in sub_args[dd + 1 :]:
                            if _keep(t):
                                out.append(("update", t))
                    elif sub_name == "restore":
                        for t in _non_flag_args(sub_args):
                            if _keep(t):
                                out.append(("update", t))

            # 3. Inline script writes ONLY for actual interpreter inline invocations (never grep/pytest/git commit -m)
            if _is_interpreter_inline_segment(tokens):
                out.extend(_extract_inline_script_targets(seg, cwd=cwd, repo_root=repo_root))

    # 4. Inline script writes inside interpreter heredoc bodies
    for body in interpreter_heredoc_bodies:
        out.extend(_extract_inline_script_targets(body, cwd=cwd, repo_root=repo_root))

    # Any non-TMPDIR shell variable expansion (e.g. `"$f"` in a `for` loop) is an unbounded dynamic write.
    normalized_out: list[tuple[str, str]] = []
    for m_op, tgt in out:
        if "$" in tgt and not SCRATCH_TARGET_RE.match(tgt):
            normalized_out.append((m_op, "<inline-script-write>"))
        else:
            normalized_out.append((m_op, tgt))
    return normalized_out


def _is_force_push_to_protected(cmd: str, repo_root: Path) -> bool:
    """Return True when `git push` force-pushes, deletes, or mirrors main/master (including combined -fu / HEAD)."""
    marked = HEREDOC_RE.sub(lambda m: f" {m.group(3)} ", cmd)
    for raw_seg in _split_segments(marked):
        seg = _strip_subshell_parens(raw_seg)
        tokens = _strip_env_and_sudo(_shlex_tokens(seg))
        sub = _git_subcommand(tokens)
        if not sub or sub[0] != "push":
            continue
        rest = sub[1]
        if any(t == "--mirror" for t in rest):
            return True
        is_force_flag = any(
            t in ("--force", "--force-with-lease") or t.startswith("--force-with-lease=")
            or _short_opt_has_flag(t, "f")
            for t in rest
        )
        is_delete_flag = any(t == "--delete" or _short_opt_has_flag(t, "d") for t in rest)
        pos: list[str] = []
        skip_next = False
        for t in rest:
            if skip_next:
                skip_next = False
                continue
            if t in ("-o", "--push-option", "--receive-pack", "--exec", "--repo"):
                skip_next = True
                continue
            if not t.startswith("-"):
                pos.append(t)
        refspecs = pos[1:] if len(pos) >= 2 else []
        if not refspecs:
            if is_force_flag and _git_current_branch(repo_root) in ("main", "master"):
                return True
            continue
        for spec in refspecs:
            dest = spec.lstrip("+").split(":", 1)[-1]
            is_del_ref = is_delete_flag or spec.startswith(":")
            forced_or_del = is_force_flag or spec.startswith("+") or is_del_ref
            if not forced_or_del:
                continue
            if dest in PROTECTED_BRANCH_TARGETS:
                return True
            if dest == "HEAD" and _git_current_branch(repo_root) in ("main", "master"):
                return True
    return False


# ---- host payload & tool call parsing ------------------------------------------------------

def _is_antigravity(payload: dict) -> bool:
    return any(k in payload for k in ("toolCall", "hookEventName", "transcriptPath", "conversationId"))


def _is_claude_code(payload: dict) -> bool:
    if _is_antigravity(payload):
        return False
    if "turn_id" in payload:
        return False
    tuid = str(payload.get("tool_use_id") or "")
    return tuid.startswith("toolu_") or isinstance(payload.get("transcript_path"), str)


def _allow(is_agy: bool) -> dict:
    return {"decision": "allow"} if is_agy else {}


def _deny(is_agy: bool, reason: str, *, hard: bool = False, is_claude: bool = False) -> dict:
    """Enforce by default (and always when `hard=True`); warn visibly when `TOOLKIT_GUARD_MODE=warn`."""
    raw_mode = os.environ.get("TOOLKIT_GUARD_MODE", "enforce").strip().lower()
    effective_mode = "warn" if (not hard and raw_mode == "warn") else "enforce"
    log_path = os.environ.get("TOOLKIT_GUARD_LOG", "").strip()
    if not log_path and effective_mode == "warn":
        log_path = str(Path.home() / ".cache" / "ai-toolkit" / "guard-warn.log")
    if log_path:
        try:
            lp = Path(log_path)
            lp.parent.mkdir(parents=True, exist_ok=True)
            with lp.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": int(time.time()), "mode": effective_mode, "hard": hard, "reason": reason}) + "\n")
        except OSError:
            pass
    if effective_mode != "enforce":
        print(f"[guard_check warn] {reason}", file=sys.stderr)
        if not is_agy:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "additionalContext": f"[guard_check warn] {reason}",
                }
            }
        return _allow(is_agy)
    if is_agy:
        return {"decision": "deny", "reason": reason}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _unwrap_json_scalar(v: object) -> object:
    """Unwrap AGY compact transcript.jsonl double-JSON-encoded values."""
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
    return v if isinstance(v, bool) else (isinstance(v, str) and v.strip().lower() == "true")


def _is_mcp_apply_edits(name: str) -> bool:
    return bool(MCP_APPLY_EDITS_RE.search(name))


def _is_mcp_run_checks(name: str) -> bool:
    return bool(MCP_RUN_CHECKS_RE.search(name))


def _extract_balanced_arg(text: str, start_idx: int) -> str | None:
    """Extract a balanced {...} or string literal starting at start_idx."""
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
    """Parse Codex 0.177.4 Code Mode `custom_tool_call name='exec'` JS calls (including backticks & write_stdin)."""
    if not isinstance(raw_code, str) or "tools." not in raw_code:
        return []
    calls: list[tuple[str, object]] = []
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
    return calls


def _command_of(args: object) -> str | None:
    parsed = _parse_args(args)
    if isinstance(parsed, str):
        return parsed.strip() or None
    if not isinstance(parsed, dict):
        return None
    for key in ("command", "CommandLine", "cmd"):
        v = parsed.get(key)
        if isinstance(v, list):
            if len(v) >= 3 and str(v[0]).rsplit("/", 1)[-1] in ("bash", "sh", "zsh") and str(v[1]).startswith("-") and "c" in str(v[1]):
                v = str(v[-1])
            else:
                v = " ".join(str(x) for x in v)
        if isinstance(v, str) and v.strip():
            return v
    return None


def _extract_shell_commands(name: str, args: object) -> list[str]:
    if name == "exec":
        cmds: list[str] = []
        for sub_name, sub_args in _extract_codex_exec_calls(args):
            cmds.extend(_extract_shell_commands(sub_name, sub_args))
        return cmds
    parsed = _parse_args(args)
    if name in EXEC_TOOLS:
        cmd = _command_of(parsed)
        return [cmd] if cmd else []
    if _is_mcp_run_checks(name) and isinstance(parsed, dict):
        raw_cmds = parsed.get("commands")
        if isinstance(raw_cmds, str):
            try:
                raw_cmds = json.loads(raw_cmds)
            except json.JSONDecodeError:
                raw_cmds = []
        return [
            cstr
            for item in (raw_cmds or [])
            for cstr in [item.get("command") if isinstance(item, dict) else (item if isinstance(item, str) else "")]
            if isinstance(cstr, str) and cstr.strip()
        ]
    if _is_mcp_apply_edits(name) and isinstance(parsed, dict) and not _is_truthy_flag(parsed.get("dryRun")):
        vcmd = parsed.get("verify")
        if isinstance(vcmd, str) and vcmd.strip():
            return [vcmd]
    return []


def _patch_text_of(parsed: object) -> str:
    if isinstance(parsed, str):
        return parsed
    if isinstance(parsed, dict):
        v = parsed.get("input") or parsed.get("patch") or parsed.get("command") or parsed.get("cmd") or ""
        return v if isinstance(v, str) else ""
    return ""


def _extract_edit_targets(
    name: str, args: object, cwd: Path | None = None, repo_root: Path | None = None
) -> list[tuple[str, str]]:
    if name == "exec":
        out: list[tuple[str, str]] = []
        for sub_name, sub_args in _extract_codex_exec_calls(args):
            out.extend(_extract_edit_targets(sub_name, sub_args, cwd=cwd, repo_root=repo_root))
        return out
    parsed = _parse_args(args)
    if _is_mcp_apply_edits(name):
        if not isinstance(parsed, dict) or _is_truthy_flag(parsed.get("dryRun")):
            return []
        out = []
        raw_edits = parsed.get("edits")
        if isinstance(raw_edits, str):
            try:
                raw_edits = json.loads(raw_edits)
            except json.JSONDecodeError:
                raw_edits = []
        for item in raw_edits or []:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                mode = "create" if "create" in item and item.get("create") is not None else "update"
                out.append((mode, item["path"]))
        vcmd = parsed.get("verify")
        if isinstance(vcmd, str) and vcmd.strip():
            out.extend(_extract_shell_write_targets(vcmd, cwd=cwd, repo_root=repo_root))
        return out
    if _is_mcp_run_checks(name):
        out = []
        for cmd in _extract_shell_commands(name, parsed):
            out.extend(_extract_shell_write_targets(cmd, cwd=cwd, repo_root=repo_root))
        return out
    if name == "apply_patch":
        patch_text = _patch_text_of(parsed)
        return [
            ({"Add": "create", "Update": "update", "Delete": "delete", "Move": "create"}.get(op1 or op2, "update"), path.strip())
            for op1, op2, path in PATCH_FILE_RE.findall(patch_text)
        ]
    if name in EDIT_TOOLS and isinstance(parsed, dict):
        if parsed.get("ArtifactMetadata"):
            return []
        mode = "create" if name in ("Write", "write_file") else "update"
        return [
            (mode, parsed[k].strip())
            for k in ("file_path", "path", "Path", "TargetFile", "notebook_path")
            if isinstance(parsed.get(k), str) and parsed[k].strip()
        ]
    if name in EXEC_TOOLS:
        cmd = _command_of(parsed)
        return _extract_shell_write_targets(cmd, cwd=cwd, repo_root=repo_root) if cmd else []
    return []


def _open_dec_ids(text: str) -> set[str]:
    return set(re.findall(r"\[DEC-[A-Z0-9-]+\]", "\n".join(ln for ln in text.splitlines() if UNCHECKED_DEC_RE.match(ln))))


def _adds_unchecked_dec(name: str, args: object) -> bool:
    if name == "exec":
        return any(_adds_unchecked_dec(sn, sa) for sn, sa in _extract_codex_exec_calls(args))
    parsed = _parse_args(args)
    if name in ("Write", "write_file") and isinstance(parsed, dict):
        content = parsed.get("content") or parsed.get("Content") or ""
        return isinstance(content, str) and bool(UNCHECKED_DEC_RE.search(content))
    if name in ("Edit", "MultiEdit", "edit_file") and isinstance(parsed, dict):
        pairs = [
            (str(parsed.get("old_string") or parsed.get("Target") or ""),
             str(parsed.get("new_string") or parsed.get("Replacement") or ""))
        ]
        for ed in (parsed.get("Edits") or parsed.get("edits") or []):
            if isinstance(ed, dict):
                pairs.append((str(ed.get("Target") or ed.get("old_string") or ""), str(ed.get("Replacement") or ed.get("new_string") or "")))
        return any(UNCHECKED_DEC_RE.search(n) and not UNCHECKED_DEC_RE.search(o) for o, n in pairs)
    if _is_mcp_apply_edits(name) and isinstance(parsed, dict):
        for ed in (parsed.get("edits") if isinstance(parsed.get("edits"), list) else []):
            if not isinstance(ed, dict):
                continue
            if isinstance(ed.get("create"), str) and UNCHECKED_DEC_RE.search(ed["create"]):
                return True
            for h in ed.get("hunks") or []:
                if isinstance(h, dict) and UNCHECKED_DEC_RE.search(str(h.get("replacement") or "")) and not UNCHECKED_DEC_RE.search(str(h.get("target") or "")):
                    return True
    if name == "apply_patch":
        added = "\n".join(ln[1:] for ln in _patch_text_of(parsed).splitlines() if ln.startswith("+") and not ln.startswith("+++"))
        return bool(UNCHECKED_DEC_RE.search(added))
    if name in EXEC_TOOLS:
        return bool(UNCHECKED_DEC_RE.search(_command_of(parsed) or ""))
    return False


def _checks_off_or_deletes_dec(name: str, args: object, existing_text: str, existed_on_disk: bool = True) -> bool:
    """True when this edit pre-checks a brand-new proposal's [DEC-NN], checks off [DEC-NN], or removes open [DEC-NN]."""
    if name == "exec":
        return any(_checks_off_or_deletes_dec(sn, sa, existing_text, existed_on_disk) for sn, sa in _extract_codex_exec_calls(args))
    old_open = _open_dec_ids(existing_text) if existed_on_disk else set()
    parsed = _parse_args(args)
    if name in ("Write", "write_file") and isinstance(parsed, dict):
        content = parsed.get("content") or parsed.get("Content") or ""
        if not isinstance(content, str):
            return False
        if not existed_on_disk:
            return bool(CHECKED_DEC_RE.search(content))
        return bool(old_open) and (bool(CHECKED_DEC_RE.search(content)) or bool(old_open - _open_dec_ids(content)))
    if name in ("Edit", "MultiEdit", "edit_file") and isinstance(parsed, dict):
        pairs = [
            (str(parsed.get("old_string") or parsed.get("Target") or ""),
             str(parsed.get("new_string") or parsed.get("Replacement") or ""))
        ]
        for ed in (parsed.get("Edits") or parsed.get("edits") or []):
            if isinstance(ed, dict):
                pairs.append((str(ed.get("Target") or ed.get("old_string") or ""), str(ed.get("Replacement") or ed.get("new_string") or "")))
        return any(CHECKED_DEC_RE.search(n) or bool(_open_dec_ids(o) - _open_dec_ids(n)) for o, n in pairs)
    if _is_mcp_apply_edits(name) and isinstance(parsed, dict):
        raw_edits = parsed.get("edits")
        if isinstance(raw_edits, str):
            try:
                raw_edits = json.loads(raw_edits)
            except json.JSONDecodeError:
                raw_edits = []
        for ed in raw_edits or []:
            if not isinstance(ed, dict):
                continue
            if isinstance(ed.get("create"), str):
                c = ed["create"]
                if (not existed_on_disk and CHECKED_DEC_RE.search(c)) or (old_open and (CHECKED_DEC_RE.search(c) or bool(old_open - _open_dec_ids(c)))):
                    return True
            for h in ed.get("hunks") or []:
                if isinstance(h, dict):
                    o, n = str(h.get("target") or ""), str(h.get("replacement") or "")
                    if CHECKED_DEC_RE.search(n) or bool(_open_dec_ids(o) - _open_dec_ids(n)):
                        return True
        return bool(_extract_shell_commands(name, parsed) and old_open)
    if name == "apply_patch":
        pt = _patch_text_of(parsed)
        added = "\n".join(ln[1:] for ln in pt.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
        removed = "\n".join(ln[1:] for ln in pt.splitlines() if ln.startswith("-") and not ln.startswith("---"))
        return bool(CHECKED_DEC_RE.search(added) or (_open_dec_ids(removed) - _open_dec_ids(added)))
    if name in EXEC_TOOLS or _is_mcp_run_checks(name):
        return bool(_extract_shell_commands(name, parsed) and old_open)
    return False


def _sets_parked_phase(name: str, args: object) -> bool:
    """True when an edit writes `phase: parked` or `phase: draft` into `.openspec.yaml`."""
    pat = re.compile(r"phase\s*:\s*['\"]?(?:parked|draft)['\"]?", re.I)
    if name == "exec":
        return any(_sets_parked_phase(sn, sa) for sn, sa in _extract_codex_exec_calls(args))
    parsed = _parse_args(args)
    if isinstance(parsed, str):
        return bool(pat.search(parsed))
    if isinstance(parsed, dict):
        return bool(pat.search(json.dumps(parsed)))
    return False


def _parse_meta_text(text: str) -> dict[str, object]:
    """Parse flat key: value YAML (case-insensitive keys, strips inline comments)."""
    data: dict[str, object] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip().lower()
        if not key or " " in key:
            continue
        val = re.sub(r"\s+#.*$", "", val).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        low = val.lower()
        if low == "true":
            data[key] = True
        elif low == "false":
            data[key] = False
        else:
            data[key] = val
    return data


def _apply_patch_to_text(
    patch_text: str, existing_text: str, target_rel: str, cwd: Path | None, repo_root: Path | None
) -> tuple[bool, str]:
    """Simulate an apply_patch section targeting `target_rel` in memory; fail-closed on Move-to or unmatched hunks."""
    sections: list[tuple[str, str, list[str]]] = []
    cur_op = ""
    cur_rel = ""
    cur_lines: list[str] = []
    saw_move_for_target = False
    for ln in patch_text.splitlines():
        m = PATCH_FILE_RE.match(ln)
        if m:
            op = m.group(1) or m.group(2)
            raw_p = m.group(3).strip()
            rel = _resolve_rel(raw_p, cwd, repo_root) if (cwd and repo_root) else _norm_repo_rel(raw_p)
            if op == "Move":
                if rel == target_rel or cur_rel == target_rel:
                    saw_move_for_target = True
                continue
            if cur_op:
                sections.append((cur_op, cur_rel, cur_lines))
            cur_op, cur_rel, cur_lines = op, rel or "", []
            continue
        if ln.startswith("*** End Patch"):
            if cur_op:
                sections.append((cur_op, cur_rel, cur_lines))
                cur_op = ""
            continue
        if cur_op:
            cur_lines.append(ln)
    if cur_op:
        sections.append((cur_op, cur_rel, cur_lines))
    if saw_move_for_target:
        return False, ""

    matched = [s for s in sections if s[1] == target_rel]
    if not matched:
        return False, ""
    cur = existing_text
    for op, _rel, lines in matched:
        if op == "Delete":
            cur = ""
        elif op == "Add":
            added = [ln[1:] for ln in lines if ln.startswith("+") and not ln.startswith("+++")]
            cur = "\n".join(added) + ("\n" if added else "")
        elif op == "Update":
            hunks: list[list[str]] = []
            cur_hunk: list[str] = []
            for ln in lines:
                if ln.startswith("@@"):
                    if cur_hunk:
                        hunks.append(cur_hunk)
                        cur_hunk = []
                    continue
                if ln.startswith(("+", "-", " ")):
                    cur_hunk.append(ln)
            if cur_hunk:
                hunks.append(cur_hunk)
            if not hunks:
                return False, ""
            for h in hunks:
                old_lines = [ln[1:] for ln in h if ln.startswith((" ", "-"))]
                new_lines = [ln[1:] for ln in h if ln.startswith((" ", "+"))]
                old_block = "\n".join(old_lines)
                new_block = "\n".join(new_lines)
                if not old_lines:
                    cur = cur + ("\n" if cur and not cur.endswith("\n") else "") + new_block + "\n"
                elif old_block in cur:
                    cur = cur.replace(old_block, new_block, 1)
                else:
                    return False, ""
    return True, cur


def _extract_static_heredoc_overwrite(
    cmd: str, target_rel: str, cwd: Path | None, repo_root: Path | None
) -> tuple[bool, str]:
    """If `cmd` is a single static `cat <<'EOF' > <target_rel>` overwrite, return (True, body); else (False, '')."""
    matches = list(HEREDOC_RE.finditer(cmd))
    if len(matches) != 1:
        return False, ""
    m = matches[0]
    cleaned = HEREDOC_RE.sub(lambda hm: f" {hm.group(3)} ", cmd)
    segs = _split_segments(cleaned)
    if len(segs) != 1:
        return False, ""
    seg = _strip_subshell_parens(segs[0])
    toks = _strip_env_and_sudo(_shlex_tokens(re.sub(r">>\s*\S+|>\s*\S+", "", seg)))
    if not toks or Path(toks[0]).name != "cat":
        return False, ""
    if ">>" in _strip_quoted_text(seg):
        return False, ""
    redirs = [rm.group(1) or rm.group(2) or rm.group(3) or "" for rm in REDIRECT_RE.finditer(seg)]
    if len(redirs) != 1:
        return False, ""
    rel = _resolve_rel(redirs[0], cwd, repo_root) if (cwd and repo_root) else _norm_repo_rel(redirs[0])
    if rel != target_rel:
        return False, ""
    quote_ch = m.group(1)
    body = m.group(4)
    if not quote_ch and ("$(" in body or "`" in body):
        return False, ""
    return True, body


def _simulate_file_edit(
    name: str,
    args: object,
    existing_text: str,
    target_rel: str,
    cwd: Path | None = None,
    repo_root: Path | None = None,
    allow_static_heredoc: bool = False,
) -> tuple[bool, str]:
    """Simulate a tool edit against `existing_text` in memory; returns (ok, after_text), fail-closed if opaque."""
    if name == "exec":
        cur = existing_text
        touched = False
        for sn, sa in _extract_codex_exec_calls(args):
            sub_targets = _extract_edit_targets(sn, sa, cwd=cwd, repo_root=repo_root)
            if not any((_resolve_rel(rt, cwd, repo_root) if (cwd and repo_root) else _norm_repo_rel(rt)) == target_rel for _, rt in sub_targets):
                continue
            ok, cur = _simulate_file_edit(sn, sa, cur, target_rel, cwd=cwd, repo_root=repo_root, allow_static_heredoc=allow_static_heredoc)
            if not ok:
                return False, ""
            touched = True
        return (True, cur) if touched else (False, "")
    parsed = _parse_args(args)
    if name in ("Write", "write_file") and isinstance(parsed, dict):
        content = parsed.get("content") if "content" in parsed else parsed.get("Content")
        if not isinstance(content, str):
            return False, ""
        if _is_truthy_flag(parsed.get("Append")):
            return True, existing_text + content
        return True, content
    if name in ("Edit", "MultiEdit", "edit_file") and isinstance(parsed, dict):
        cur = existing_text
        pairs: list[tuple[str, str, bool]] = []
        raw_edits = parsed.get("Edits") or parsed.get("edits")
        if isinstance(raw_edits, list) and raw_edits:
            for ed in raw_edits:
                if isinstance(ed, dict):
                    t_s = ed.get("Target") if "Target" in ed else ed.get("old_string")
                    r_s = ed.get("Replacement") if "Replacement" in ed else ed.get("new_string")
                    if not isinstance(t_s, str) or not isinstance(r_s, str):
                        return False, ""
                    pairs.append((t_s, r_s, _is_truthy_flag(ed.get("replace_all") or ed.get("replaceAll"))))
        else:
            t_s = parsed.get("old_string") if "old_string" in parsed else parsed.get("Target")
            r_s = parsed.get("new_string") if "new_string" in parsed else parsed.get("Replacement")
            if not isinstance(t_s, str) or not isinstance(r_s, str):
                return False, ""
            pairs.append((t_s, r_s, _is_truthy_flag(parsed.get("replace_all") or parsed.get("replaceAll"))))
        for t_s, r_s, rep_all in pairs:
            if not t_s:
                return False, ""
            if t_s not in cur:
                return False, ""
            cur = cur.replace(t_s, r_s) if rep_all else cur.replace(t_s, r_s, 1)
        return True, cur
    if _is_mcp_apply_edits(name) and isinstance(parsed, dict):
        vcmd = parsed.get("verify")
        if isinstance(vcmd, str) and vcmd.strip():
            for _, rt in _extract_shell_write_targets(vcmd, cwd=cwd, repo_root=repo_root):
                if (_resolve_rel(rt, cwd, repo_root) if (cwd and repo_root) else _norm_repo_rel(rt)) == target_rel:
                    return False, ""
        raw_edits = parsed.get("edits")
        if isinstance(raw_edits, str):
            try:
                raw_edits = json.loads(raw_edits)
            except json.JSONDecodeError:
                return False, ""
        cur = existing_text
        touched = False
        for ed in raw_edits or []:
            if not isinstance(ed, dict) or not isinstance(ed.get("path"), str):
                continue
            rel = _resolve_rel(ed["path"], cwd, repo_root) if (cwd and repo_root) else _norm_repo_rel(ed["path"])
            if rel != target_rel:
                continue
            touched = True
            if "create" in ed and ed.get("create") is not None:
                if not isinstance(ed["create"], str):
                    return False, ""
                cur = ed["create"]
            else:
                hunks = ed.get("hunks")
                if not isinstance(hunks, list) or not hunks:
                    return False, ""
                for h in hunks:
                    if not isinstance(h, dict):
                        return False, ""
                    t_s, r_s = h.get("target"), h.get("replacement")
                    if not isinstance(t_s, str) or not isinstance(r_s, str) or not t_s or t_s not in cur:
                        return False, ""
                    rep_all = _is_truthy_flag(h.get("replaceAll"))
                    cur = cur.replace(t_s, r_s) if rep_all else cur.replace(t_s, r_s, 1)
        return (True, cur) if touched else (False, "")
    if name == "apply_patch":
        return _apply_patch_to_text(_patch_text_of(parsed), existing_text, target_rel, cwd, repo_root)
    if allow_static_heredoc and name in EXEC_TOOLS:
        cmd = _command_of(parsed)
        if cmd:
            return _extract_static_heredoc_overwrite(cmd, target_rel, cwd, repo_root)
    return False, ""


def _meta_tamper_violation(
    name: str, args: object, existing_text: str, target_rel: str, cwd: Path | None = None, repo_root: Path | None = None
) -> str | None:
    """Return deny reason if tool call modifies protected `.openspec.yaml` keys or writes `.openspec.yaml` via shell."""
    ok, after_text = _simulate_file_edit(name, args, existing_text, target_rel, cwd=cwd, repo_root=repo_root, allow_static_heredoc=False)
    if not ok:
        return (
            f"Blocked: cannot modify `{target_rel}` via shell or unanalyzable patch/edit; "
            "use a structured edit tool (`Edit`/`Write`) to update `phase:` or `skip_specs:` without touching "
            "`legacy_unscoped`, `max_deltas`, or an existing `created:` date."
        )
    before = _parse_meta_text(existing_text)
    after = _parse_meta_text(after_text)
    if after.get("legacy_unscoped") != before.get("legacy_unscoped"):
        return f"Blocked: agents cannot add or modify `legacy_unscoped` in `{target_rel}`; only a human may grant grandfathering."
    if after.get("max_deltas") != before.get("max_deltas"):
        return f"Blocked: agents cannot add or modify `max_deltas` in `{target_rel}`; only a human may set capacity overrides."
    if before.get("created") not in (None, "") and after.get("created") != before.get("created"):
        return f"Blocked: agents cannot modify or remove an existing `created:` date in `{target_rel}`."
    return None


def _count_req_headers(text: str) -> int:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "strip_fences") and hasattr(mod, "REQ_RE"):
        return sum(1 for ln in mod.strip_fences(text.splitlines()) if mod.REQ_RE.match(ln))
    return len(REQ_HDR_RE.findall(_strip_markdown_fences(text)))


def _ratchet_adds_requirement(
    name: str, args: object, existing_text: str, target_rel: str, cwd: Path | None = None, repo_root: Path | None = None
) -> tuple[bool, str]:
    """Returns (blocked, reason_detail) when an edit to a ratchet-locked delta spec adds a requirement or is opaque."""
    ok, after_text = _simulate_file_edit(name, args, existing_text, target_rel, cwd=cwd, repo_root=repo_root, allow_static_heredoc=True)
    if not ok:
        return True, "cannot modify a `[DRAIN-ONLY]` delta spec via opaque shell command or move-patch; use structured `Edit`/`Write`"
    before_n = _count_req_headers(existing_text)
    after_n = _count_req_headers(after_text)
    if after_n > before_n:
        return True, f"cannot add new `### Requirement:` ({before_n} -> {after_n}) to `{target_rel}`"
    return False, ""


# ---- path, git, receipt & transcript helpers -----------------------------------------------

def _norm_repo_rel(raw: str) -> str:
    norm = posixpath.normpath(raw.replace("\\", "/"))
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _is_secret_path(path_str: str) -> bool:
    base = Path(path_str).name
    return not SAFE_ENV_BASENAME_RE.match(base) and bool(SECRET_BASENAME_RE.match(base))


def _resolve_rel(path_str: str, cwd: Path, repo_root: Path) -> str | None:
    if path_str == "<inline-script-write>":
        return path_str
    p = Path(path_str)
    if not p.is_absolute():
        p = cwd / p
    try:
        rel = p.resolve().relative_to(repo_root.resolve()).as_posix()
        return _norm_repo_rel(rel)
    except ValueError:
        return None


def _is_production_source(rel_path: str, allow_companion_configs: bool = True) -> bool:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_production_source"):
        return bool(mod.is_production_source(rel_path, allow_companion_configs=allow_companion_configs))
    norm = _norm_repo_rel(rel_path)
    if norm.startswith(("/tmp/", "/private/tmp/")) or norm.startswith(NON_PROD_PREFIXES):
        return False
    if TEST_DIR_SEG_RE.search(norm):
        return False
    low = norm.lower()
    if low.endswith(DOC_SUFFIXES):
        return False
    if allow_companion_configs and (low.endswith(".lock") or posixpath.basename(norm).lower() in COMPANION_CONFIG_BASENAMES):
        return False
    return not TEST_FILE_RE.search(norm)


def _is_structural_boundary(rel_path: str) -> bool:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_structural_boundary"):
        return bool(mod.is_structural_boundary(rel_path))
    return bool(STRUCTURAL_BOUNDARY_RE.search(posixpath.normpath(rel_path)))


def _find_repo_root(start: Path) -> Path:
    cur = start.resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return cur


def _git_current_branch(repo_root: Path) -> str:
    try:
        r = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root, capture_output=True, text=True, check=False, timeout=2)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _git_dirty_files(repo_root: Path) -> set[str] | None:
    """Return repo-relative paths currently dirty/untracked in git (UTF-8 / -z safe), or None if unavailable."""
    try:
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false", "status", "--porcelain", "-z", "-uall"],
            cwd=repo_root, capture_output=True, check=False, timeout=2,
        )
        if r.returncode != 0:
            return None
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
            # In `-z` mode, rename/copy entries emit `XY new_path\0old_path\0`
            if "R" in status or "C" in status:
                i += 1
            if path_part:
                dirty.add(_norm_repo_rel(path_part))
        return dirty
    except (OSError, subprocess.SubprocessError):
        return None


def _git_file_exists_in_head(repo_root: Path, rel_path: str) -> bool:
    try:
        r = subprocess.run(["git", "cat-file", "-e", f"HEAD:{rel_path}"], cwd=repo_root, capture_output=True, text=True, check=False, timeout=2)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _parse_iso_timestamp(raw: str) -> datetime | None:
    s = raw.strip().strip("'\"")
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).astimezone(timezone.utc)


def _emergency_active(repo_root: Path, blocked: set[str], has_turn_context: bool) -> bool:
    """Only honor unexpired AP-0010 emergency files committed into git HEAD (immune to shell `cd` creation)."""
    emerg_dir = repo_root / ".harness" / "emergency"
    if not emerg_dir.is_dir():
        return False
    now = datetime.now(timezone.utc)
    for p in emerg_dir.glob("*.md"):
        try:
            rel = p.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            rel = f".harness/emergency/{p.name}"
        if any(rel == b or p.name == b or rel.startswith(b.rstrip("/") + "/") for b in blocked):
            continue
        if not _git_file_exists_in_head(repo_root, rel):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not re.search(r"^\s*status\s*:\s*['\"]?active['\"]?\s*$", text, re.I | re.M):
            continue
        m_exp = re.search(r"^\s*expires_at\s*:\s*(.+?)\s*$", text, re.I | re.M)
        exp_dt = _parse_iso_timestamp(m_exp.group(1)) if m_exp else None
        if exp_dt is not None and 0 < (exp_dt - now).total_seconds() <= EMERGENCY_MAX_TTL_SECONDS:
            return True
    return False


def _receipt_dir() -> Path | None:
    override = os.environ.get("TOOLKIT_GUARD_DIR")
    d = Path(override) if override else Path(f"/tmp/toolkit-guard-{os.getuid()}")
    try:
        if d.is_symlink():
            return None
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(d, 0o700)
        if d.stat().st_uid != os.getuid():
            return None
        now = time.time()
        for f in d.glob("*.json"):
            try:
                if now - f.stat().st_mtime > RECEIPT_TTL_SECONDS:
                    f.unlink(missing_ok=True)
            except OSError:
                continue
        return d
    except OSError:
        return None


def _receipt_path(gdir: Path, key: str) -> Path:
    return gdir / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()[:24]}.json"


def _read_receipt(gdir: Path | None, key: str) -> dict:
    if gdir is None or not key:
        return {}
    p = _receipt_path(gdir, key)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_receipt(gdir: Path | None, key: str, data: dict) -> None:
    if gdir is None or not key:
        return
    p = _receipt_path(gdir, key)
    try:
        p.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(p, 0o600)
    except OSError:
        pass


def _extract_codex_user_text(payload: dict) -> str:
    """Extract only real human text from a Codex response_item user message (ignoring AGENTS.md / hook_prompt)."""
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
    etype = entry.get("type")
    if etype == "USER_INPUT":
        if entry.get("source") != "USER_EXPLICIT":
            return False
        content = entry.get("content", "")
        return isinstance(content, str) and not content.lstrip().startswith(INJECTED_PREFIXES)
    if etype == "event_msg":
        p = entry.get("payload", {})
        if isinstance(p, dict) and p.get("type") == "user_message":
            msg = p.get("message", "")
            return isinstance(msg, str) and not msg.lstrip().startswith(INJECTED_PREFIXES)
        return False
    if etype == "response_item":
        p = entry.get("payload", {})
        if not isinstance(p, dict) or p.get("type") != "message" or p.get("role") != "user":
            return False
        return bool(_extract_codex_user_text(p))
    if etype != "user" or entry.get("isMeta") or entry.get("isCompactSummary"):
        return False
    msg = entry.get("message")
    if not isinstance(msg, dict):
        return False
    content = msg.get("content")
    if isinstance(content, list):
        if any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
            return False
        content = "".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return isinstance(content, str) and bool(content.strip()) and not content.lstrip().startswith(INJECTED_PREFIXES)


def _entry_is_failed(obj: dict) -> bool:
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
    texts: list[str] = []
    for k in ("content", "output", "stdout", "stderr"):
        val = obj.get(k)
        if isinstance(val, str):
            texts.append(val)
        elif isinstance(val, list):
            texts.extend(c.get("text", "") for c in val if isinstance(c, dict) and isinstance(c.get("text"), str))
    joined = "\n".join(texts)
    if not joined:
        return False
    if explicit_ok:
        return bool(HOOK_DENY_OUTPUT_RE.search(joined))
    return bool(FAILED_OUTPUT_RE.search(joined))


def _collect_failed_call_ids(entries: list[dict]) -> set[str]:
    failed: set[str] = set()
    pending_agy: list[str] = []
    for row_idx, e in enumerate(entries):
        etype = e.get("type")
        if etype == "PLANNER_RESPONSE":
            pending_agy = [
                str(tc.get("id") or tc.get("call_id") or f"agy:{row_idx}:{tc_idx}")
                for tc_idx, tc in enumerate(e.get("tool_calls") or [])
                if isinstance(tc, dict)
            ]
        elif etype == "user":
            msg = e.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and c.get("type") == "tool_result":
                        cid = c.get("tool_use_id") or c.get("id")
                        if cid and _entry_is_failed(c):
                            failed.add(str(cid))
        elif etype == "response_item":
            p = e.get("payload", {})
            if isinstance(p, dict) and p.get("type") in ("function_call_output", "custom_tool_call_output"):
                cid = p.get("call_id") or p.get("id")
                if cid and _entry_is_failed(p):
                    failed.add(str(cid))
        elif etype in ("TOOL_RESULT", "GENERIC"):
            cid = e.get("tool_call_id") or e.get("call_id")
            if not cid and pending_agy:
                cid = pending_agy.pop(0)
            if cid and _entry_is_failed(e):
                failed.add(str(cid))
    return failed


def _iter_transcript_tool_calls(
    entries: list[dict],
    only_current_turn: bool,
    before_current_turn: bool = False,
    skip_failed: bool = False,
) -> list[tuple[str, object]]:
    failed_ids = _collect_failed_call_ids(entries) if skip_failed else set()
    start = max((i for i, e in enumerate(entries) if _is_user_prompt(e)), default=-1)
    if before_current_turn:
        indexed = list(enumerate(entries[: start + 1])) if start >= 0 else []
    elif only_current_turn:
        indexed = list(enumerate(entries))[start + 1 :]
    else:
        indexed = list(enumerate(entries))
    calls: list[tuple[str, object]] = []
    for row_idx, e in indexed:
        etype = e.get("type")
        if etype == "assistant":
            msg = e.get("message")
            for c in (msg.get("content", []) if isinstance(msg, dict) else []) or []:
                if isinstance(c, dict) and c.get("type") == "tool_use":
                    cid = str(c.get("id") or "")
                    if skip_failed and cid and cid in failed_ids:
                        continue
                    calls.append((str(c.get("name", "")), c.get("input")))
        elif etype == "PLANNER_RESPONSE":
            for tc_idx, tc in enumerate(e.get("tool_calls") or []):
                if isinstance(tc, dict):
                    cid = str(tc.get("id") or tc.get("call_id") or f"agy:{row_idx}:{tc_idx}")
                    if skip_failed and cid in failed_ids:
                        continue
                    calls.append((str(tc.get("name", "")), tc.get("args")))
        elif etype == "response_item":
            p = e.get("payload", {})
            if isinstance(p, dict) and p.get("type") in ("function_call", "custom_tool_call"):
                cid = str(p.get("call_id") or p.get("id") or "")
                if skip_failed and cid and cid in failed_ids:
                    continue
                calls.append((str(p.get("name", "")), p.get("arguments", p.get("input"))))
    return calls


def _load_transcript(path_str: object, max_bytes: int = TRANSCRIPT_TAIL_BYTES) -> list[dict]:
    """Load transcript JSONL safely with UTF-8 replacement and bounded tail-reading for huge logs."""
    if not isinstance(path_str, str) or not path_str.strip():
        return []
    p = Path(path_str)
    if not p.is_file():
        return []
    rows: list[dict] = []
    try:
        size = p.stat().st_size
        with p.open("rb") as fb:
            if size > max_bytes:
                fb.seek(size - max_bytes)
                fb.readline()  # discard partial leading line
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
    except OSError:
        return []
    return rows


# ---- Active Harness spec/change helpers ----------------------------------------------------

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
            spec = importlib.util.spec_from_file_location("_toolkit_spec_check", cand)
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


def _file_plan_matches(rel_path: str, declared: set[str]) -> bool:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "file_plan_matches"):
        return bool(mod.file_plan_matches(rel_path, declared))
    return _norm_repo_rel(rel_path) in declared


def _validate_file_plan_pattern(pattern: str) -> str | None:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "validate_file_plan_pattern"):
        return mod.validate_file_plan_pattern(pattern)
    return None


def _change_capacity_status(change: Path) -> dict[str, object]:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "change_capacity_status"):
        try:
            return dict(mod.change_capacity_status(change))
        except Exception:
            pass
    return {}


def _proposal_unchecked_decisions(proposal: Path) -> list[str]:
    if not proposal.is_file():
        return []
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "_unchecked_signoff_items"):
        try:
            return list(mod._unchecked_signoff_items(proposal))
        except Exception:
            pass
    try:
        lines = _strip_markdown_fences(proposal.read_text(encoding="utf-8", errors="replace")).splitlines()
    except OSError:
        return []
    in_sec = False
    found: list[str] = []
    for ln in lines:
        if ln.startswith("## "):
            in_sec = ln[3:].strip().lower() == "decisions needing sign-off"
            continue
        if in_sec:
            m = UNCHECKED_BOX_RE.match(ln)
            if m:
                found.append(m.group(1).strip())
    return found


def _validate_active_change(change: Path) -> list[str]:
    mod = _load_spec_check()
    if mod is not None:
        try:
            errors, _ = mod.validate_change(change, require_signoff=True)
            return list(errors)
        except Exception as exc:
            return [f"change validation error ({type(exc).__name__}): {exc}"]
    errors: list[str] = []
    prop = change / "proposal.md"
    if not prop.is_file():
        errors.append("proposal.md is missing")
    else:
        for item in _proposal_unchecked_decisions(prop):
            errors.append(f"decision awaiting sign-off: {item}")
    return errors


def _change_phase(change: Path) -> str:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "parse_change_meta"):
        try:
            return str(mod.parse_change_meta(change).get("phase") or "").lower()
        except Exception:
            pass
    meta = change / ".openspec.yaml"
    if not meta.is_file():
        return ""
    try:
        text = meta.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    m = re.search(r"^\s*phase\s*:\s*['\"]?([A-Za-z0-9_-]+)['\"]?\s*(?:#.*)?$", text, re.I | re.M)
    return m.group(1).lower() if m else ""


def _is_legacy_stock_openspec(change: Path, repo_root: Path) -> bool:
    """True for a pre-existing stock OpenSpec change under `openspec/changes/` lacking toolkit [DEC-NN]/[REQ-ID]."""
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_legacy_stock_openspec"):
        return bool(mod.is_legacy_stock_openspec(change, repo_root))
    try:
        rel = change.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return False
    if not rel.startswith("openspec/changes/"):
        return False
    prop = change / "proposal.md"
    if not prop.is_file():
        return False
    try:
        txt = prop.read_text(encoding="utf-8", errors="replace")
        if re.search(r"^##\s+Decisions needing sign-off\b", txt, re.I | re.M) or re.search(r"\[DEC-[A-Z0-9-]+\]", txt):
            return False
    except OSError:
        return False
    specs_dir = change / "specs"
    if specs_dir.is_dir():
        for sp in specs_dir.rglob("spec.md"):
            try:
                if re.search(r"\[REQ-[A-Z0-9-]+\]", sp.read_text(encoding="utf-8", errors="replace")):
                    return False
            except OSError:
                continue
    return True


def _is_grandfathered_change(change: Path, repo_root: Path, meta_written_by_agent: bool = False) -> bool:
    """Clean grandfathering (no magic dates): legacy stock OpenSpec OR human-marked `legacy_unscoped: true`."""
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_grandfathered_change"):
        return bool(mod.is_grandfathered_change(change, repo_root, meta_written_by_agent=meta_written_by_agent))
    if _is_legacy_stock_openspec(change, repo_root):
        return True
    if meta_written_by_agent:
        return False
    meta = change / ".openspec.yaml"
    if not meta.is_file():
        return False
    try:
        return bool(re.search(r"^\s*legacy_unscoped\s*:\s*['\"]?true['\"]?\s*$", meta.read_text(encoding="utf-8", errors="replace"), re.I | re.M))
    except OSError:
        return False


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


def _clean_file_plan_path(raw: str) -> str | None:
    s = raw.strip().strip("`'\"").rstrip(",;:")
    while s.endswith(")") and s.count(")") > s.count("("):
        s = s[:-1]
    while s.endswith("]") and s.count("]") > s.count("["):
        s = s[:-1]
    s = s.rstrip(".")
    if not s or s.startswith(("http://", "https://")) or re.fullmatch(r"\d+(?:\.\d+)+[A-Za-z]*", s):
        return None
    norm_p = _norm_repo_rel(s)
    if not norm_p or norm_p == "." or norm_p.startswith(".."):
        return None
    if "/" not in norm_p and "." not in norm_p and norm_p.lower() not in _EXTENSIONLESS_FILES:
        return None
    return norm_p


def _change_declared_files(change: Path) -> set[str]:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "_extract_file_ops"):
        try:
            return {_norm_repo_rel(rel_p) for _, _, rel_p in mod._extract_file_ops(change) if rel_p}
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
        for _, raw_p in FILE_OP_PREFIX_RE.findall(txt):
            cleaned = _clean_file_plan_path(raw_p)
            if cleaned:
                out.add(cleaned)
        for raw_p, _ in FILE_OP_SUFFIX_RE.findall(txt):
            cleaned = _clean_file_plan_path(raw_p)
            if cleaned:
                out.add(cleaned)
    return out


def _change_has_unchecked_tasks(change: Path) -> bool:
    files = [change / "tasks.md"] if (change / "tasks.md").is_file() else []
    tickets_dir = change / "ai-hero" / "tickets"
    if tickets_dir.is_dir():
        files.extend(sorted(tickets_dir.glob("*.md")))
    for f in files:
        try:
            for ln in _strip_markdown_fences(f.read_text(encoding="utf-8", errors="replace")).splitlines():
                if UNCHECKED_BOX_RE.match(ln):
                    return True
        except OSError:
            continue
    return False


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


def _resolve_agy_transcript(payload: dict) -> str:
    raw = payload.get("transcriptPath")
    if isinstance(raw, str) and raw.strip():
        p = Path(raw)
        if p.name == "transcript.jsonl":
            full = p.with_name("transcript_full.jsonl")
            if full.is_file():
                return str(full)
        if p.is_file():
            return raw
    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir.strip():
        logs = Path(art_dir) / ".system_generated" / "logs"
        for fname in ("transcript_full.jsonl", "transcript.jsonl"):
            cand = logs / fname
            if cand.is_file():
                return str(cand)
    return ""


def _has_root_proposal(repo_root: Path) -> bool:
    ch = repo_root / "changes"
    if not ch.is_dir():
        return False
    try:
        return any(
            d.is_dir() and d.name != "archive" and not d.name.startswith(".") and (d / "proposal.md").is_file()
            for d in ch.iterdir()
        )
    except OSError:
        return False


def _active_changes(repo_root: Path, include_parked_slugs: set[str] | None = None) -> tuple[bool, list[Path]]:
    managed = (
        (repo_root / "openspec").is_dir()
        or (repo_root / "specs" / "index.md").is_file()
        or (repo_root / "specs" / "changes").is_dir()
        or (repo_root / ".harness").is_dir()
        or ((repo_root / "specs").is_dir() and _has_root_proposal(repo_root))
    )
    if not managed:
        return False, []
    forced = include_parked_slugs or set()
    active: list[Path] = []
    seen: set[Path] = set()
    for changes_root in (repo_root / "openspec" / "changes", repo_root / "specs" / "changes", repo_root / "changes"):
        if not changes_root.is_dir():
            continue
        for d in sorted(changes_root.iterdir()):
            if not d.is_dir() or d.name == "archive" or d.name.startswith("."):
                continue
            resolved = d.resolve()
            if resolved in seen:
                continue
            if _change_phase(d) in ("parked", "draft") and d.name not in forced:
                continue
            if any((d / f).exists() for f in ("proposal.md", ".openspec.yaml", "tasks.md", "specs")):
                seen.add(resolved)
                active.append(d)
    return True, active


def _short_opt_has_flag(tok: str, flag_char: str, value_opts: str = "") -> bool:
    if not (tok.startswith("-") and not tok.startswith("--") and len(tok) > 1):
        return False
    for ch in tok[1:]:
        if ch == flag_char:
            return True
        if ch in value_opts:
            return False
    return False


def _commit_positional_args(args: list[str]) -> list[str]:
    out: list[str] = []
    skip_next = False
    after_dd = False
    for t in args:
        if skip_next:
            skip_next = False
            continue
        if not after_dd and t == "--":
            after_dd = True
            continue
        if not after_dd and t in ("-m", "-F", "-C", "-c", "-u", "-S", "-t", "--message", "--file", "--author", "--date", "--fixup", "--squash"):
            skip_next = True
            continue
        if not after_dd and t.startswith("-"):
            continue
        out.append(t)
    return out


def _is_all_flag(tok: str) -> bool:
    return tok == "--all" or (tok.startswith("--al") and "--all".startswith(tok))


def _check_global_cmd(cmd: str, repo_root: Path, _depth: int = 0) -> str | None:
    if _depth > 3:
        return None
    marked = HEREDOC_RE.sub(lambda m: f" {m.group(3)} ", cmd)
    for raw_seg in _split_segments(marked):
        seg = _strip_subshell_parens(raw_seg)
        if not seg:
            continue
        tokens = _strip_env_and_sudo(_shlex_tokens(seg))
        for nested in _extract_nested_shell_scripts(tokens):
            err = _check_global_cmd(nested, repo_root, _depth=_depth + 1)
            if err:
                return err
        sub = _git_subcommand(tokens)
        if sub:
            sub_name, sub_args = sub
            if sub_name in ("add", "stage"):
                if any(_is_all_flag(t) or _short_opt_has_flag(t, "A") for t in sub_args) or any(
                    p in (".", "./", ":/", "*") for p in _non_flag_args(sub_args)
                ):
                    return "Blocked: bulk `git add`/`stage` (`-A`, `--all`, `.`, `:/`, `*`) is forbidden; stage explicit files for this task only."
            if sub_name == "commit":
                if any(_is_all_flag(t) or _short_opt_has_flag(t, "a", value_opts="mFCcuSt") for t in sub_args) or any(
                    p in (".", "./", ":/", "*") for p in _commit_positional_args(sub_args)
                ):
                    return "Blocked: bulk `git commit -a/--all/.` is forbidden; stage explicit files for this task only."
    if _is_force_push_to_protected(cmd, repo_root):
        return "Blocked: force-pushing, deleting, or mirroring main/master requires explicit human confirmation."
    return None


def _check_global_guardrails(tool_name: str, tool_input: object, repo_root: Path, cwd: Path | None = None) -> str | None:
    for cmd in _extract_shell_commands(tool_name, tool_input):
        err = _check_global_cmd(cmd, repo_root)
        if err:
            return err
    for _, target in _extract_edit_targets(tool_name, tool_input, cwd=cwd, repo_root=repo_root):
        if _is_secret_path(target):
            return f"Blocked: modifying secret/key file `{target}` directly is forbidden."
    return None


def _is_git_commit_call(name: str, args: object) -> bool:
    for cmd in _extract_shell_commands(name, args):
        marked = HEREDOC_RE.sub(lambda m: f" {m.group(3)} ", cmd)
        for raw_seg in _split_segments(marked):
            sub = _git_subcommand(_strip_env_and_sudo(_shlex_tokens(_strip_subshell_parens(raw_seg))))
            if sub and sub[0] == "commit":
                return True
    return False


def _find_change_dir_by_slug(repo_root: Path, slug: str) -> Path | None:
    for base in (repo_root / "openspec" / "changes", repo_root / "specs" / "changes", repo_root / "changes"):
        cand = base / slug
        if cand.is_dir():
            return cand
    return None


# ---- main evaluation -----------------------------------------------------------------------

def _latest_user_turn_fingerprint(entries: list[dict], fallback: str = "") -> str:
    """Stable per-turn fingerprint from the latest user prompt's own UUID/timestamp/text (immune to 4 MB window slides)."""
    for e in reversed(entries):
        if not _is_user_prompt(e):
            continue
        parts: list[str] = []
        for k in ("uuid", "promptId", "id", "timestamp", "created_at", "step_index"):
            v = e.get(k)
            if v is not None and str(v):
                parts.append(f"{k}={v}")
        if not parts:
            parts.append(json.dumps(e, sort_keys=True)[:512])
        return "|".join(parts)
    return fallback


def evaluate(payload: dict) -> dict:
    is_agy = _is_antigravity(payload)
    is_claude = _is_claude_code(payload)
    if is_agy:
        tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        tool_name = str(tc.get("name") or "")
        tool_input = tc.get("args")
        cwd_raw = payload.get("cwd") or (payload.get("workspacePaths") or [None])[0]
        transcript_path = _resolve_agy_transcript(payload)
        session_id = str(payload.get("conversationId") or "")
        turn_id = ""
    else:
        tool_name = str(payload.get("tool_name") or "")
        tool_input = payload.get("tool_input")
        cwd_raw = payload.get("cwd")
        transcript_path = payload.get("transcript_path")
        session_id = str(payload.get("session_id") or "")
        turn_id = str(payload.get("turn_id") or "")
        if (not isinstance(transcript_path, str) or not transcript_path.strip()) and session_id:
            transcript_path = _resolve_codex_transcript(session_id)

    cwd = Path(str(cwd_raw)) if cwd_raw else Path.cwd()
    repo_root = _find_repo_root(cwd)
    gdir = _receipt_dir()

    # Rule 1: Global high-risk Worker guardrails (ALWAYS enforced, even in default warn mode)
    global_err = _check_global_guardrails(tool_name, tool_input, repo_root, cwd=cwd)
    if global_err:
        return _deny(is_agy, global_err, hard=True, is_claude=is_claude)

    targets = _extract_edit_targets(tool_name, tool_input, cwd=cwd, repo_root=repo_root)
    if not targets:
        return _allow(is_agy)

    managed, _ = _active_changes(repo_root)
    touches_meta = any(
        (rel := _resolve_rel(raw_t, cwd, repo_root))
        and (
            CHANGE_ANY_ARTIFACT_RE.search(rel)
            or EMERGENCY_FILE_RE.search(rel)
            or LIVING_SPEC_PATH_RE.search(rel)
            or LIVING_SPEC_DIR_RE.match(rel)
        )
        for _, raw_t in targets
    )
    if not managed and not touches_meta:
        return _allow(is_agy)

    entries = _load_transcript(transcript_path)
    last_user_fallback = str(payload.get("lastUserInput") or "") if is_agy else ""
    if session_id and not turn_id:
        fp = _latest_user_turn_fingerprint(entries, fallback=last_user_fallback)
        if fp:
            turn_id = hashlib.sha256(fp.encode("utf-8")).hexdigest()[:12]
    turn_key = f"turn:{repo_root}:{session_id}:{turn_id}" if (session_id and turn_id) else ""
    sess_key = f"sess:{repo_root}:{session_id}" if session_id else ""

    # Collect same-turn created change slugs from receipt + current-turn transcript
    same_turn_created: set[str] = set(_read_receipt(gdir, turn_key).get("created_proposals", []))
    preexisting_slugs: set[str] = set(_read_receipt(gdir, turn_key).get("preexisting_proposals", []))
    preexisting_slugs.update(_read_receipt(gdir, sess_key).get("preexisting_proposals", []))
    same_turn_parked: set[str] = set(_read_receipt(gdir, turn_key).get("parked_changes", []))
    same_turn_meta_written: set[str] = set(_read_receipt(gdir, turn_key).get("meta_written", []))

    prior_changes: set[str] = set()
    if entries:
        for t_name, t_args in _iter_transcript_tool_calls(entries, only_current_turn=False, before_current_turn=True):
            for _, raw_p in _extract_edit_targets(t_name, t_args, cwd=cwd, repo_root=repo_root):
                r = _resolve_rel(raw_p, cwd, repo_root)
                m_any = CHANGE_ANY_ARTIFACT_RE.search(r) if r else None
                if m_any:
                    prior_changes.add(m_any.group(1))
        for t_name, t_args in _iter_transcript_tool_calls(entries, only_current_turn=True, skip_failed=True):
            for mode, raw_p in _extract_edit_targets(t_name, t_args, cwd=cwd, repo_root=repo_root):
                r = _resolve_rel(raw_p, cwd, repo_root)
                if not r:
                    continue
                m_any = CHANGE_ANY_ARTIFACT_RE.search(r)
                if not m_any:
                    continue
                slug = m_any.group(1)
                if CHANGE_META_RE.search(r):
                    if _sets_parked_phase(t_name, t_args):
                        same_turn_parked.add(slug)
                    if t_name in EXEC_TOOLS or _is_mcp_run_checks(t_name):
                        same_turn_meta_written.add(slug)
                if CHANGE_NON_LOCKING_ARTIFACT_RE.search(r):
                    ch_dir = _find_change_dir_by_slug(repo_root, slug)
                    if ch_dir and (ch_dir / "proposal.md").is_file() and slug not in same_turn_created:
                        continue
                if CHANGE_PROPOSAL_RE.search(r) and _adds_unchecked_dec(t_name, t_args):
                    same_turn_created.add(slug)
                elif mode == "create" or (t_name in EXEC_TOOLS and mode != "delete"):
                    existed_before = slug in prior_changes or slug in preexisting_slugs or _git_file_exists_in_head(repo_root, r)
                    if not existed_before:
                        same_turn_created.add(slug)

    _emergency_checked: list[bool] = []

    def _has_valid_emergency() -> bool:
        if _emergency_checked:
            return _emergency_checked[0]
        if not (repo_root / ".harness" / "emergency").is_dir():
            _emergency_checked.append(False)
            return False
        agent_emergencies: set[str] = set()
        if entries:
            for t_name, t_args in _iter_transcript_tool_calls(entries, only_current_turn=False, skip_failed=True):
                for _, raw_p in _extract_edit_targets(t_name, t_args, cwd=cwd, repo_root=repo_root):
                    r = _resolve_rel(raw_p, cwd, repo_root)
                    if r and EMERGENCY_FILE_RE.search(r):
                        agent_emergencies.add(r)
        for rk in (k for k in (turn_key, sess_key) if k):
            agent_emergencies.update(_read_receipt(gdir, rk).get("created_emergencies", []))
        res = _emergency_active(repo_root, agent_emergencies, has_turn_context=bool(entries or turn_key))
        _emergency_checked.append(res)
        return res

    # Track current call's metadata writes (emergency, proposal, .openspec.yaml, change artifacts, drain-only ratchet)
    for mode, raw_target in targets:
        rel = _resolve_rel(raw_target, cwd, repo_root)
        if not rel:
            continue
        if EMERGENCY_FILE_RE.search(rel):
            for rk in (k for k in (turn_key, sess_key) if k):
                rec = _read_receipt(gdir, rk)
                rec["created_emergencies"] = sorted(set(rec.get("created_emergencies", [])) | {rel})
                _write_receipt(gdir, rk, rec)
            continue

        m_meta = CHANGE_META_RE.search(rel)
        if m_meta:
            slug = m_meta.group(1)
            abs_meta = repo_root / rel
            existing_meta = abs_meta.read_text(encoding="utf-8", errors="replace") if abs_meta.is_file() else ""
            if mode == "delete":
                before_meta = _parse_meta_text(existing_meta)
                if before_meta.get("legacy_unscoped") is not None or before_meta.get("max_deltas") is not None or before_meta.get("created") not in (None, ""):
                    return _deny(
                        is_agy,
                        f"Blocked: cannot delete `{rel}` while it holds protected metadata (`legacy_unscoped`/`max_deltas`/`created`).",
                        is_claude=is_claude,
                    )
            else:
                meta_err = _meta_tamper_violation(tool_name, tool_input, existing_meta, rel, cwd=cwd, repo_root=repo_root)
                if meta_err:
                    same_turn_meta_written.add(slug)
                    if turn_key:
                        rec = _read_receipt(gdir, turn_key)
                        rec["meta_written"] = sorted(set(rec.get("meta_written", [])) | {slug})
                        _write_receipt(gdir, turn_key, rec)
                    return _deny(is_agy, meta_err, is_claude=is_claude)
            if _sets_parked_phase(tool_name, tool_input):
                ch_dir = _find_change_dir_by_slug(repo_root, slug)
                if ch_dir and _proposal_unchecked_decisions(ch_dir / "proposal.md"):
                    if turn_key:
                        rec = _read_receipt(gdir, turn_key)
                        rec["parked_changes"] = sorted(set(rec.get("parked_changes", [])) | {slug})
                        _write_receipt(gdir, turn_key, rec)
                    return _deny(
                        is_agy,
                        f"Blocked: cannot self-park `changes/{slug}/` while `proposal.md` still has unchecked `[DEC-NN]` items.",
                        is_claude=is_claude,
                    )

        m_delta = CHANGE_DELTA_SPEC_RE.search(rel)
        m_delta_dir = CHANGE_DELTA_SPECS_DIR_RE.search(rel) if not m_delta else None
        if (m_delta or m_delta_dir) and mode != "delete":
            slug = (m_delta or m_delta_dir).group(1)
            ch_dir = _find_change_dir_by_slug(repo_root, slug)
            if ch_dir and _change_capacity_status(ch_dir).get("ratchet_locked") and not _has_valid_emergency():
                abs_delta = repo_root / rel
                if m_delta_dir:
                    return _deny(
                        is_agy,
                        f"Blocked ([DRAIN-ONLY] ratchet): `changes/{slug}/` exceeds scope/age limits; "
                        f"cannot copy/write into `{rel}`. Split new capabilities into a separate `changes/<new-slug>/`.",
                        is_claude=is_claude,
                    )
                if not abs_delta.is_file():
                    return _deny(
                        is_agy,
                        f"Blocked ([DRAIN-ONLY] ratchet): `changes/{slug}/` exceeds scope/age limits; "
                        f"cannot create new capability spec `{rel}`. Split new scope into a separate `changes/<new-slug>/`.",
                        is_claude=is_claude,
                    )
                existing_delta = abs_delta.read_text(encoding="utf-8", errors="replace")
                blocked_r, detail_r = _ratchet_adds_requirement(tool_name, tool_input, existing_delta, rel, cwd=cwd, repo_root=repo_root)
                if blocked_r:
                    return _deny(
                        is_agy,
                        f"Blocked ([DRAIN-ONLY] ratchet): `changes/{slug}/` exceeds scope/age limits; {detail_r}. "
                        "Only fixes to existing wording/scenarios, code completion, `tasks.md` updates, and `merge --write` are allowed.",
                        is_claude=is_claude,
                    )

        m_any = CHANGE_ANY_ARTIFACT_RE.search(rel)
        if m_any and mode == "delete":
            slug = m_any.group(1)
            ch_dir = _find_change_dir_by_slug(repo_root, slug)
            if ch_dir and _proposal_unchecked_decisions(ch_dir / "proposal.md"):
                return _deny(
                    is_agy,
                    f"Blocked: cannot delete `changes/{slug}/` while `proposal.md` has unchecked `[DEC-NN]` items.",
                    is_claude=is_claude,
                )

        m_prop = CHANGE_PROPOSAL_RE.search(rel)
        if m_prop:
            slug = m_prop.group(1)
            abs_prop = repo_root / rel
            existed_on_disk = abs_prop.is_file()
            existing_text = abs_prop.read_text(encoding="utf-8", errors="replace") if existed_on_disk else ""
            creating_new = (mode != "delete" and not existed_on_disk) or (mode == "create" and tool_name == "apply_patch")
            adding_dec = _adds_unchecked_dec(tool_name, tool_input)
            # Record state BEFORE any warn-mode return so same-turn lock stays intact!
            if creating_new or adding_dec:
                same_turn_created.add(slug)
                if turn_key:
                    rec = _read_receipt(gdir, turn_key)
                    rec["created_proposals"] = sorted(set(rec.get("created_proposals", [])) | {slug})
                    _write_receipt(gdir, turn_key, rec)
            elif existed_on_disk:
                for rk in (k for k in (turn_key, sess_key) if k):
                    rec = _read_receipt(gdir, rk)
                    rec["preexisting_proposals"] = sorted(set(rec.get("preexisting_proposals", [])) | {slug})
                    _write_receipt(gdir, rk, rec)
            if _checks_off_or_deletes_dec(tool_name, tool_input, existing_text, existed_on_disk=existed_on_disk):
                if not existed_on_disk or slug in same_turn_created:
                    return _deny(
                        is_agy,
                        f"Blocked: cannot pre-check, check off, or remove `[DEC-NN]` in `{rel}` in the same turn it was created. "
                        "Halt and let the human review and reply in the next turn first.",
                        is_claude=is_claude,
                    )
        elif m_any and mode != "delete":
            slug = m_any.group(1)
            # Creating handoff.md / learnings.md / workers/*.md / design.md inside an ALREADY-existing change MUST NOT lock it!
            ch_dir = _find_change_dir_by_slug(repo_root, slug)
            proposal_already_exists = bool(ch_dir and (ch_dir / "proposal.md").is_file() and slug not in same_turn_created)
            if not (repo_root / rel).exists() and not (proposal_already_exists and CHANGE_NON_LOCKING_ARTIFACT_RE.search(rel)):
                same_turn_created.add(slug)
                if turn_key:
                    rec = _read_receipt(gdir, turn_key)
                    rec["created_proposals"] = sorted(set(rec.get("created_proposals", [])) | {slug})
                    _write_receipt(gdir, turn_key, rec)

    # Re-discover active changes (including any parked in this turn so self-parking cannot bypass Rule 3)
    managed, active = _active_changes(repo_root, include_parked_slugs=same_turn_parked)

    # P0-3(b): Dynamic/unbounded inline script writes cannot bypass H1, ratchet, .openspec.yaml, or File Plan in managed repos
    if managed and not _has_valid_emergency() and any(raw_t == "<inline-script-write>" for _, raw_t in targets):
        return _deny(
            is_agy,
            "Blocked: dynamic or bulk shell/script write (<inline-script-write>) cannot be statically bounded to "
            "File Plan, living-spec, or metadata rules. Use explicit literal paths or structured edit tools.",
            is_claude=is_claude,
        )

    # H1: Block direct edits/deletes to living specs (`specs/<cap>/spec.md` or capability dirs) while any active change is in flight
    if managed and active and not _has_valid_emergency():
        for mode, raw_target in targets:
            rel = _resolve_rel(raw_target, cwd, repo_root)
            if not rel:
                continue
            is_living_dir = bool(
                LIVING_SPEC_DIR_RE.match(rel)
                and (mode == "delete" or tool_name in EXEC_TOOLS or _is_mcp_run_checks(tool_name))
                and (repo_root / rel).is_dir()
            )
            if LIVING_SPEC_PATH_RE.search(rel) or is_living_dir:
                slugs_str = ", ".join(f"`changes/{ch.name}/`" for ch in active)
                return _deny(
                    is_agy,
                    f"Blocked: cannot directly modify living spec `{rel}` while active change(s) ({slugs_str}) are in flight. "
                    "Update the delta under `changes/<slug>/specs/` and run `spec_check.py merge --write`.",
                    is_claude=is_claude,
                )

    prod_targets_tier0: list[str] = []
    prod_targets_strict: list[str] = []
    for _, raw_target in targets:
        rel = _resolve_rel(raw_target, cwd, repo_root)
        if not rel:
            continue
        if _is_production_source(rel, allow_companion_configs=True):
            prod_targets_tier0.append(rel)
        if _is_production_source(rel, allow_companion_configs=False):
            prod_targets_strict.append(rel)
    if not prod_targets_strict or not managed:
        return _allow(is_agy)

    if _has_valid_emergency():
        return _allow(is_agy)

    def _run_tier0_gate(
        approved_fileplan_slugs: list[str] | None = None,
        approved_declared_union: set[str] | None = None,
        undeclared_slugs: list[str] | None = None,
    ) -> dict:
        if not prod_targets_tier0:
            return _allow(is_agy)
        if "<inline-script-write>" in prod_targets_tier0:
            return _deny(
                is_agy,
                "Blocked (Tier 0 boundary): dynamic or bulk shell write (<inline-script-write>) cannot be "
                "bounded to a single production file. Edit explicit file path(s) directly, or create and "
                "obtain sign-off on a `changes/<slug>/` package first.",
                is_claude=is_claude,
            )
        for rel in prod_targets_tier0:
            if _is_structural_boundary(rel):
                if approved_fileplan_slugs:
                    slugs_str = ", ".join(f"`changes/{s}/`" for s in approved_fileplan_slugs)
                    return _deny(
                        is_agy,
                        f"Blocked (Tier 0 boundary): `{rel}` is a structural/irreversible boundary file not listed "
                        f"in the File Plan of approved {slugs_str}. If in scope, add `- [Modify] {rel}` (or `[Create]`) "
                        "to its `design.md`/`tasks.md` and inform the user of the scope update.",
                        is_claude=is_claude,
                    )
                return _deny(
                    is_agy,
                    f"Blocked (Tier 0 boundary): `{rel}` is a structural/irreversible boundary file "
                    "(migrations/SQL/schema/Terraform/Dockerfile/CI). Create a `changes/<slug>/` package "
                    "for human sign-off first.",
                    is_claude=is_claude,
                )

        dirty = _git_dirty_files(repo_root)
        # Current-turn non-failed edits (pruned on git commit against actual git dirty set)
        turn_edits: set[str] = set()
        if entries:
            for t_name, t_args in _iter_transcript_tool_calls(entries, only_current_turn=True, skip_failed=True):
                if _is_git_commit_call(t_name, t_args):
                    turn_edits = {f for f in turn_edits if dirty is not None and f in dirty}
                    continue
                for _, raw_p in _extract_edit_targets(t_name, t_args, cwd=cwd, repo_root=repo_root):
                    r = _resolve_rel(raw_p, cwd, repo_root)
                    if r and _is_production_source(r, allow_companion_configs=True):
                        turn_edits.add(r)

        # Primary Tier 0 source of truth: git dirty files minus session baseline snapshot
        touched: set[str] = set(turn_edits)
        if dirty is not None:
            srec = _read_receipt(gdir, sess_key) if sess_key else {}
            if sess_key and "baseline_dirty" not in srec:
                srec["baseline_dirty"] = sorted(dirty - turn_edits)
                _write_receipt(gdir, sess_key, srec)
            baseline = set(srec.get("baseline_dirty", []))
            for rel in dirty - baseline:
                if _is_production_source(rel, allow_companion_configs=True):
                    touched.add(rel)

        # Always merge receipts filtered by current dirty state (covers Codex headless / no-transcript sessions)
        for rk in (k for k in (turn_key, sess_key) if k):
            for r in _read_receipt(gdir, rk).get("touched_source_files", []):
                if dirty is None or r in dirty:
                    if _is_production_source(r, allow_companion_configs=True):
                        touched.add(r)

        projected = touched | set(prod_targets_tier0)
        if len(projected) > 1:
            files_list = ", ".join(sorted(projected))
            if approved_fileplan_slugs:
                slugs_str = ", ".join(f"`changes/{s}/`" for s in approved_fileplan_slugs)
                declared_u = approved_declared_union or set()
                unlisted_set = {p for p in prod_targets_tier0 if not _file_plan_matches(p, declared_u)} or set(prod_targets_tier0)
                unlisted = ", ".join(sorted(unlisted_set))
                return _deny(
                    is_agy,
                    f"Blocked (outside approved File Plan): {unlisted} is not listed in the File Plan of "
                    f"approved {slugs_str}. If in scope, add `- [Modify] <path>` to its `design.md` or `tasks.md` "
                    "and inform the user of the scope update.",
                    is_claude=is_claude,
                )
            if undeclared_slugs:
                slugs_str = ", ".join(f"`changes/{s}/`" for s in undeclared_slugs)
                return _deny(
                    is_agy,
                    f"Blocked (missing File Plan): active {slugs_str} declares no `## File Plan`, so edits are "
                    f"bounded to a single non-structural production file ({len(projected)} files touched: {files_list}). "
                    "Add a `## File Plan` section (`- [Modify] <path>` or a depth >= 2 narrow glob) to its `design.md` or `tasks.md`.",
                    is_claude=is_claude,
                )
            return _deny(
                is_agy,
                f"Blocked (Tier 0 single-file boundary): no approved `changes/<slug>/` covers this edit, "
                f"and this change touches {len(projected)} production source files ({files_list}). "
                "Create a `changes/<slug>/` package with proposal.md and tasks.md (you may omit delta specs "
                "with `skip_specs: true` for pure refactors) and obtain human sign-off before multi-file edits.",
                is_claude=is_claude,
            )

        for rk in (k for k in (turn_key, sess_key) if k):
            rec = _read_receipt(gdir, rk)
            rec["touched_source_files"] = sorted(projected)
            _write_receipt(gdir, rk, rec)
        return _allow(is_agy)

    # Rule 2: Managed repo with EMPTY active changes/ -> Tier 0 1-source-file boundary
    if not active:
        return _run_tier0_gate()

    # Rule 3: Active changes/<slug>/ exists -> enforce validation, same-turn lock, grandfathering, and File Plan scope
    legacy_stock = [ch for ch in active if ch.name not in same_turn_created and _is_legacy_stock_openspec(ch, repo_root)]
    gated = [ch for ch in active if ch not in legacy_stock]
    if not gated:
        check_leg = set(prod_targets_tier0) or set(prod_targets_strict)
        for ch in legacy_stock:
            declared_leg = _change_declared_files(ch)
            if (declared_leg and all(_file_plan_matches(p, declared_leg) for p in check_leg)) or (
                not declared_leg and _change_has_unchecked_tasks(ch)
            ):
                return _allow(is_agy)
        return _run_tier0_gate()

    prod_set = set(prod_targets_strict)
    blocking_errors: list[tuple[Path, str]] = []
    valid_declared: list[tuple[Path, set[str]]] = []
    grandfathered_undeclared: list[Path] = []
    valid_undeclared: list[Path] = []

    for ch in gated:
        if ch.name in same_turn_created:
            blocking_errors.append((
                ch,
                f"Blocked: `changes/{ch.name}/` was created or given new open decisions in this same turn. "
                "Halt and present the proposal/decisions for explicit human sign-off before editing product code.",
            ))
            continue
        errs = _validate_active_change(ch)
        if errs:
            blocking_errors.append((ch, f"Blocked: active `changes/{ch.name}/` is not approved/valid ({errs[0]})."))
        else:
            declared = _change_declared_files(ch)
            if declared:
                valid_declared.append((ch, declared))
            elif _is_grandfathered_change(ch, repo_root, meta_written_by_agent=(ch.name in same_turn_meta_written)):
                grandfathered_undeclared.append(ch)
            else:
                valid_undeclared.append(ch)

    # 1) Same-turn unapproved change or blocking error whose declared File Plan overlaps our targets denies immediately
    for ch, msg in blocking_errors:
        declared = _change_declared_files(ch)
        if ch.name in same_turn_created or (declared and any(_file_plan_matches(p, declared) for p in prod_set)):
            return _deny(is_agy, msg, is_claude=is_claude)

    # 2) Explicit File Plan match (exact or valid depth >= 2 narrow glob; supports multi-change union for cross-change batch edits)
    check_set = set(prod_targets_tier0) or prod_set
    approved_union: set[str] = set()
    for _, declared in valid_declared:
        approved_union.update(declared)
    for ch in legacy_stock:
        approved_union.update(_change_declared_files(ch))
    if approved_union and all(_file_plan_matches(p, approved_union) for p in check_set):
        return _allow(is_agy)

    # 3) Structural/irreversible boundaries ALWAYS require explicit exact File Plan declaration
    for rel in prod_targets_tier0:
        if _is_structural_boundary(rel):
            return _deny(
                is_agy,
                f"Blocked (structural boundary): `{rel}` must be explicitly declared (exact path, no wildcards) "
                f"in an approved change's File Plan (e.g. `- [Create] {rel}` or `- [Modify] {rel}` in "
                "`design.md`/`tasks.md`) before editing.",
                is_claude=is_claude,
            )

    # 4) Grandfathered undeclared changes (legacy stock OpenSpec or human-marked `legacy_unscoped: true`) with open tasks allow non-structural files
    for ch in grandfathered_undeclared + [c for c in legacy_stock if not _change_declared_files(c)]:
        if _change_has_unchecked_tasks(ch):
            return _allow(is_agy)

    # 5) Remaining blocking errors on active changes (prevents unapproved changes with File Plan from leaking into Tier 0)
    if blocking_errors:
        return _deny(is_agy, blocking_errors[0][1], is_claude=is_claude)

    # 6) H2: In-progress approved change WITH File Plan immediately denies even 1 unlisted production file (no Tier 0 leak)
    active_declared = [(ch, declared) for ch, declared in valid_declared if _change_has_unchecked_tasks(ch)]
    if active_declared and prod_targets_tier0:
        slugs_str = ", ".join(f"`changes/{ch.name}/`" for ch, _ in active_declared)
        unlisted = ", ".join(sorted(
            {p for p in prod_targets_tier0 if not any(_file_plan_matches(p, d) for _, d in active_declared)}
            or set(prod_targets_tier0)
        ))
        return _deny(
            is_agy,
            f"Blocked (outside approved File Plan): {unlisted} is not listed in the File Plan of "
            f"in-progress {slugs_str}. If in scope, add `- [Modify] <path>` (or a depth >= 2 narrow glob) "
            "to its `design.md` or `tasks.md` and inform the user of the scope update.",
            is_claude=is_claude,
        )

    # 7) H5: New undeclared changes (or finished File-Plan changes awaiting archive) fall back to Tier 0 single-file boundary
    approved_fp_slugs = [ch.name for ch, _ in valid_declared]
    approved_declared_union = set().union(*(d for _, d in valid_declared)) if valid_declared else set()
    undeclared_open = [ch.name for ch in valid_undeclared if _change_has_unchecked_tasks(ch)]
    return _run_tier0_gate(
        approved_fileplan_slugs=approved_fp_slugs or None,
        approved_declared_union=approved_declared_union,
        undeclared_slugs=undeclared_open or None,
    )


def main() -> int:
    is_agy = False
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        is_agy = _is_antigravity(payload)
        out = evaluate(payload)
        print(json.dumps(out))
    except Exception:
        if is_agy:
            print(json.dumps({"decision": "allow"}))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
