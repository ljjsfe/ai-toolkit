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
import ast
import errno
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
import time
import unicodedata
from pathlib import Path

EDIT_TOOLS = frozenset({
    "Edit", "MultiEdit", "Write", "NotebookEdit",
    "edit_file", "write_file",
    "write_to_file", "replace_file_content", "multi_replace_file_content",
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
    ".env.example", ".env.sample", ".env.template",
})
DOC_SUFFIXES = (".md", ".mdx", ".rst", ".adoc", ".diff", ".patch", ".log", ".out", ".err", ".csv", ".tsv", ".stamp")
BACKUP_SUFFIXES = (".bak", ".orig", ".tmp")
CAPTURE_SUFFIXES = (".log", ".out", ".err")
CAPTURE_ONLY_PROGS = frozenset({
    "pytest", "py.test", "unittest", "jest", "vitest", "mocha", "playwright", "cypress", "maestro",
    "cargo", "go", "npm", "pnpm", "yarn", "bun", "tsx", "make", "mvn", "gradle", "rspec", "phpunit",
    "mypy", "pyright", "tsc", "eslint", "ruff", "flake8", "pylint", "coverage",
    "git", "diff", "ls", "find", "rg", "grep", "ps", "env", "time", "wc", "du", "df",
})
EPHEMERAL_CLEANUP_DIRS = frozenset({
    ".pytest_cache", "__pycache__", ".mypy_cache", ".ruff_cache", ".tox", ".nox",
    ".venv", "venv", "node_modules", ".cache",
    ".next", ".nuxt", ".svelte-kit", ".parcel-cache", ".turbo",
    "htmlcov", ".eggs",
})
ROOT_BUILD_ARTIFACT_DIRS = frozenset({"dist", "build", "out", "target", "coverage"})
EPHEMERAL_GLOB_SUFFIXES = (".log", ".out", ".err", ".tmp", ".bak", ".orig", ".pyc", ".pyo", ".swp")
EPHEMERAL_ARTIFACT_BASENAME_RE = re.compile(
    r"^(?:\.coverage(?:\..+)?|coverage\.xml|cobertura\.xml|junit[^/]*\.xml|test-results[^/]*\.xml|report\.xml|\.ds_store|thumbs\.db)$",
    re.I,
)
CAPTURE_TXT_BASENAME_RE = re.compile(
    r"^(?:results|test[-_]?results|pytest[-_]?out|test[-_]?out|out|output|stdout|stderr|benchmark|profile)[^/]*\.txt$",
    re.I,
)
CONFIG_TXT_BASENAMES = frozenset({
    "cmakelists.txt", "robots.txt", "humans.txt", "security.txt", "llms.txt",
})
SCRATCH_TARGET_RE = re.compile(r"^(?:/dev/|/tmp/|/private/tmp/|/var/folders/|\$TMPDIR(?:/|$)|\$\{TMPDIR\}(?:/|$))")
CONTENT_WRITERS_RE = re.compile(r"^\s*(?:echo|printf|cat|tee)\b")
TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:test_[^/]+|[^/]+_test\.[^/]+|[^/]+\.(?:test|spec)\.[^/]+|[A-Za-z0-9_]+(?:Test|Tests|IT|Spec)\.[^/]+)$",
)
STRUCTURAL_BOUNDARY_RE = re.compile(
    r"(?:^|/)migrations/|\.sql$|(?:^|/)schema\.[^/]+$|\.tf(?:\.json|vars)?$|(?:^|/)Dockerfile[^/]*$|(?:^|/)\.github/workflows/",
    re.I,
)
CHANGE_PROPOSAL_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)/proposal\.md$")
CHANGE_ANY_ARTIFACT_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)(?:/|$)")
ARCHIVE_ANY_PATH_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/archive(?:/|$)")
CHANGE_DIR_PREFIX_RE = re.compile(r"^((?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+))(?:/|$)")
CHANGE_NON_LOCKING_ARTIFACT_RE = re.compile(
    r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)/(?:handoff\.md$|learnings\.md$|design\.md$|workers(?:/|$))"
)
CHANGE_META_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)/\.openspec\.yaml$")
CHANGE_DELTA_SPEC_RE = re.compile(r"^(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)/specs/(.+)/spec\.md$")
CHANGE_DELTA_SPECS_DIR_RE = re.compile(r"^(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)/specs(?:/(.+))?$")
LIVING_SPEC_PATH_RE = re.compile(r"^(?:openspec/)?specs/(?!changes(?:/|$)).+/spec\.md$")
LIVING_SPEC_DIR_RE = re.compile(r"^(?:openspec/)?specs(?:/(?!changes(?:/|$)).+)?$")
EMERGENCY_FILE_RE = re.compile(r"(?:^|/)\.harness/emergency(?:/|$)")
_CI_RE_CACHE: dict[re.Pattern[str], re.Pattern[str]] = {}


def _rx_search(pat: re.Pattern[str], text: str, ci: bool = False) -> re.Match[str] | None:
    if not ci:
        return pat.search(text)
    cpat = _CI_RE_CACHE.get(pat)
    if cpat is None:
        cpat = re.compile(pat.pattern, pat.flags | re.I)
        _CI_RE_CACHE[pat] = cpat
    return cpat.search(text)


def _rx_match(pat: re.Pattern[str], text: str, ci: bool = False) -> re.Match[str] | None:
    if not ci:
        return pat.match(text)
    cpat = _CI_RE_CACHE.get(pat)
    if cpat is None:
        cpat = re.compile(pat.pattern, pat.flags | re.I)
        _CI_RE_CACHE[pat] = cpat
    return cpat.match(text)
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
SHELL_PROGS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
HEREDOC_INTERPRETER_RE = re.compile(
    r"^\s*(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*)(?:(?:sudo|env|command|nohup|time|nice)\s+)*"
    r"(?:python(?:\d+(?:\.\d+)*)?|node|bash|sh|zsh|perl|ruby|php|osascript)\b"
)
_HEREDOC_OPENER_RE = re.compile(r"(?<!<)<<(-?)\s*(?!<)(['\"]?)([A-Za-z0-9_-]+)\2")
REDIRECT_RE = re.compile(r"""(?<![>=-])(?:&>>?|(?:[012])?(?:>>?|>\|\s*))\s*(?!&)(?:"([^"]+)"|'([^']+)'|([^\s|&;<>'"\)]+))""")
INPUT_REDIRECT_RE = re.compile(r"""(?<![<])<\s*(?![<&])(?:"([^"]+)"|'([^']+)'|([^\s|&;<>'"\)]+))""")

# Strict inline-script write detection (invoked ONLY on interpreter -c/-e/heredoc/scratch-script segments)
SCRIPT_WRITE_RE = re.compile(
    r"""\bopen\s*\([^)]*['"](?:[wax]\+?b?|r\+b?|rb\+)['"]|\.(?:write_text|write_bytes|unlink|touch)\s*\(|"""
    r"""\b(?:writeFileSync|writeFile|appendFileSync|appendFile|unlinkSync|rmSync|renameSync|copyFileSync|cpSync)\s*\(|"""
    r"""\b(?:os\.(?:remove|unlink|replace|rename)|shutil\.(?:rmtree|copyfile|copy2?|move|copytree)|fs\.(?:write|rm|unlink|rename|copyFile|cp))\s*\(|"""
    r"""\bchild_process\b|\b(?:execSync|spawnSync|execFileSync)\s*\("""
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

RECEIPT_TTL_SECONDS = 24 * 3600
EMERGENCY_MAX_TTL_SECONDS = 24 * 3600 + 60
TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024  # 4 MB tail window keeps 485 MB logs <30ms & <15 MB RSS


# ---- shell parsing helpers -----------------------------------------------------------------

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
        unq = _strip_quoted_text(ln)
        # Ignore comments after unquoted '#'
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
        # Replace heredoc markers on the opener line while keeping trailing redirects/args intact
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


def _split_segments_with_scopes(cmd: str) -> list[tuple[str, int, int, str]]:
    """Split shell command into (segment, enter_subshells, exit_subshells, sep_after) preserving subshell scopes."""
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
        # Count unbalanced leading '(' and trailing ')' in unquoted text
        while s.startswith("("):
            enters += 1
            s = s[1:].strip()
        while s.startswith("{") and (len(s) == 1 or s[1].isspace()):
            s = s[1:].strip()
        uq = _strip_quoted_text(s)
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


def _split_segments(cmd: str) -> list[str]:
    """Split a shell command on unquoted ;, |, ||, && and newlines (respecting quotes/escapes)."""
    return [seg for seg, _, _, _ in _split_segments_with_scopes(cmd) if seg]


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


def _find_targets_only_ephemeral(rest: list[str]) -> bool:
    """True when `find` filters strictly to cache/bytecode names (`__pycache__`, `*.pyc`, `.DS_Store`, `.coverage*`)."""
    roots: list[str] = []
    for t in rest:
        if t.startswith("-") or t in ("!", "(", ")"):
            break
        roots.append(t)
    for r in roots:
        low_r = r.lower().replace("\\", "/")
        if any(s in f"/{low_r}/" for s in ("/specs/", "/openspec/", "/changes/", "/.harness/")):
            return False
    names: list[str] = []
    i = 0
    while i < len(rest):
        if rest[i] in ("-name", "-iname") and i + 1 < len(rest):
            names.append(rest[i + 1])
            i += 2
            continue
        i += 1
    if not names:
        return False
    for nm in names:
        low = nm.strip().lower()
        if low in EPHEMERAL_CLEANUP_DIRS or low in (".ds_store", "thumbs.db", ".coverage", ".coverage.*"):
            continue
        if low.endswith((".pyc", ".pyo", ".egg-info")):
            continue
        if EPHEMERAL_ARTIFACT_BASENAME_RE.match(low):
            continue
        return False
    return True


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
        if _find_targets_only_ephemeral(rest):
            return []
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


def _git_subcommand_with_cwd(tokens: list[str], cwd: Path | None = None) -> tuple[str, list[str], Path | None] | None:
    if not tokens or Path(tokens[0]).name != "git":
        return None
    cur_cwd = cwd
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-C" and i + 1 < len(tokens):
            d = os.path.expanduser(tokens[i + 1])
            p = Path(d)
            cur_cwd = p if p.is_absolute() else ((cur_cwd / p) if cur_cwd is not None else p)
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            d = os.path.expanduser(tok[2:])
            p = Path(d)
            cur_cwd = p if p.is_absolute() else ((cur_cwd / p) if cur_cwd is not None else p)
            i += 1
            continue
        if tok in ("-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix"):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok, tokens[i + 1 :], cur_cwd
    return None


def _git_subcommand(tokens: list[str]) -> tuple[str, list[str]] | None:
    res = _git_subcommand_with_cwd(tokens)
    return (res[0], res[1]) if res else None


def _expand_tilde(target: str) -> str:
    if target == "~" or target.startswith("~/"):
        return os.path.expanduser(target)
    return target


def _not_scratch(target: str, cwd: Path | None = None, repo_root: Path | None = None) -> bool:
    if not target:
        return False
    expanded = _expand_tilde(target)
    if not expanded.startswith("$"):
        p = Path(expanded)
        if not p.is_absolute() and cwd is not None:
            p = cwd / p
        rp = _safe_resolve(p)
        if repo_root is not None and rp is not None:
            rr = _safe_resolve(repo_root)
            if rr is not None:
                try:
                    rp.relative_to(rr)
                    return True
                except ValueError:
                    pass
        if rp is not None and _find_managed_root_for_path(rp) is not None:
            return True
    return not SCRATCH_TARGET_RE.match(expanded)


def _effective_capture_prog(tokens: list[str]) -> str:
    """Resolve effective command name for output capture (handles `python3 -m pytest`, `uv run pytest`, `poetry run`, etc.)."""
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
    """True when redirecting stdout of a test/diagnostic command to a log/capture/non-config .txt file."""
    low = target.lower()
    if low.endswith(CAPTURE_SUFFIXES) and not CONTENT_WRITERS_RE.match(seg):
        return True
    if low.endswith(".txt") and not CONTENT_WRITERS_RE.match(seg):
        base = Path(low).name
        if base in CONFIG_TXT_BASENAMES or base.startswith(("requirements", "constraints")):
            return False
        norm_t = _norm_repo_rel(low)
        if any(s in f"/{norm_t}" for s in ("/specs/", "/openspec/", "/changes/", "/.harness/")):
            return False
        if _effective_capture_prog(tokens) in CAPTURE_ONLY_PROGS:
            return True
    return False


def _is_ephemeral_or_ignored_path(abs_p: Path, repo_root: Path | None) -> bool:
    """True for repo-relative cache/root-build/artifact paths or gitignored paths (never secret, structural, or git-tracked source)."""
    if _is_secret_path(str(abs_p)):
        return False
    rel_str = str(abs_p).replace("\\", "/")
    if repo_root is not None:
        rr = _safe_resolve(repo_root)
        ap = _safe_resolve(abs_p)
        if rr is not None and ap is not None:
            try:
                rel_str = ap.relative_to(rr).as_posix()
            except ValueError:
                rel_str = abs_p.name
        else:
            try:
                rel_str = abs_p.relative_to(repo_root).as_posix()
            except ValueError:
                rel_str = abs_p.name
    norm_rel = _norm_repo_rel(rel_str)
    if STRUCTURAL_BOUNDARY_RE.search(norm_rel):
        return False
    parts = [p for p in norm_rel.split("/") if p]
    if any(p.lower() in ("specs", "openspec", "changes", ".harness") for p in parts):
        return False
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_ephemeral_artifact"):
        try:
            if mod.is_ephemeral_artifact(norm_rel, repo_root=repo_root):
                return True
        except TypeError:
            if mod.is_ephemeral_artifact(norm_rel):
                return True
    if any(p in EPHEMERAL_CLEANUP_DIRS or p.endswith(".egg-info") for p in parts):
        return True
    is_root_build = bool(
        (parts and parts[0] in ROOT_BUILD_ARTIFACT_DIRS)
        or (len(parts) >= 3 and parts[0] in ("packages", "apps", "services") and parts[2] in ROOT_BUILD_ARTIFACT_DIRS)
    )
    if is_root_build:
        tracked = False
        if repo_root is not None and _safe_exists(repo_root / ".git"):
            try:
                rt = subprocess.run(
                    ["git", "ls-files", "--", norm_rel],
                    cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
                )
                tracked = bool(rt.returncode == 0 and rt.stdout.strip())
            except (OSError, subprocess.SubprocessError):
                tracked = False
        if not tracked:
            return True
    base = parts[-1] if parts else abs_p.name
    if EPHEMERAL_ARTIFACT_BASENAME_RE.match(base) or CAPTURE_TXT_BASENAME_RE.match(base) or base.lower().endswith((".pyc", ".pyo")):
        return True
    if repo_root is not None and _safe_exists(repo_root / ".git"):
        try:
            r = subprocess.run(
                ["git", "check-ignore", "-q", "--", str(abs_p)],
                cwd=repo_root, capture_output=True, check=False, timeout=2,
            )
            if r.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    return False


def _extract_cmd_substitutions(seg: str) -> list[str]:
    """Extract inner commands from unquoted `$(...)` command substitutions."""
    out: list[str] = []
    i, n = 0, len(seg)
    quote: str | None = None
    while i < n:
        ch = seg[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
                i += 1
                continue
        elif ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        elif ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "$" and i + 1 < n and seg[i + 1] == "(":
            depth = 1
            j = i + 2
            iq: str | None = None
            while j < n and depth > 0:
                c = seg[j]
                if iq:
                    if c == "\\" and iq == '"' and j + 1 < n:
                        j += 2
                        continue
                    if c == iq:
                        iq = None
                elif c in ("'", '"'):
                    iq = c
                elif c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                j += 1
            if depth == 0:
                inner = seg[i + 2 : j - 1].strip()
                if inner and not inner.startswith("mktemp"):
                    out.append(inner)
                i = j
                continue
        if ch == "`":
            j = i + 1
            while j < n:
                if seg[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if seg[j] == "`":
                    break
                j += 1
            if j < n and seg[j] == "`":
                inner = seg[i + 1 : j].strip()
                if inner and not inner.startswith("mktemp"):
                    out.append(inner)
                i = j + 1
                continue
        i += 1
    return out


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


def _eval_py_path_exprs(
    node: ast.AST, env: dict[str, str | None], loop_lists: dict[str, list[str]] | None = None
) -> list[str] | None:
    """Statically evaluate simple Python string / Path / os.path.join / `/` expressions (supporting loop vars)."""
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
    if not mode_str:
        return False
    return any(ch in mode_str for ch in ("w", "a", "x", "+"))


def _extract_python_ast_targets(
    code: str, cwd: Path | None = None, repo_root: Path | None = None
) -> list[tuple[str, str]] | None:
    """AST-based static write-target extractor for Python scripts (handles variables, loops, r+, shutil/os dst, /tmp)."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    env: dict[str, str | None] = {}
    loop_lists: dict[str, list[str]] = {}
    module_aliases: dict[str, str] = {}
    imported_fs_ops: dict[str, str] = {}
    cwd_dynamic = False
    out: list[tuple[str, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local_n = alias.asname or alias.name.split(".", 1)[0]
                module_aliases[local_n] = alias.name.split(".", 1)[0]
        elif isinstance(node, ast.ImportFrom) and node.module in ("os", "shutil", "io", "codecs", "subprocess", "fileinput"):
            for alias in node.names:
                local_n = alias.asname or alias.name
                imported_fs_ops[local_n] = f"{node.module}.{alias.name}"

    def _emit_py(mode: str, raw_p: str | None, src_for_dir: str | None = None) -> None:
        if raw_p is None:
            out.append((mode, "<inline-script-write>"))
            return
        p_exp = _expand_tilde(raw_p)
        if cwd_dynamic and not Path(p_exp).is_absolute() and not SCRATCH_TARGET_RE.match(p_exp):
            out.append((mode, "<inline-script-write>"))
            return
        abs_p = Path(p_exp) if Path(p_exp).is_absolute() else ((cwd / p_exp) if cwd is not None else Path(p_exp))
        if src_for_dir and (p_exp.endswith("/") or _safe_is_dir(abs_p)):
            dest_p = abs_p / Path(src_for_dir).name
            if _not_scratch(str(dest_p), cwd=cwd, repo_root=repo_root):
                out.append((mode, str(dest_p)))
            return
        if _not_scratch(str(abs_p), cwd=cwd, repo_root=repo_root):
            out.append((mode, str(abs_p) if cwd is not None else p_exp))

    def _check_call(call: ast.Call) -> None:
        nonlocal cwd_dynamic
        fn = call.func
        attr = fn.attr if isinstance(fn, ast.Attribute) else ""
        name = fn.id if isinstance(fn, ast.Name) else ""
        raw_mod = fn.value.id if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) else ""
        mod_name = module_aliases.get(raw_mod, raw_mod)

        if name in imported_fs_ops:
            imp_mod, imp_fn = imported_fs_ops[name].split(".", 1)
            mod_name = imp_mod
            attr = imp_fn

        # Builtin open(), io.open(), codecs.open()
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
                            _emit_py("update", lv)
                    else:
                        _emit_py("update", None)
                else:
                    _emit_py("update", None)
            return

        # os.open(path, flags): treat as write whenever O_WRONLY/O_RDWR/O_CREAT/O_TRUNC/O_APPEND or unknown flags
        if mod_name == "os" and attr == "open":
            is_ro = False
            if len(call.args) >= 2:
                f_node = call.args[1]
                if isinstance(f_node, ast.Attribute) and f_node.attr == "O_RDONLY":
                    is_ro = True
            if not is_ro:
                vals = _eval_py_path_exprs(call.args[0], env, loop_lists) if call.args else None
                if vals:
                    for lv in vals:
                        _emit_py("update", lv)
                else:
                    _emit_py("update", None)
            return

        # Path.open(...) / p.open('w') / (Path(...) / 'x').open(mode='w') — Opus P0-2 fix!
        if attr == "open" and isinstance(fn, ast.Attribute):
            mode_val = "r"
            if call.args:
                mode_val = _eval_py_path_expr(call.args[0], env)
            for kw in call.keywords:
                if kw.arg == "mode":
                    mode_val = _eval_py_path_expr(kw.value, env)
            if mode_val is None or _is_py_write_mode(mode_val):
                vals = _eval_py_path_exprs(fn.value, env, loop_lists)
                if vals:
                    for lv in vals:
                        _emit_py("update", lv)
                else:
                    _emit_py("update", None)
            return

        if mod_name == "os" and attr == "chdir":
            cwd_dynamic = True
            return

        if mod_name == "fileinput" and attr in ("input", "FileInput"):
            inplace = any(
                kw.arg == "inplace" and isinstance(kw.value, ast.Constant) and bool(kw.value.value)
                for kw in call.keywords
            )
            if inplace:
                if call.args:
                    vals = _eval_py_path_exprs(call.args[0], env, loop_lists)
                    if vals:
                        for lv in vals:
                            _emit_py("update", lv)
                    else:
                        _emit_py("update", None)
                else:
                    _emit_py("update", None)
            return

        if name in ("exec", "eval", "compile", "__import__"):
            _emit_py("update", None)
            return

        if name == "getattr" and len(call.args) >= 2:
            attr_s = _eval_py_path_expr(call.args[1], env)
            if attr_s is None or attr_s in ("write_text", "write_bytes", "open", "unlink", "remove", "replace", "rename", "copy", "copy2", "move", "rmtree", "system", "run", "Popen"):
                _emit_py("update", None)
            return

        if attr in ("write_text", "write_bytes", "unlink", "touch", "rmdir") and isinstance(fn, ast.Attribute):
            mode_op = "delete" if attr in ("unlink", "rmdir") else "update"
            vals = _eval_py_path_exprs(fn.value, env, loop_lists)
            if vals:
                for lv in vals:
                    _emit_py(mode_op, lv)
            else:
                _emit_py(mode_op, None)
            return

        if attr in ("remove", "unlink", "rmtree") and mod_name in ("os", "shutil", ""):
            if call.args:
                vals = _eval_py_path_exprs(call.args[0], env, loop_lists)
                if vals:
                    for lv in vals:
                        _emit_py("delete", lv)
                else:
                    _emit_py("delete", None)
            else:
                _emit_py("delete", None)
            return

        if attr in ("rename", "replace", "move", "copy", "copy2", "copyfile", "copytree"):
            if mod_name in ("os", "shutil") and len(call.args) >= 2:
                src_v = _eval_py_path_expr(call.args[0], env)
                dst_v = _eval_py_path_expr(call.args[1], env)
                if attr in ("rename", "replace", "move") and src_v:
                    _emit_py("delete", src_v)
                _emit_py("update", dst_v, src_for_dir=src_v)
            elif mod_name in ("os", "shutil"):
                _emit_py("update", None)
            elif attr in ("rename", "replace") and len(call.args) == 1 and isinstance(fn, ast.Attribute):
                # Path.replace(target) / Path.rename(target) — ignore str.replace(old, new) which takes >=2 args
                src_v = _eval_py_path_expr(fn.value, env)
                dst_v = _eval_py_path_expr(call.args[0], env)
                if src_v is not None:
                    _emit_py("delete", src_v)
                    _emit_py("update", dst_v, src_for_dir=src_v)
            return

        if (mod_name == "os" and attr == "system") or (mod_name == "subprocess" and attr in ("run", "Popen", "call", "check_call", "check_output")):
            sub_cwd = cwd
            for kw in call.keywords:
                if kw.arg == "cwd":
                    cv = _eval_py_path_expr(kw.value, env)
                    if cv is None:
                        _emit_py("update", None)
                        return
                    cp = Path(_expand_tilde(cv))
                    sub_cwd = cp if (cp.is_absolute() or cwd is None) else (cwd / cp)
            if call.args:
                cmd_val = _eval_py_path_expr(call.args[0], env)
                if cmd_val:
                    out.extend(_extract_shell_write_targets(cmd_val, cwd=sub_cwd, repo_root=repo_root, _depth=1))
                elif isinstance(call.args[0], (ast.List, ast.Tuple)):
                    parts = [_eval_py_path_expr(el, env) for el in call.args[0].elts]
                    if parts and all(isinstance(x, str) for x in parts):
                        joined_cmd = " ".join(shlex.quote(x) for x in parts if x is not None)
                        out.extend(_extract_shell_write_targets(joined_cmd, cwd=sub_cwd, repo_root=repo_root, _depth=1))
                    else:
                        _emit_py("update", None)
                else:
                    _emit_py("update", None)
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
            elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is not None:
                for sub in ast.walk(st.value):
                    if isinstance(sub, ast.Call):
                        _check_call(sub)
                env[st.target.id] = _eval_py_path_expr(st.value, env)
                loop_lists.pop(st.target.id, None)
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
    return out


def _extract_inline_script_targets(
    text: str, cwd: Path | None = None, repo_root: Path | None = None, is_python: bool = False
) -> list[tuple[str, str]]:
    """Extract write targets from an interpreter inline script or heredoc body (AST for Python, per-call regex otherwise)."""
    if is_python:
        ast_res = _extract_python_ast_targets(text, cwd=cwd, repo_root=repo_root)
        if ast_res is not None:
            return ast_res
    if not SCRIPT_WRITE_RE.search(text):
        return []
    out: list[tuple[str, str]] = []
    matched_spans: list[tuple[int, int]] = []
    for pat in SCRIPT_TWO_ARG_DEST_PATTERNS:
        for m in pat.finditer(text):
            matched_spans.append(m.span())
            src_p, dst_p = m.group(1), m.group(2)
            if dst_p:
                d_exp = _expand_tilde(dst_p)
                abs_d = Path(d_exp) if Path(d_exp).is_absolute() else ((cwd / d_exp) if cwd is not None else Path(d_exp))
                if src_p and (d_exp.endswith("/") or _safe_is_dir(abs_d)):
                    abs_d = abs_d / Path(src_p).name
                if _not_scratch(str(abs_d), cwd=cwd, repo_root=repo_root):
                    out.append(("update", str(abs_d) if cwd is not None else d_exp))
    for pat in SCRIPT_LITERAL_WRITE_PATTERNS:
        for m in pat.finditer(text):
            matched_spans.append(m.span())
            raw_p = m.group(1)
            if raw_p:
                p_exp = _expand_tilde(raw_p)
                abs_p = Path(p_exp) if Path(p_exp).is_absolute() else ((cwd / p_exp) if cwd is not None else Path(p_exp))
                if _not_scratch(str(abs_p), cwd=cwd, repo_root=repo_root):
                    out.append(("update", str(abs_p) if cwd is not None else p_exp))
    # Per-call check: any write call NOT covered by a literal match (e.g. `p.write_text(...)` after `/tmp/log`) is dynamic!
    for mw in SCRIPT_WRITE_RE.finditer(text):
        if not any(s <= mw.start() < e or mw.start() <= s < mw.end() for s, e in matched_spans):
            out.append(("update", "<inline-script-write>"))
            break
    if DYNAMIC_SCRIPT_WRITE_RE.search(text) and not any(t == "<inline-script-write>" for _, t in out):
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


def _expand_braces(pattern: str, limit: int = 128) -> list[str] | None:
    """Expand simple shell brace expressions `src/{a,b}.py` (returns None if expansion exceeds limit)."""
    m = re.search(r"\{([^{}]+,[^{}]+)\}", pattern)
    if not m:
        return [pattern]
    results = [pattern]
    while True:
        next_res: list[str] = []
        expanded_any = False
        for item in results:
            mb = re.search(r"\{([^{}]+,[^{}]+)\}", item)
            if not mb:
                next_res.append(item)
                continue
            expanded_any = True
            prefix = item[: mb.start()]
            suffix = item[mb.end() :]
            for opt in mb.group(1).split(","):
                next_res.append(prefix + opt + suffix)
                if len(next_res) > limit:
                    return None
        results = next_res
        if not expanded_any:
            return results


def _has_glob_meta(s: str) -> bool:
    return any(ch in s for ch in ("*", "?", "["))


_POSIX_CHAR_CLASSES = {
    "[:alpha:]": "A-Za-z",
    "[:lower:]": "a-z",
    "[:upper:]": "A-Z",
    "[:digit:]": "0-9",
    "[:alnum:]": "A-Za-z0-9",
    "[:xdigit:]": "0-9A-Fa-f",
    "[:word:]": "A-Za-z0-9_",
    "[:ascii:]": "\x00-\x7f",
    "[:graph:]": "!-~",
    "[:print:]": " -~",
    "[:punct:]": "!-/:-@\\[-`{-~",
}


def _expand_shell_glob(pat: str, eff_cwd: Path | None, limit: int = 200) -> list[str] | None:
    """Expand shell glob (including POSIX character classes like `[[:alpha:]]`) against disk (returns None if unexpandable or >limit)."""
    p_exp = _expand_tilde(pat)
    if "[:" in p_exp:
        for k, v in _POSIX_CHAR_CLASSES.items():
            if k in p_exp:
                p_exp = p_exp.replace(k, v)
        if re.search(r"\[:[a-z]+:\]", p_exp):
            return None
    full_pat = p_exp if os.path.isabs(p_exp) else (os.path.join(str(eff_cwd), p_exp) if eff_cwd is not None else p_exp)
    try:
        matches = sorted(glob.glob(full_pat, recursive=True))
    except OSError:
        return None
    if len(matches) > limit:
        return None
    return matches


def _walk_dir_files(dir_path: Path, limit: int = 200) -> list[Path] | None:
    """Walk all files under `dir_path` (returns None if count exceeds limit or unreadable)."""
    files: list[Path] = []
    try:
        for root_s, _dirs, fnames in os.walk(dir_path):
            for fn in sorted(fnames):
                files.append(Path(root_s) / fn)
                if len(files) > limit:
                    return None
    except OSError:
        return None
    return files


def _expand_shell_vars(raw: str, shell_vars: dict[str, str], loop_vars: dict[str, list[str]]) -> list[str]:
    """Expand known shell/loop variables inside a token; leave unknown vars with `$` intact."""
    m_exact = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", raw)
    if m_exact and m_exact.group(1) in loop_vars:
        return list(loop_vars[m_exact.group(1)])

    def _sub(m: re.Match[str]) -> str:
        v = m.group(1) or m.group(2)
        if v in shell_vars:
            return shell_vars[v]
        if v == "TMPDIR":
            return os.environ.get("TMPDIR", "/tmp")
        return m.group(0)

    expanded = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)", _sub, raw)
    return [expanded]


_BRACKET_ROUTE_DIR_SEG_RE = re.compile(
    r"^\[(?:\[)?(?:\.\.\.)?[A-Za-z_][A-Za-z0-9_]*(?:=[A-Za-z_][A-Za-z0-9_]*)?\]?\]$"
)
_BRACKET_ROUTE_LEAF_RE = re.compile(
    r"^\[(?:\[)?(?:\.\.\.)?[A-Za-z_][A-Za-z0-9_]*(?:=[A-Za-z_][A-Za-z0-9_]*)?\]?\]\."
    r"(?:tsx|ts|jsx|js|mjs|cjs|svelte|vue|astro|mdx)$",
    re.I,
)


def _is_literal_bracket_route(raw_p: str, base_cwd: Path | None) -> bool:
    """True ONLY for real Next.js/SvelteKit dynamic routes — NEVER shell `[...]` globs like `.en[v]` or `src/[ab].py`."""
    if "*" in raw_p or "?" in raw_p or "[" not in raw_p:
        return False
    p = Path(_expand_tilde(raw_p))
    if not p.is_absolute() and base_cwd is not None:
        p = base_cwd / p
    # 1) Exact literal path exists on disk via lstat (no glob expansion!)
    if _safe_exists(p):
        return True
    # 2) Non-existent new route: every segment containing `[` must be a pure framework route segment
    #    (never partial filename globs like `.[e]nv`, `[p]roposal.md`, `[D]ockerfile`, `[ab].py`, `[a-z].py`)
    #    AND must NOT expand to any existing file via shell globbing.
    parts = [seg for seg in raw_p.replace("\\", "/").split("/") if seg]
    if not parts:
        return False
    saw_bracket = False
    for idx, seg in enumerate(parts):
        if "[" not in seg and "]" not in seg:
            continue
        saw_bracket = True
        is_last = idx == len(parts) - 1
        if is_last:
            if not _BRACKET_ROUTE_LEAF_RE.match(seg):
                return False
        elif not _BRACKET_ROUTE_DIR_SEG_RE.match(seg):
            return False
    if not saw_bracket:
        return False
    return not _expand_shell_glob(raw_p, base_cwd)


def _extract_shell_write_targets(
    cmd: str,
    cwd: Path | None = None,
    repo_root: Path | None = None,
    _depth: int = 0,
    _scratch_scripts: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Extract (mode, resolved_target) pairs from shell redirects, file commands, wrappers, scripts, and CWD shifts."""
    if _depth > 3:
        return []
    out: list[tuple[str, str]] = []
    cleaned_cmd, heredocs = _parse_heredocs(cmd)
    hd_by_idx = {hd["idx"]: hd for hd in heredocs}
    scratch_scripts: dict[str, str] = dict(_scratch_scripts) if _scratch_scripts else {}
    created_scratch_paths: set[str] = set()

    cur_cwd: Path | None = cwd
    cwd_unknown = False
    dir_stack: list[tuple[Path | None, bool]] = []
    shell_vars: dict[str, str] = {}
    loop_vars: dict[str, list[str]] = {}
    scope_stack: list[tuple[Path | None, bool, list[tuple[Path | None, bool]], dict[str, str], dict[str, list[str]]]] = []

    def _resolve_with_cwd(raw_p: str, base_cwd: Path | None) -> Path:
        p = Path(_expand_tilde(raw_p))
        if p.is_absolute() or base_cwd is None:
            return p
        return base_cwd / p

    def _emit(
        mode: str,
        raw_t: str,
        base_cwd: Path | None,
        *,
        recurse_delete: bool = False,
        allow_secret_outside: bool = False,
    ) -> None:
        for cand in _expand_shell_vars(raw_t, shell_vars, loop_vars):
            if not cand:
                continue
            if cand == "__DYNAMIC__" or "$(" in cand or "`" in cand or ("$" in cand and not SCRATCH_TARGET_RE.match(cand)):
                out.append((mode, "<inline-script-write>"))
                continue
            cand_exp = _expand_tilde(cand)
            if cwd_unknown and not Path(cand_exp).is_absolute() and not SCRATCH_TARGET_RE.match(cand_exp):
                out.append((mode, "<inline-script-write>"))
                continue
            brace_items = _expand_braces(cand_exp)
            if brace_items is None:
                out.append((mode, "<inline-script-write>"))
                continue
            for b_item in brace_items:
                if _has_glob_meta(b_item) and not _is_literal_bracket_route(b_item, base_cwd):
                    if SCRATCH_TARGET_RE.match(b_item):
                        continue
                    matches = _expand_shell_glob(b_item, base_cwd)
                    if not matches:
                        # P1-4: `rm -f *.log` (unmatched glob on capture/temp suffix outside harness dirs) is not a bypass
                        low_b = b_item.lower().replace("\\", "/")
                        if (
                            mode == "delete"
                            and low_b.endswith(EPHEMERAL_GLOB_SUFFIXES)
                            and not any(s in f"/{low_b}" for s in ("/specs/", "/openspec/", "/changes/", "/.harness/", "/.env"))
                        ):
                            continue
                        out.append((mode, "<inline-script-write>"))
                        continue
                    for mp in matches:
                        _emit_concrete(mode, mp, base_cwd, recurse_delete=recurse_delete, allow_secret_outside=allow_secret_outside)
                else:
                    _emit_concrete(mode, b_item, base_cwd, recurse_delete=recurse_delete, allow_secret_outside=allow_secret_outside)
                    # Defense-in-depth (Opus P1-2 / Carbon P0-1): if a literal bracket path ALSO matches other files as a glob, emit them too
                    if _has_glob_meta(b_item):
                        lit_abs = str(_resolve_with_cwd(b_item, base_cwd))
                        for mp in _expand_shell_glob(b_item, base_cwd):
                            if str(_resolve_with_cwd(mp, base_cwd)) != lit_abs:
                                _emit_concrete(mode, mp, base_cwd, recurse_delete=recurse_delete, allow_secret_outside=allow_secret_outside)

    def _emit_concrete(
        mode: str,
        path_s: str,
        base_cwd: Path | None,
        *,
        recurse_delete: bool = False,
        allow_secret_outside: bool = False,
    ) -> None:
        abs_p = _resolve_with_cwd(path_s, base_cwd)
        abs_s = str(abs_p)
        keep = _not_scratch(abs_s, cwd=base_cwd, repo_root=repo_root)
        if not keep and not (allow_secret_outside and _is_secret_path(abs_s)):
            return
        # Opus P0-1: Never skip deleting a secret path (`.env`, `*.pem`) just because it is in `.gitignore`!
        if mode == "delete" and not _is_secret_path(abs_s) and _is_ephemeral_or_ignored_path(abs_p, repo_root):
            return
        out.append((mode, abs_s if base_cwd is not None or Path(path_s).is_absolute() else path_s))
        if recurse_delete and _safe_is_dir(abs_p):
            children = _walk_dir_files(abs_p)
            if children is None:
                out.append((mode, "<inline-script-write>"))
            else:
                for ch in children:
                    out.append((mode, str(ch)))

    def _is_standard_archive_mv(prog_name: str, expanded_srcs: list[str], dest_abs: Path, base_cwd: Path | None) -> bool:
        """True when `mv`/`git mv` moves a single active change package intact into `<changes_root>/archive/...`."""
        if prog_name != "mv" or len(expanded_srcs) != 1:
            return False
        src_abs = _resolve_with_cwd(expanded_srcs[0], base_cwd)
        rr = repo_root if repo_root is not None else _find_managed_root_for_path(src_abs)
        if rr is None:
            return False
        ci_loc = _is_case_insensitive_fs(rr)
        src_rel = _resolve_rel(str(src_abs), base_cwd or rr, rr, case_insensitive=ci_loc)
        dst_rel = _resolve_rel(str(dest_abs), base_cwd or rr, rr, case_insensitive=ci_loc)
        if not src_rel or not dst_rel:
            return False
        m_src = re.match(r"^((?:openspec/|specs/)?changes)/(?!archive(?:/|$))([^/]+)$", src_rel, re.I if ci_loc else 0)
        if not m_src:
            return False
        ch_root = m_src.group(1)
        return bool(re.match(rf"^{re.escape(ch_root)}/archive(?:/[^/]+)?$", dst_rel, re.I if ci_loc else 0))

    def _emit_copy_or_move(
        prog_name: str,
        srcs: list[str],
        dest_raw: str,
        base_cwd: Path | None,
        *,
        is_recursive: bool = False,
        is_symlink: bool = False,
    ) -> None:
        dest_cands = _expand_shell_vars(dest_raw, shell_vars, loop_vars)
        if len(dest_cands) != 1:
            out.append(("update", "<inline-script-write>"))
            return
        dest_s = dest_cands[0]
        if dest_s == "__DYNAMIC__" or "$(" in dest_s or "`" in dest_s or ("$" in dest_s and not SCRATCH_TARGET_RE.match(dest_s)):
            out.append(("update", "<inline-script-write>"))
            return
        if cwd_unknown and not Path(_expand_tilde(dest_s)).is_absolute() and not SCRATCH_TARGET_RE.match(dest_s):
            out.append(("update", "<inline-script-write>"))
            return
        dest_exp = _expand_tilde(dest_s)
        # Opus P0-1: Expand shell globs in destination path (`cp README.md .[e]nv`, `mv README.md .en[v]`, `cp README.md .en?`, `install ... .en[v]`)
        if _has_glob_meta(dest_exp) and not _is_literal_bracket_route(dest_exp, base_cwd):
            d_matches = _expand_shell_glob(dest_exp, base_cwd)
            if d_matches is None:
                out.append(("update", "<inline-script-write>"))
                return
            if d_matches:
                for dm in d_matches:
                    _emit_concrete("update", dm, base_cwd, allow_secret_outside=True)
                dest_exp = d_matches[-1]
            else:
                out.append(("update", "<inline-script-write>"))
        dest_abs = _resolve_with_cwd(dest_exp, base_cwd)
        dest_is_dir_hint = dest_exp.endswith("/") or dest_exp in (".", "..") or len(srcs) > 1 or _safe_is_dir(dest_abs)

        # Expand globs/braces in srcs
        expanded_srcs: list[str] = []
        for s_raw in srcs:
            for s_v in _expand_shell_vars(s_raw, shell_vars, loop_vars):
                b_list = _expand_braces(_expand_tilde(s_v))
                if b_list is None:
                    out.append(("update", "<inline-script-write>"))
                    return
                for bi in b_list:
                    if _has_glob_meta(bi):
                        ms = _expand_shell_glob(bi, base_cwd)
                        if ms:
                            expanded_srcs.extend(ms)
                        else:
                            expanded_srcs.append(bi)
                    else:
                        expanded_srcs.append(bi)

        if _is_standard_archive_mv(prog_name, expanded_srcs, dest_abs, base_cwd):
            # Standard archive move (`mv changes/<slug> changes/archive/YYYY-MM-DD-<slug>`):
            # emit mode='archive' so open [DEC-NN] is still blocked, while intact `.openspec.yaml` metadata moves cleanly!
            src_abs = _resolve_with_cwd(expanded_srcs[0], base_cwd)
            out.append(("archive", str(src_abs)))
            return

        if prog_name == "mv":
            for src in expanded_srcs:
                _emit("delete", src, base_cwd, recurse_delete=True)

        if is_symlink:
            for src in expanded_srcs:
                link_path = (dest_abs / Path(src).name) if dest_is_dir_hint else dest_abs
                link_parent = link_path.parent
                sym_target = Path(_expand_tilde(src))
                resolved_target = sym_target if sym_target.is_absolute() else (link_parent / sym_target)
                if _is_secret_path(str(resolved_target)):
                    out.append(("update", str(resolved_target)))
            _emit("update", dest_exp, base_cwd)
            return

        if dest_is_dir_hint:
            if _not_scratch(str(dest_abs), cwd=base_cwd, repo_root=repo_root):
                out.append(("update", str(dest_abs)))
            for src in expanded_srcs:
                src_abs = _resolve_with_cwd(src, base_cwd)
                if _safe_is_dir(src_abs) and (is_recursive or prog_name in ("mv", "rsync")):
                    base_dst = dest_abs if (src in (".", "./") or src.endswith(("/.", "/"))) else (dest_abs / src_abs.name if _safe_is_dir(dest_abs) else dest_abs)
                    children = _walk_dir_files(src_abs)
                    if children is None:
                        out.append(("update", "<inline-script-write>"))
                    else:
                        for ch in children:
                            rel_ch = ch.relative_to(src_abs)
                            _emit_concrete("update", str(base_dst / rel_ch), base_cwd)
                elif is_recursive and not _safe_is_file(src_abs):
                    if _not_scratch(str(dest_abs), cwd=base_cwd, repo_root=repo_root):
                        out.append(("update", "<inline-script-write>"))
                else:
                    src_name = Path(src).name
                    if src_name and src_name not in (".", ".."):
                        _emit_concrete("update", str(dest_abs / src_name), base_cwd, allow_secret_outside=True)
        else:
            if len(expanded_srcs) == 1:
                src = expanded_srcs[0]
                src_abs = _resolve_with_cwd(src, base_cwd)
                if _safe_is_dir(src_abs) and (is_recursive or prog_name in ("mv", "rsync")):
                    children = _walk_dir_files(src_abs)
                    if children is None:
                        out.append(("update", "<inline-script-write>"))
                    else:
                        for ch in children:
                            rel_ch = ch.relative_to(src_abs)
                            _emit_concrete("update", str(dest_abs / rel_ch), base_cwd, allow_secret_outside=True)
                    _emit_concrete("update", str(dest_abs), base_cwd, allow_secret_outside=True)
                    return
                if is_recursive and not _safe_is_file(src_abs):
                    _emit_concrete("update", str(dest_abs), base_cwd, allow_secret_outside=True)
                    if _not_scratch(str(dest_abs), cwd=base_cwd, repo_root=repo_root):
                        out.append(("update", "<inline-script-write>"))
                    return
            _emit_concrete("update", str(dest_abs), base_cwd, allow_secret_outside=True)

    for seg, enters, exits, _sep in _split_segments_with_scopes(cleaned_cmd):
        for _ in range(enters):
            scope_stack.append((cur_cwd, cwd_unknown, list(dir_stack), dict(shell_vars), dict(loop_vars)))
        has_env_cwd = False
        saved_env_cwd: Path | None = None
        try:
            if not seg:
                continue

            # Track `for var in items...`
            m_for = re.match(r"^\s*for\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\s+(.+)$", seg)
            if m_for:
                vname = m_for.group(1)
                raw_items = _shlex_tokens(m_for.group(2))
                exp_items: list[str] = []
                for it in raw_items:
                    for iv in _expand_shell_vars(it, shell_vars, loop_vars):
                        bl = _expand_braces(_expand_tilde(iv))
                        if bl is None:
                            exp_items.append("<inline-script-write>")
                        else:
                            for bi in bl:
                                if _has_glob_meta(bi):
                                    ms = _expand_shell_glob(bi, cur_cwd)
                                    exp_items.extend(ms if ms else [bi])
                                else:
                                    exp_items.append(bi)
                loop_vars[vname] = exp_items
                continue

            # Track PURE variable assignment segments ONLY (never swallow env-prefixed commands like `LC_ALL=C sed ...` — Opus P0-1!)
            if not REDIRECT_RE.search(_strip_quoted_text(seg)):
                assign_toks = _shlex_tokens(re.sub(r"<<HEREDOC_\d+", " ", seg))
                idx_a = 0
                is_builtin_assign = False
                if assign_toks and assign_toks[0] in ("export", "local", "declare", "readonly", "typeset"):
                    is_builtin_assign = True
                    idx_a = 1
                    while idx_a < len(assign_toks) and assign_toks[idx_a].startswith("-"):
                        idx_a += 1
                rem_a = assign_toks[idx_a:]
                if rem_a and all(
                    re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t) or (is_builtin_assign and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", t))
                    for t in rem_a
                ):
                    for tok_a in rem_a:
                        if "=" not in tok_a:
                            continue
                        vname, _, rhs_val = tok_a.partition("=")
                        if re.match(r"^(?:\$\(\s*mktemp(?:\s+[^)]*)?\)|`\s*mktemp(?:\s+[^`]*)`)$", rhs_val.strip()):
                            shell_vars[vname] = "/tmp/__mktemp__"
                        elif "$(" not in rhs_val and "`" not in rhs_val:
                            exp_v = _expand_shell_vars(rhs_val, shell_vars, loop_vars)[0]
                            if "$" not in exp_v or SCRATCH_TARGET_RE.match(exp_v):
                                shell_vars[vname] = _expand_tilde(exp_v)
                            else:
                                shell_vars[vname] = "__DYNAMIC__"
                        else:
                            shell_vars[vname] = "__DYNAMIC__"
                            for sub_cmd in _extract_cmd_substitutions(rhs_val):
                                out.extend(_extract_shell_write_targets(sub_cmd, cwd=cur_cwd, repo_root=repo_root, _depth=_depth + 1, _scratch_scripts=scratch_scripts))
                    continue

            # Extract heredoc placeholders attached to this segment
            seg_hd_ids = re.findall(r"<<HEREDOC_(\d+)", seg)
            seg_clean_hd = re.sub(r"<<HEREDOC_\d+", " ", seg)

            # Recursively inspect unquoted `$(...)` command substitutions inside this segment
            for sub_cmd in _extract_cmd_substitutions(seg_clean_hd):
                out.extend(_extract_shell_write_targets(sub_cmd, cwd=cur_cwd, repo_root=repo_root, _depth=_depth + 1, _scratch_scripts=scratch_scripts))

            unquoted = _strip_quoted_text(seg_clean_hd)
            # Strip unquoted redirections to identify command tokens first
            seg_no_redir = seg_clean_hd
            redir_matches: list[tuple[re.Match[str], str]] = []
            for m in REDIRECT_RE.finditer(seg_clean_hd):
                if m.start() < len(unquoted) and unquoted[m.start()] == " ":
                    continue
                target = m.group(1) or m.group(2) or m.group(3) or ""
                redir_matches.append((m, target))
            for m, _ in reversed(redir_matches):
                seg_no_redir = seg_no_redir[: m.start()] + " " + seg_no_redir[m.end() :]

            input_redirs: list[str] = []
            uq2 = _strip_quoted_text(seg_no_redir)
            in_matches: list[re.Match[str]] = []
            for m_in in INPUT_REDIRECT_RE.finditer(seg_no_redir):
                if m_in.start() < len(uq2) and uq2[m_in.start()] == " ":
                    continue
                in_t = m_in.group(1) or m_in.group(2) or m_in.group(3) or ""
                if in_t:
                    input_redirs.append(in_t)
                    in_matches.append(m_in)
            for m_in in reversed(in_matches):
                seg_no_redir = seg_no_redir[: m_in.start()] + " " + seg_no_redir[m_in.end() :]

            # Handle `env [-i] -C <dir> <cmd>` / `env --chdir=<dir> <cmd>` working directory override for this segment only
            raw_seg_toks = _shlex_tokens(seg_no_redir)
            saved_env_cwd: Path | None = None
            has_env_cwd = False
            for idx_ev, rt in enumerate(raw_seg_toks):
                if Path(rt).name == "env":
                    j_ev = idx_ev + 1
                    while j_ev < len(raw_seg_toks) and raw_seg_toks[j_ev].startswith("-"):
                        opt_ev = raw_seg_toks[j_ev]
                        if opt_ev == "-C" and j_ev + 1 < len(raw_seg_toks):
                            saved_env_cwd = cur_cwd
                            has_env_cwd = True
                            cur_cwd = _resolve_with_cwd(raw_seg_toks[j_ev + 1], cur_cwd)
                            break
                        if opt_ev.startswith("--chdir=") and len(opt_ev) > 8:
                            saved_env_cwd = cur_cwd
                            has_env_cwd = True
                            cur_cwd = _resolve_with_cwd(opt_ev.split("=", 1)[1], cur_cwd)
                            break
                        if opt_ev in ("-u", "-S") and j_ev + 1 < len(raw_seg_toks):
                            j_ev += 2
                            continue
                        j_ev += 1
                    break
            seg_cwd = cur_cwd
            tokens = _strip_env_and_sudo(raw_seg_toks)
            prog = Path(tokens[0]).name if tokens else ""
            rest = tokens[1:] if tokens else []

            # 1. Process redirections (> / >> / >| / &>)
            seg_env_vars = dict(shell_vars)
            for rt in raw_seg_toks:
                m_kv = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", rt)
                if not m_kv:
                    break
                val_kv = m_kv.group(2)
                if "$(" not in val_kv and "`" not in val_kv:
                    seg_env_vars[m_kv.group(1)] = _expand_tilde(_expand_shell_vars(val_kv, seg_env_vars, loop_vars)[0])
            for _m, target in redir_matches:
                for exp_t in _expand_shell_vars(target, seg_env_vars, loop_vars):
                    if not exp_t:
                        continue
                    exp_tilde = _expand_tilde(exp_t)
                    # Capture scratch scripts created by heredoc or echo/printf for later interpreter inspection
                    if SCRATCH_TARGET_RE.match(exp_tilde) and not _not_scratch(exp_tilde, cwd=seg_cwd, repo_root=repo_root):
                        created_scratch_paths.add(exp_tilde)
                        if seg_hd_ids:
                            scratch_scripts[exp_tilde] = "\n".join(hd_by_idx[i]["body"] for i in seg_hd_ids if i in hd_by_idx)
                        elif prog in ("echo", "printf") and rest:
                            scratch_scripts[exp_tilde] = " ".join(rest)
                        continue
                    if _is_output_capture_redirect(seg_clean_hd, tokens, exp_tilde):
                        continue
                    _emit("update", exp_t, seg_cwd, allow_secret_outside=True)

            # 2. Interpreter heredocs attached to this segment (evaluated at exact cur_cwd!)
            for hd_id in seg_hd_ids:
                hd = hd_by_idx.get(hd_id)
                if hd and HEREDOC_INTERPRETER_RE.match(hd["opener"]):
                    if prog in SHELL_PROGS:
                        out.extend(_extract_shell_write_targets(hd["body"], cwd=cur_cwd, repo_root=repo_root, _depth=_depth + 1, _scratch_scripts=scratch_scripts))
                    else:
                        is_py = prog.startswith("python") or bool(re.search(r"\bpython(?:\d+(?:\.\d+)*)?\b", hd["opener"]))
                        out.extend(_extract_inline_script_targets(hd["body"], cwd=cur_cwd, repo_root=repo_root, is_python=is_py))

            # 3. Handle CWD mutations (cd / pushd / popd)
            if prog == "cd":
                pos_cd = _non_flag_args(rest)
                if not pos_cd:
                    cur_cwd = Path.home()
                    cwd_unknown = False
                else:
                    raw_d = pos_cd[0]
                    cands = _expand_shell_vars(raw_d, shell_vars, loop_vars)
                    d = cands[0] if len(cands) == 1 else "__DYNAMIC__"
                    if d in ("-", "__DYNAMIC__") or "$" in d or "$(" in d or "`" in d or _has_glob_meta(d):
                        cwd_unknown = True
                    else:
                        cur_cwd = _resolve_with_cwd(d, cur_cwd)
                        cwd_unknown = False
                continue
            if prog == "pushd":
                dir_stack.append((cur_cwd, cwd_unknown))
                pos_pd = _non_flag_args(rest)
                if pos_pd:
                    cands = _expand_shell_vars(pos_pd[0], shell_vars, loop_vars)
                    d = cands[0] if len(cands) == 1 else "__DYNAMIC__"
                    if d in ("-", "__DYNAMIC__") or "$" in d or "$(" in d or "`" in d or _has_glob_meta(d):
                        cwd_unknown = True
                    else:
                        cur_cwd = _resolve_with_cwd(d, cur_cwd)
                        cwd_unknown = False
                continue
            if prog == "popd":
                if dir_stack:
                    cur_cwd, cwd_unknown = dir_stack.pop()
                else:
                    cwd_unknown = True
                continue

            # 4. Nested shell scripts (bash -c, eval, find -exec)
            for nested in _extract_nested_shell_scripts(tokens):
                out.extend(_extract_shell_write_targets(nested, cwd=cur_cwd, repo_root=repo_root, _depth=_depth + 1, _scratch_scripts=scratch_scripts))

            if not tokens:
                continue

            # 5. Command-specific write targets
            if prog == "tee":
                for t in _non_flag_args(rest):
                    if t != "-" and not t.lower().endswith(CAPTURE_SUFFIXES):
                        _emit("update", t, cur_cwd)
            elif prog in ("rm", "unlink", "truncate"):
                is_rec = prog == "rm" and any(
                    t in ("-r", "-R", "--recursive") or (t.startswith("-") and not t.startswith("--") and ("r" in t[1:] or "R" in t[1:]))
                    for t in rest
                )
                for t in _non_flag_args(rest):
                    _emit("delete", t, cur_cwd, recurse_delete=is_rec or prog == "rm", allow_secret_outside=True)
            elif prog == "touch":
                for t in _non_flag_args(rest):
                    _emit("create", t, cur_cwd)
            elif prog in ("cp", "mv", "ln", "install", "rsync"):
                target_dir: str | None = None
                pos: list[str] = []
                is_rec = prog == "rsync"
                is_sym = False
                after_dd = False
                idx_r = 0
                while idx_r < len(rest):
                    tok = rest[idx_r]
                    if not after_dd and tok == "--":
                        after_dd = True
                        idx_r += 1
                        continue
                    if not after_dd and tok in ("-t", "--target-directory") and idx_r + 1 < len(rest):
                        target_dir = rest[idx_r + 1]
                        idx_r += 2
                        continue
                    if not after_dd and tok.startswith("--target-directory="):
                        target_dir = tok.split("=", 1)[1]
                        idx_r += 1
                        continue
                    if not after_dd and prog == "install" and tok in ("-m", "-o", "-g", "-S") and idx_r + 1 < len(rest):
                        idx_r += 2
                        continue
                    if not after_dd and tok.startswith("-") and tok != "-":
                        if tok in ("--recursive", "--archive") or (not tok.startswith("--") and any(c in tok[1:] for c in ("r", "R", "a"))):
                            is_rec = True
                        if prog == "ln" and (tok == "--symbolic" or (not tok.startswith("--") and "s" in tok[1:])):
                            is_sym = True
                        idx_r += 1
                        continue
                    pos.append(tok)
                    idx_r += 1
                if target_dir is not None and pos:
                    _emit_copy_or_move(prog, pos, target_dir if target_dir.endswith("/") else target_dir + "/", cur_cwd, is_recursive=is_rec, is_symlink=is_sym)
                elif len(pos) >= 2:
                    _emit_copy_or_move(prog, pos[:-1], pos[-1], cur_cwd, is_recursive=is_rec, is_symlink=is_sym)
            elif prog == "tar":
                is_extract = False
                tar_dir = cur_cwd
                idx_t = 0
                while idx_t < len(rest):
                    tok = rest[idx_t]
                    if tok in ("-C", "--directory") and idx_t + 1 < len(rest):
                        tar_dir = _resolve_with_cwd(rest[idx_t + 1], cur_cwd)
                        idx_t += 2
                        continue
                    if tok.startswith("--directory="):
                        tar_dir = _resolve_with_cwd(tok.split("=", 1)[1], cur_cwd)
                        idx_t += 1
                        continue
                    if tok in ("-x", "--extract") or (tok.startswith("-") and not tok.startswith("--") and "x" in tok[1:]) or (idx_t == 0 and not tok.startswith("-") and "x" in tok):
                        is_extract = True
                    idx_t += 1
                if is_extract and (tar_dir is None or _not_scratch(str(tar_dir), cwd=cur_cwd, repo_root=repo_root)):
                    out.append(("update", "<inline-script-write>"))
            elif prog in ("ed", "ex", "vi", "vim", "nvim"):
                files_ed: list[str] = []
                idx_e = 0
                while idx_e < len(rest):
                    tok = rest[idx_e]
                    if tok in ("-p", "-c", "--cmd", "-u", "-i", "-S") and idx_e + 1 < len(rest):
                        idx_e += 2
                        continue
                    if tok.startswith(("-", "+")):
                        idx_e += 1
                        continue
                    files_ed.append(tok)
                    idx_e += 1
                for f in files_ed:
                    _emit("update", f, cur_cwd)
            elif prog == "curl":
                for idx_t, t in enumerate(rest):
                    if t in ("-o", "--output") and idx_t + 1 < len(rest):
                        dest = rest[idx_t + 1]
                        if dest != "-":
                            _emit("update", dest, cur_cwd)
                    elif t.startswith("--output="):
                        dest = t.split("=", 1)[1]
                        if dest and dest != "-":
                            _emit("update", dest, cur_cwd)
            elif prog == "wget":
                for idx_t, t in enumerate(rest):
                    if t in ("-O", "--output-document") and idx_t + 1 < len(rest):
                        dest = rest[idx_t + 1]
                        if dest != "-":
                            _emit("update", dest, cur_cwd)
                    elif t.startswith("--output-document="):
                        dest = t.split("=", 1)[1]
                        if dest and dest != "-":
                            _emit("update", dest, cur_cwd)
            elif prog == "dd":
                for t in rest:
                    if t.startswith("of=") and len(t) > 3:
                        _emit("update", t[3:], cur_cwd)
            elif prog == "patch":
                patch_inputs = list(input_redirs)
                pos_files: list[str] = []
                patch_cwd = cur_cwd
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
                    if t == "-d" and idx_t + 1 < len(rest):
                        patch_cwd = _resolve_with_cwd(rest[idx_t + 1], cur_cwd)
                        skip_next = True
                        continue
                    if t in ("-p", "-o", "-r", "-F", "-b", "-B", "-Y", "-z", "-g", "-V"):
                        skip_next = True
                        continue
                    if t.startswith("-"):
                        continue
                    pos_files.append(t)
                extracted: list[str] = []
                for p_in in patch_inputs:
                    extracted.extend(_targets_from_patch_file(p_in, cur_cwd))
                if pos_files:
                    for t in pos_files[:1]:
                        _emit("update", t, patch_cwd)
                elif extracted:
                    for t in extracted:
                        _emit("update", t, patch_cwd)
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
                            _emit("update", t, cur_cwd)
                elif prog == "ruby":
                    rb_exprs = [rest[i + 1] for i, t in enumerate(rest) if t in ("-e", "-E") and i + 1 < len(rest)]
                    for expr in rb_exprs:
                        if re.search(r"\b(?:File\.(?:write|binwrite|open|delete|unlink|rename|truncate)|IO\.write|FileUtils\.)", expr):
                            rb_paths = re.findall(
                                r"""\b(?:File\.(?:write|binwrite|open|delete|unlink|truncate)|IO\.write|FileUtils\.(?:rm|rm_rf|rm_f|touch))\s*\(?\s*['"]([^'"]+)['"]""",
                                expr,
                            )
                            if rb_paths:
                                for rp in rb_paths:
                                    _emit("update", rp, cur_cwd, allow_secret_outside=True)
                            else:
                                out.append(("update", "<inline-script-write>"))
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
                            _emit("update", t, cur_cwd)
            elif prog == "unzip":
                uz_dir = seg_cwd
                for idx_u, t in enumerate(rest):
                    if t == "-d" and idx_u + 1 < len(rest):
                        uz_dir = _resolve_with_cwd(rest[idx_u + 1], seg_cwd)
                        break
                if uz_dir is None or _not_scratch(str(uz_dir), cwd=seg_cwd, repo_root=repo_root):
                    out.append(("update", "<inline-script-write>"))
            elif prog == "find":
                if "-delete" in rest and not _find_targets_only_ephemeral(rest):
                    f_roots = [t for t in rest if not t.startswith("-") and t not in ("!", "(", ")")]
                    cand_roots = f_roots[:1] if f_roots else ["."]
                    for fr in cand_roots:
                        fr_abs = _resolve_with_cwd(fr, seg_cwd)
                        if _not_scratch(str(fr_abs), cwd=seg_cwd, repo_root=repo_root) and not _is_ephemeral_or_ignored_path(fr_abs, repo_root):
                            out.append(("delete", "<inline-script-write>"))
            elif prog in ("ruff", "eslint", "prettier", "gofmt", "black", "isort"):
                has_write = (
                    (prog in ("black", "isort") and not any(t in ("--check", "--diff") for t in rest))
                    or (prog == "ruff" and "format" in rest and not any(t in ("--check", "--diff") for t in rest))
                    or any(t in ("--fix", "--unsafe-fixes", "--write", "-w") for t in rest)
                )
                if has_write:
                    pos = [t for t in _non_flag_args(rest) if t not in ("check", "format")]
                    if pos:
                        for t in pos:
                            _emit("update", t, seg_cwd)
                    else:
                        out.append(("update", "<inline-script-write>"))
            elif prog in ("sed", "gsed"):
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
                            _emit("update", t, cur_cwd)
            elif prog == "git":
                sub = _git_subcommand_with_cwd(tokens, cur_cwd)
                if sub:
                    sub_name, sub_args, git_cwd = sub
                    if sub_name == "rm":
                        for t in _non_flag_args(sub_args):
                            _emit("delete", t, git_cwd, recurse_delete=True)
                    elif sub_name == "mv":
                        pos = _non_flag_args(sub_args)
                        if len(pos) >= 2:
                            _emit_copy_or_move("mv", pos[:-1], pos[-1], git_cwd, is_recursive=True)
                    elif sub_name == "apply":
                        patch_targets: list[str] = []
                        for p_in in (*_non_flag_args(sub_args), *input_redirs):
                            patch_targets.extend(_targets_from_patch_file(p_in, git_cwd))
                        if patch_targets:
                            for t in patch_targets:
                                _emit("update", t, git_cwd)
                        else:
                            out.append(("update", "<inline-script-write>"))
                    elif sub_name == "checkout":
                        if "--" in sub_args:
                            dd = sub_args.index("--")
                            for t in sub_args[dd + 1 :]:
                                _emit("update", t, git_cwd)
                        elif not any(t in ("-b", "-B", "--orphan") for t in sub_args):
                            pos_co = _non_flag_args(sub_args)
                            if len(pos_co) >= 2:
                                for t in pos_co[1:]:
                                    _emit("update", t, git_cwd)
                    elif sub_name == "restore":
                        pos_rs: list[str] = []
                        idx_rs = 0
                        after_dd = False
                        while idx_rs < len(sub_args):
                            tok = sub_args[idx_rs]
                            if not after_dd and tok == "--":
                                after_dd = True
                                idx_rs += 1
                                continue
                            if not after_dd and tok in ("-s", "--source") and idx_rs + 1 < len(sub_args):
                                idx_rs += 2
                                continue
                            if not after_dd and tok.startswith("-"):
                                idx_rs += 1
                                continue
                            pos_rs.append(tok)
                            idx_rs += 1
                        for t in pos_rs:
                            _emit("update", t, git_cwd)

            # 6. Inline script writes ONLY for actual interpreter inline invocations
            if _is_interpreter_inline_segment(tokens):
                code_str = seg_clean_hd
                if prog.startswith("python"):
                    for idx_c, tok in enumerate(rest):
                        if (tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:])) and idx_c + 1 < len(rest):
                            code_str = rest[idx_c + 1]
                            break
                out.extend(_extract_inline_script_targets(code_str, cwd=cur_cwd, repo_root=repo_root, is_python=prog.startswith("python")))
            elif INTERPRETER_PROGS_RE.match(prog) or prog in SHELL_PROGS:
                # 7. Executing a scratch script (`/tmp/fix.py`, `/tmp/fix.sh`, `/var/folders/...`)
                script_arg: str | None = None
                idx_s = 0
                while idx_s < len(rest):
                    tok = rest[idx_s]
                    if tok in ("-m", "-c", "-e", "-E", "-r", "-W", "-X", "-O", "-I"):
                        if tok in ("-m", "-c", "-e", "-E", "-r"):
                            script_arg = None
                            break
                        idx_s += 2
                        continue
                    if tok.startswith("-"):
                        idx_s += 1
                        continue
                    script_arg = tok
                    break
                if script_arg:
                    for sa in _expand_shell_vars(script_arg, shell_vars, loop_vars):
                        sa_exp = _expand_tilde(sa)
                        if Path(sa_exp).name in ("spec_check.py", "check_indexes.py"):
                            continue
                        if not SCRATCH_TARGET_RE.match(sa_exp):
                            continue
                        # Carbon P0-1: Only scan scripts genuinely outside repo_root (or freshly created in scratch),
                        # never repo-internal scripts inside a /tmp git worktree or isolated HOME!
                        if sa_exp not in created_scratch_paths and _not_scratch(sa_exp, cwd=cur_cwd, repo_root=repo_root):
                            continue
                        script_text: str | None = scratch_scripts.get(sa_exp)
                        if script_text is None:
                            sp = Path(sa_exp)
                            if _safe_is_file(sp):
                                try:
                                    if sp.stat().st_size <= 2_000_000:
                                        script_text = sp.read_text(encoding="utf-8", errors="replace")
                                except OSError:
                                    script_text = None
                        if script_text is not None:
                            if prog in SHELL_PROGS:
                                out.extend(_extract_shell_write_targets(script_text, cwd=cur_cwd, repo_root=repo_root, _depth=_depth + 1, _scratch_scripts=scratch_scripts))
                            else:
                                out.extend(_extract_inline_script_targets(script_text, cwd=cur_cwd, repo_root=repo_root, is_python=prog.startswith("python")))
                        elif sa_exp in created_scratch_paths:
                            out.append(("update", "<inline-script-write>"))
        finally:
            if has_env_cwd:
                cur_cwd = saved_env_cwd
            for _ in range(exits):
                if scope_stack:
                    cur_cwd, cwd_unknown, dir_stack, shell_vars, loop_vars = scope_stack.pop()

    # Final safety pass on unexpanded `$` targets
    normalized_out: list[tuple[str, str]] = []
    for m_op, tgt in out:
        if "$" in tgt and not SCRATCH_TARGET_RE.match(tgt):
            normalized_out.append((m_op, "<inline-script-write>"))
        else:
            normalized_out.append((m_op, tgt))
    return normalized_out


def _is_force_push_to_protected(cmd: str, repo_root: Path, cwd: Path | None = None) -> bool:
    """Return True when `git push` force-pushes, deletes, or mirrors main/master (including combined -fu / HEAD / -C)."""
    marked, _ = _parse_heredocs(cmd)
    for raw_seg in _split_segments(marked):
        seg = _strip_subshell_parens(raw_seg)
        tokens = _strip_env_and_sudo(_shlex_tokens(seg))
        sub = _git_subcommand_with_cwd(tokens, cwd or repo_root)
        if not sub or sub[0] != "push":
            continue
        rest = sub[1]
        git_root = _find_repo_root(sub[2]) if sub[2] is not None else repo_root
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
            if is_force_flag and _git_current_branch(git_root) in ("main", "master"):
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
            if dest == "HEAD" and _git_current_branch(git_root) in ("main", "master"):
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


def _eval_js_str_expr(expr: str, js_vars: dict[str, str]) -> str | None:
    """Evaluate simple JS string literals, template literals (without ${}), variables, and `+` concatenations."""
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
            if not m_id:
                return None
            vname = m_id.group(0)
            if vname not in js_vars:
                return None
            parts.append(js_vars[vname])
            i += len(vname)
        while i < n and s[i].isspace():
            i += 1
        if i < n:
            if s[i] == "+":
                i += 1
            else:
                return None
    return "".join(parts) if parts else None


def _collect_js_vars(raw_code: str) -> dict[str, str]:
    """Collect simple `const|let|var name = <string expr>` bindings in Codex exec JS snippets."""
    js_vars: dict[str, str] = {}
    for m in re.finditer(r"\b(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=", raw_code):
        vname = m.group(1)
        pos = m.end()
        # Read RHS up to unquoted `;` or newline (respecting multiline backticks)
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
        rhs = raw_code[pos:end].strip()
        val = _eval_js_str_expr(rhs, js_vars)
        if val is not None:
            js_vars[vname] = val
    return js_vars


def _extract_js_string_field(obj_raw: str, keys: tuple[str, ...], js_vars: dict[str, str] | None = None) -> str | None:
    key_pat = "|".join(re.escape(k) for k in keys)
    m = re.search(rf"""(?:["']?(?:{key_pat})["']?)\s*:\s*""", obj_raw)
    if not m:
        return None
    # Scan RHS expression until top-level `,` or `}`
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
    if not rhs:
        return None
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


def _extract_balanced_call_arg(text: str, start_idx: int) -> str | None:
    """Extract the full argument expression inside `fn(...)` starting right after `(`."""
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


def _extract_codex_exec_calls(raw_code: object) -> list[tuple[str, object]]:
    """Parse Codex Code Mode `exec` JS calls (dot & bracket notation, variables, `+` concat, backticks, workdir)."""
    if not isinstance(raw_code, str) or "tools" not in raw_code:
        return []
    js_vars = _collect_js_vars(raw_code)
    calls: list[tuple[str, object]] = []
    # Match tools.exec_command(...), tools['apply_patch'](...), and dynamic tools[expr](...)
    call_pat = re.compile(
        r"""\btools(?:\.(exec_command|apply_patch|write_stdin)|\[\s*(['"`])(exec_command|apply_patch|write_stdin)\2\s*\]|\[\s*([^\]]+)\s*\])\s*\("""
    )
    for m in call_pat.finditer(raw_code):
        sub_name = m.group(1) or m.group(3)
        dyn_key = m.group(4)
        if not sub_name and dyn_key:
            eval_k = _eval_js_str_expr(dyn_key, js_vars)
            if eval_k in ("exec_command", "apply_patch", "write_stdin"):
                sub_name = eval_k
            else:
                calls.append(("exec_command", {"cmd": "echo x > $CODEX_DYNAMIC_TOOL"}))
                continue
        if not sub_name:
            continue
        arg_expr = _extract_balanced_call_arg(raw_code, m.end())
        if not arg_expr:
            continue
        if arg_expr.startswith("{"):
            try:
                parsed_obj = json.loads(arg_expr)
                if sub_name == "write_stdin":
                    ch = str(parsed_obj.get("chars") or "").strip()
                    if ch:
                        calls.append(("exec_command", {"cmd": ch}))
                else:
                    calls.append((sub_name, parsed_obj))
                continue
            except json.JSONDecodeError:
                pass
            wd = _extract_js_string_field(arg_expr, ("workdir", "cwd", "Cwd"), js_vars)
            if sub_name == "exec_command":
                val = _extract_js_string_field(arg_expr, ("cmd", "command"), js_vars)
                if val is not None:
                    obj: dict[str, str] = {"cmd": val}
                    if wd:
                        obj["workdir"] = wd
                    calls.append(("exec_command", obj))
                else:
                    calls.append(("exec_command", {"cmd": "echo x > $CODEX_DYNAMIC_CMD"}))
            elif sub_name == "write_stdin":
                val = _extract_js_string_field(arg_expr, ("chars",), js_vars)
                if val and val.strip():
                    calls.append(("exec_command", {"cmd": val.strip()}))
            elif sub_name == "apply_patch":
                val = _extract_js_string_field(arg_expr, ("patch", "input"), js_vars)
                if val is not None:
                    calls.append(("apply_patch", {"patch": val}))
                else:
                    calls.append(("exec_command", {"cmd": "echo x > $CODEX_DYNAMIC_PATCH"}))
        else:
            eval_arg = _eval_js_str_expr(arg_expr, js_vars)
            if eval_arg is not None:
                if sub_name == "apply_patch":
                    calls.append(("apply_patch", eval_arg))
                elif sub_name == "exec_command":
                    calls.append(("exec_command", {"cmd": eval_arg}))
                elif sub_name == "write_stdin" and eval_arg.strip():
                    calls.append(("exec_command", {"cmd": eval_arg.strip()}))
            else:
                calls.append(("exec_command", {"cmd": "echo x > $CODEX_DYNAMIC_ARG"}))
    return calls


def _tool_cwd(parsed: object, base_cwd: Path | None) -> Path | None:
    """Resolve tool-level `workdir` / `Cwd` / `cwd` relative to `base_cwd`."""
    if not isinstance(parsed, dict):
        return base_cwd
    for k in ("workdir", "Cwd", "cwd"):
        raw = parsed.get(k)
        if isinstance(raw, str) and raw.strip():
            p = Path(_expand_tilde(raw.strip()))
            if p.is_absolute() or base_cwd is None:
                return p
            return base_cwd / p
    return base_cwd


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


def _extract_shell_commands_with_cwd(name: str, args: object, base_cwd: Path | None = None) -> list[tuple[str, Path | None]]:
    if name == "exec":
        cmds: list[tuple[str, Path | None]] = []
        for sub_name, sub_args in _extract_codex_exec_calls(args):
            cmds.extend(_extract_shell_commands_with_cwd(sub_name, sub_args, base_cwd=base_cwd))
        return cmds
    parsed = _parse_args(args)
    eff_cwd = _tool_cwd(parsed, base_cwd)
    if name in EXEC_TOOLS:
        cmd = _command_of(parsed)
        return [(cmd, eff_cwd)] if cmd else []
    if _is_mcp_run_checks(name) and isinstance(parsed, dict):
        raw_cmds = parsed.get("commands")
        if isinstance(raw_cmds, str):
            try:
                raw_cmds = json.loads(raw_cmds)
            except json.JSONDecodeError:
                raw_cmds = []
        out_cmds: list[tuple[str, Path | None]] = []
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
                out_cmds.append((cstr, c_cwd))
        return out_cmds
    if _is_mcp_apply_edits(name) and isinstance(parsed, dict) and not _is_truthy_flag(parsed.get("dryRun")):
        vcmd = parsed.get("verify")
        if isinstance(vcmd, str) and vcmd.strip():
            return [(vcmd, eff_cwd)]
    return []


def _extract_shell_commands(name: str, args: object) -> list[str]:
    return [c for c, _ in _extract_shell_commands_with_cwd(name, args)]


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
    eff_cwd = _tool_cwd(parsed, cwd)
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
                raw_p = item["path"].strip()
                if eff_cwd is not None and not Path(_expand_tilde(raw_p)).is_absolute():
                    raw_p = str(eff_cwd / raw_p)
                out.append((mode, raw_p))
        vcmd = parsed.get("verify")
        if isinstance(vcmd, str) and vcmd.strip():
            out.extend(_extract_shell_write_targets(vcmd, cwd=eff_cwd, repo_root=repo_root))
        return out
    if _is_mcp_run_checks(name):
        out = []
        for cmd, cmd_cwd in _extract_shell_commands_with_cwd(name, parsed, base_cwd=cwd):
            out.extend(_extract_shell_write_targets(cmd, cwd=cmd_cwd, repo_root=repo_root))
        return out
    if name == "apply_patch":
        patch_text = _patch_text_of(parsed)
        return [
            (
                {"Add": "create", "Update": "update", "Delete": "delete", "Move": "create"}.get(op1 or op2, "update"),
                str(eff_cwd / path.strip()) if (eff_cwd is not None and not Path(_expand_tilde(path.strip())).is_absolute()) else path.strip(),
            )
            for op1, op2, path in PATCH_FILE_RE.findall(patch_text)
        ]
    if name in EDIT_TOOLS and isinstance(parsed, dict):
        if parsed.get("ArtifactMetadata"):
            return []
        mode = "create" if name in ("Write", "write_file", "write_to_file") else "update"
        return [
            (mode, parsed[k].strip())
            for k in ("file_path", "path", "Path", "TargetFile", "target_file", "notebook_path")
            if isinstance(parsed.get(k), str) and parsed[k].strip()
        ]
    if name in EXEC_TOOLS:
        cmd = _command_of(parsed)
        return _extract_shell_write_targets(cmd, cwd=eff_cwd, repo_root=repo_root) if cmd else []
    return []


def _open_dec_ids(text: str) -> set[str]:
    return set(re.findall(r"\[DEC-[A-Z0-9-]+\]", "\n".join(ln for ln in text.splitlines() if UNCHECKED_DEC_RE.match(ln))))


def _checked_dec_ids(text: str) -> set[str]:
    return set(re.findall(r"\[DEC-[A-Z0-9-]+\]", "\n".join(ln for ln in text.splitlines() if CHECKED_DEC_RE.match(ln))))


def _adds_unchecked_dec(
    name: str,
    args: object,
    existing_text: str = "",
    target_rel: str = "",
    cwd: Path | None = None,
    repo_root: Path | None = None,
) -> bool:
    if name == "exec":
        return any(_adds_unchecked_dec(sn, sa, existing_text, target_rel, cwd, repo_root) for sn, sa in _extract_codex_exec_calls(args))
    if target_rel:
        ok, after_text = _simulate_file_edit(name, args, existing_text, target_rel, cwd=cwd, repo_root=repo_root, allow_static_heredoc=True)
        if ok:
            return bool(_open_dec_ids(after_text) - _open_dec_ids(existing_text))
    parsed = _parse_args(args)
    if name in ("Write", "write_file", "write_to_file") and isinstance(parsed, dict):
        content = parsed.get("content") or parsed.get("Content") or parsed.get("CodeContent") or ""
        return isinstance(content, str) and bool(UNCHECKED_DEC_RE.search(content))
    if name in ("Edit", "MultiEdit", "edit_file", "replace_file_content", "multi_replace_file_content") and isinstance(parsed, dict):
        pairs = [
            (str(parsed.get("old_string") or parsed.get("Target") or parsed.get("TargetContent") or ""),
             str(parsed.get("new_string") or parsed.get("Replacement") or parsed.get("ReplacementContent") or ""))
        ]
        for ed in (parsed.get("Edits") or parsed.get("edits") or parsed.get("ReplacementChunks") or []):
            if isinstance(ed, dict):
                pairs.append((
                    str(ed.get("Target") or ed.get("old_string") or ed.get("TargetContent") or ""),
                    str(ed.get("Replacement") or ed.get("new_string") or ed.get("ReplacementContent") or ""),
                ))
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


def _checks_off_or_deletes_dec(
    name: str,
    args: object,
    existing_text: str,
    existed_on_disk: bool = True,
    target_rel: str = "",
    cwd: Path | None = None,
    repo_root: Path | None = None,
) -> bool:
    """True when this edit pre-checks a new proposal's [DEC-NN], checks off [DEC-NN], or removes open [DEC-NN] (full-file simulated)."""
    if name == "exec":
        return any(
            _checks_off_or_deletes_dec(sn, sa, existing_text, existed_on_disk, target_rel, cwd, repo_root)
            for sn, sa in _extract_codex_exec_calls(args)
        )
    old_open = _open_dec_ids(existing_text) if existed_on_disk else set()
    old_checked = _checked_dec_ids(existing_text) if existed_on_disk else set()
    ok, after_text = _simulate_file_edit(
        name, args, existing_text if existed_on_disk else "", target_rel,
        cwd=cwd, repo_root=repo_root, allow_static_heredoc=True,
    )
    if ok:
        if not existed_on_disk:
            return bool(CHECKED_DEC_RE.search(after_text))
        new_open = _open_dec_ids(after_text)
        new_checked = _checked_dec_ids(after_text)
        return bool(old_open - new_open) or bool(new_checked - old_checked)
    # Fail-closed when opaque shell/patch/ambiguous edit touches a proposal with open decisions or creates one
    if old_open or not existed_on_disk:
        return True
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
    """Parse flat key: value YAML (exact-case keys, shared with spec_check.parse_simple_yaml_text)."""
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "parse_simple_yaml_text"):
        return dict(mod.parse_simple_yaml_text(text))
    data: dict[str, object] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip()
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


def _protected_meta_key_anomalies(text: str) -> str | None:
    """Detect duplicate or non-lowercase protected keys (legacy_unscoped/max_deltas/created) that could trick parsers."""
    counts: dict[str, int] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, _ = line.partition(":")
        key = key.strip()
        low = key.lower()
        if low in ("legacy_unscoped", "max_deltas", "created"):
            if key != low:
                return f"non-lowercase protected key `{key}`"
            counts[low] = counts.get(low, 0) + 1
            if counts[low] > 1:
                return f"duplicate protected key `{low}`"
    return None


def _apply_patch_to_text(
    patch_text: str, existing_text: str, target_rel: str, cwd: Path | None, repo_root: Path | None
) -> tuple[bool, str]:
    """Simulate an apply_patch section targeting `target_rel` in memory; fail-closed on Move-to or ambiguous/unmatched hunks."""
    sections: list[tuple[str, str, list[str]]] = []
    cur_op = ""
    cur_rel = ""
    cur_lines: list[str] = []
    saw_move_for_target = False
    ci = _is_case_insensitive_fs(repo_root) if repo_root is not None else False
    for ln in patch_text.splitlines():
        m = PATCH_FILE_RE.match(ln)
        if m:
            op = m.group(1) or m.group(2)
            raw_p = m.group(3).strip()
            rel = _resolve_rel(raw_p, cwd, repo_root, case_insensitive=ci) if (cwd and repo_root) else _norm_repo_rel(raw_p)
            if op == "Move":
                if rel == target_rel or cur_rel == target_rel or (ci and rel and rel.casefold() == target_rel.casefold()):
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

    matched = [s for s in sections if s[1] == target_rel or (ci and s[1].casefold() == target_rel.casefold())]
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
                elif cur.count(old_block) == 1:
                    cur = cur.replace(old_block, new_block, 1)
                else:
                    return False, ""
    return True, cur


def _extract_static_heredoc_overwrite(
    cmd: str, target_rel: str, cwd: Path | None, repo_root: Path | None
) -> tuple[bool, str]:
    """If `cmd` is a single static `cat <<'EOF' > <target_rel>` overwrite, return (True, body); else (False, '')."""
    cleaned, heredocs = _parse_heredocs(cmd)
    if len(heredocs) != 1:
        return False, ""
    hd = heredocs[0]
    segs = _split_segments(cleaned)
    # Allow leading `mkdir -p ... && cat <<'EOF' > target` (Opus P2)
    non_mkdir = [s for s in segs if not re.match(r"^\s*(?:mkdir\b|true\b|:\s*$)", _strip_subshell_parens(s))]
    if len(non_mkdir) != 1:
        return False, ""
    seg = _strip_subshell_parens(re.sub(r"<<HEREDOC_\d+", " ", non_mkdir[0]))
    toks = _strip_env_and_sudo(_shlex_tokens(REDIRECT_RE.sub(" ", seg)))
    if not toks or Path(toks[0]).name != "cat":
        return False, ""
    if ">>" in _strip_quoted_text(seg):
        return False, ""
    redirs = [rm.group(1) or rm.group(2) or rm.group(3) or "" for rm in REDIRECT_RE.finditer(seg)]
    if len(redirs) != 1:
        return False, ""
    ci = _is_case_insensitive_fs(repo_root) if repo_root is not None else False
    rel = _resolve_rel(redirs[0], cwd, repo_root, case_insensitive=ci) if (cwd and repo_root) else _norm_repo_rel(redirs[0])
    if rel != target_rel and not (ci and rel and rel.casefold() == target_rel.casefold()):
        return False, ""
    body = hd["body"]
    if not hd["quote"] and ("$(" in body or "`" in body):
        return False, ""
    return True, body


def _replace_with_optional_window(
    cur: str,
    t_s: str,
    r_s: str,
    rep_all: bool,
    start_line: object = None,
    end_line: object = None,
) -> tuple[bool, str]:
    """Perform exact (optionally 1-based line-windowed) replacement; fail-closed on missing or ambiguous match."""
    if not t_s:
        return False, ""
    has_bounds = start_line is not None or end_line is not None
    if has_bounds:
        lines = cur.splitlines(keepends=True)
        try:
            lo = max(0, int(start_line) - 1) if start_line is not None else 0
            hi = min(len(lines), int(end_line)) if end_line is not None else len(lines)
        except (TypeError, ValueError):
            return False, ""
        if lo > hi:
            return False, ""
        prefix = "".join(lines[:lo])
        window = "".join(lines[lo:hi])
        suffix = "".join(lines[hi:])
        cnt = window.count(t_s)
        if cnt == 0:
            # agy-fast auto-recovers drift if target is globally unique; otherwise fail-closed
            if cur.count(t_s) == 1:
                return True, cur.replace(t_s, r_s, 1)
            return False, ""
        if not rep_all and cnt > 1:
            return False, ""
        new_win = window.replace(t_s, r_s) if rep_all else window.replace(t_s, r_s, 1)
        return True, prefix + new_win + suffix
    cnt = cur.count(t_s)
    if cnt == 0:
        return False, ""
    if not rep_all and cnt > 1:
        return False, ""
    return True, cur.replace(t_s, r_s) if rep_all else cur.replace(t_s, r_s, 1)


def _simulate_file_edit(
    name: str,
    args: object,
    existing_text: str,
    target_rel: str,
    cwd: Path | None = None,
    repo_root: Path | None = None,
    allow_static_heredoc: bool = False,
) -> tuple[bool, str]:
    """Simulate a tool edit against `existing_text` in memory; returns (ok, after_text), fail-closed if opaque/ambiguous."""
    ci = _is_case_insensitive_fs(repo_root) if repo_root is not None else False
    if name == "exec":
        cur = existing_text
        touched = False
        for sn, sa in _extract_codex_exec_calls(args):
            sub_targets = _extract_edit_targets(sn, sa, cwd=cwd, repo_root=repo_root)
            if not any(
                (r := (_resolve_rel(rt, cwd, repo_root, case_insensitive=ci) if (cwd and repo_root) else _norm_repo_rel(rt))) == target_rel
                or (ci and r and r.casefold() == target_rel.casefold())
                for _, rt in sub_targets
            ):
                continue
            ok, cur = _simulate_file_edit(sn, sa, cur, target_rel, cwd=cwd, repo_root=repo_root, allow_static_heredoc=allow_static_heredoc)
            if not ok:
                return False, ""
            touched = True
        return (True, cur) if touched else (False, "")
    parsed = _parse_args(args)
    eff_cwd = _tool_cwd(parsed, cwd)
    if name in ("Write", "write_file", "write_to_file") and isinstance(parsed, dict):
        content = parsed.get("content") if "content" in parsed else (parsed.get("Content") if "Content" in parsed else parsed.get("CodeContent"))
        if not isinstance(content, str):
            return False, ""
        if _is_truthy_flag(parsed.get("Append")):
            return True, existing_text + content
        return True, content
    if name in ("Edit", "MultiEdit", "edit_file", "replace_file_content", "multi_replace_file_content") and isinstance(parsed, dict):
        cur = existing_text
        default_rep_all = name == "edit_file"
        specs: list[tuple[str, str, bool, object, object]] = []
        raw_edits = parsed.get("Edits") or parsed.get("edits") or parsed.get("ReplacementChunks")
        if isinstance(raw_edits, list) and raw_edits:
            for ed in raw_edits:
                if isinstance(ed, dict):
                    t_s = ed.get("Target") if "Target" in ed else (ed.get("old_string") if "old_string" in ed else ed.get("TargetContent"))
                    r_s = ed.get("Replacement") if "Replacement" in ed else (ed.get("new_string") if "new_string" in ed else ed.get("ReplacementContent"))
                    if not isinstance(t_s, str) or not isinstance(r_s, str):
                        return False, ""
                    rep_all = default_rep_all or _is_truthy_flag(ed.get("replace_all") or ed.get("replaceAll") or ed.get("AllowMultiple"))
                    specs.append((t_s, r_s, rep_all, ed.get("StartLine", ed.get("startLine")), ed.get("EndLine", ed.get("endLine"))))
        else:
            t_s = parsed.get("old_string") if "old_string" in parsed else (parsed.get("Target") if "Target" in parsed else parsed.get("TargetContent"))
            r_s = parsed.get("new_string") if "new_string" in parsed else (parsed.get("Replacement") if "Replacement" in parsed else parsed.get("ReplacementContent"))
            if not isinstance(t_s, str) or not isinstance(r_s, str):
                return False, ""
            rep_all = default_rep_all or _is_truthy_flag(parsed.get("replace_all") or parsed.get("replaceAll") or parsed.get("AllowMultiple"))
            specs.append((t_s, r_s, rep_all, parsed.get("StartLine", parsed.get("startLine")), parsed.get("EndLine", parsed.get("endLine"))))
        for t_s, r_s, rep_all, sl, el in specs:
            ok, cur = _replace_with_optional_window(cur, t_s, r_s, rep_all, sl, el)
            if not ok:
                return False, ""
        return True, cur
    if _is_mcp_apply_edits(name) and isinstance(parsed, dict):
        vcmd = parsed.get("verify")
        if isinstance(vcmd, str) and vcmd.strip():
            for _, rt in _extract_shell_write_targets(vcmd, cwd=eff_cwd, repo_root=repo_root):
                r = _resolve_rel(rt, eff_cwd, repo_root, case_insensitive=ci) if (eff_cwd and repo_root) else _norm_repo_rel(rt)
                if r == target_rel or (ci and r and r.casefold() == target_rel.casefold()):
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
            rel = _resolve_rel(ed["path"], eff_cwd, repo_root, case_insensitive=ci) if (eff_cwd and repo_root) else _norm_repo_rel(ed["path"])
            if rel != target_rel and not (ci and rel and rel.casefold() == target_rel.casefold()):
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
                    if not isinstance(t_s, str) or not isinstance(r_s, str):
                        return False, ""
                    rep_all = _is_truthy_flag(h.get("replaceAll"))
                    ok, cur = _replace_with_optional_window(cur, t_s, r_s, rep_all, h.get("startLine"), h.get("endLine"))
                    if not ok:
                        return False, ""
        return (True, cur) if touched else (False, "")
    if name == "apply_patch":
        return _apply_patch_to_text(_patch_text_of(parsed), existing_text, target_rel, eff_cwd, repo_root)
    if allow_static_heredoc and name in EXEC_TOOLS:
        cmd = _command_of(parsed)
        if cmd:
            return _extract_static_heredoc_overwrite(cmd, target_rel, eff_cwd, repo_root)
    return False, ""


def _meta_tamper_violation(
    name: str, args: object, existing_text: str, target_rel: str, cwd: Path | None = None, repo_root: Path | None = None
) -> str | None:
    """Return deny reason if tool call modifies protected `.openspec.yaml` keys or writes `.openspec.yaml` via shell."""
    ok, after_text = _simulate_file_edit(name, args, existing_text, target_rel, cwd=cwd, repo_root=repo_root, allow_static_heredoc=False)
    if not ok:
        return (
            f"Blocked: cannot modify `{target_rel}` via shell or unanalyzable/ambiguous patch/edit; "
            "use a structured edit tool (`Edit`/`Write`) to update `phase:` or `skip_specs:` without touching "
            "`legacy_unscoped`, `max_deltas`, or an existing `created:` date."
        )
    anomaly = _protected_meta_key_anomalies(after_text)
    if anomaly:
        return f"Blocked: invalid protected metadata in `{target_rel}` ({anomaly}); only a human may manage protected keys."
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


def _extract_req_ids(text: str) -> set[str]:
    mod = _load_spec_check()
    lines = mod.strip_fences(text.splitlines()) if (mod is not None and hasattr(mod, "strip_fences")) else _strip_markdown_fences(text).splitlines()
    ids: set[str] = set()
    for ln in lines:
        if REQ_HDR_RE.match(ln):
            ids.update(re.findall(r"\[REQ-[A-Z0-9-]+\]", ln))
    return ids


def _ratchet_adds_requirement(
    name: str, args: object, existing_text: str, target_rel: str, cwd: Path | None = None, repo_root: Path | None = None,
    baseline_req_ids: set[str] | None = None,
) -> tuple[bool, str]:
    """Returns (blocked, reason_detail) when an edit to a ratchet-locked delta spec adds or swaps in a new requirement."""
    ok, after_text = _simulate_file_edit(name, args, existing_text, target_rel, cwd=cwd, repo_root=repo_root, allow_static_heredoc=True)
    if not ok:
        return True, "cannot modify a `[DRAIN-ONLY]` delta spec via opaque shell command or move-patch; use structured `Edit`/`Write`"
    before_n = _count_req_headers(existing_text)
    after_n = _count_req_headers(after_text)
    if after_n > before_n:
        return True, f"cannot add new `### Requirement:` ({before_n} -> {after_n}) to `{target_rel}`"
    ref_ids = baseline_req_ids if baseline_req_ids else _extract_req_ids(existing_text)
    if ref_ids:
        new_ids = sorted(_extract_req_ids(after_text) - ref_ids)
        if new_ids:
            return True, f"cannot introduce new requirement ID(s) {', '.join(new_ids[:5])} into `{target_rel}` under `[DRAIN-ONLY]`"
    return False, ""


# ---- path, git, receipt & transcript helpers -----------------------------------------------

def _safe_resolve(p: Path) -> Path | None:
    try:
        cur = p
        for _ in range(64):
            try:
                os.stat(cur)
                break
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    return None
                if cur == cur.parent:
                    break
                cur = cur.parent
        return p.resolve()
    except (OSError, RuntimeError):
        return None


def _safe_exists(p: Path) -> bool:
    try:
        return p.exists()
    except (OSError, RuntimeError):
        return False


def _safe_is_file(p: Path) -> bool:
    try:
        return p.is_file()
    except (OSError, RuntimeError):
        return False


def _safe_is_dir(p: Path) -> bool:
    try:
        return p.is_dir()
    except (OSError, RuntimeError):
        return False


def _safe_read_text(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except (OSError, RuntimeError):
        return ""


_CI_FS_CACHE: dict[str, bool] = {}


def _is_case_insensitive_fs(root: Path) -> bool:
    key = str(root)
    if key in _CI_FS_CACHE:
        return _CI_FS_CACHE[key]
    res: bool | None = None
    try:
        probes = [root]
        if root.is_dir():
            for idx, ch in enumerate(root.iterdir()):
                probes.append(ch)
                if idx >= 8:
                    break
        for probe in probes:
            name = probe.name
            swapped = name.swapcase()
            if swapped != name:
                alt = probe.with_name(swapped)
                if alt.exists():
                    res = os.path.samefile(probe, alt)
                else:
                    res = False
                break
    except (OSError, RuntimeError):
        res = None
    if res is None:
        res = sys.platform in ("darwin", "win32")
    _CI_FS_CACHE[key] = res
    return res


def _canonicalize_on_disk(rel: str, repo_root: Path, case_insensitive: bool) -> str:
    """Resolve real on-disk directory entry casing component-by-component on case-insensitive FS (e.g. APFS)."""
    if not case_insensitive or not rel or rel == "<inline-script-write>":
        return rel
    parts = [p for p in rel.split("/") if p]
    out_parts: list[str] = []
    cur = repo_root
    for idx, part in enumerate(parts):
        matched_name = part
        if _safe_is_dir(cur):
            try:
                exact: str | None = None
                ci_match: str | None = None
                p_fold = unicodedata.normalize("NFC", part).casefold()
                with os.scandir(cur) as it:
                    for entry in it:
                        en_nfc = unicodedata.normalize("NFC", entry.name)
                        if en_nfc == part:
                            exact = en_nfc
                            break
                        if ci_match is None and en_nfc.casefold() == p_fold:
                            ci_match = en_nfc
                if exact is not None:
                    matched_name = exact
                elif ci_match is not None:
                    matched_name = ci_match
                else:
                    out_parts.extend(parts[idx:])
                    return "/".join(out_parts)
            except OSError:
                out_parts.extend(parts[idx:])
                return "/".join(out_parts)
        else:
            out_parts.extend(parts[idx:])
            return "/".join(out_parts)
        out_parts.append(matched_name)
        cur = cur / matched_name
    return "/".join(out_parts)


def _norm_repo_rel(raw: str) -> str:
    norm = posixpath.normpath(unicodedata.normalize("NFC", raw.replace("\\", "/")))
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _is_secret_path(path_str: str) -> bool:
    base = Path(path_str).name
    return not SAFE_ENV_BASENAME_RE.match(base) and bool(SECRET_BASENAME_RE.match(base))


def _resolve_rel(
    path_str: str, cwd: Path, repo_root: Path, *, case_insensitive: bool | None = None
) -> str | None:
    if path_str == "<inline-script-write>":
        return path_str
    expanded = _expand_tilde(path_str)
    p = Path(expanded)
    if not p.is_absolute():
        p = cwd / p
    rr = _safe_resolve(repo_root)
    if rr is None:
        return None
    rp = _safe_resolve(p)
    if rp is None:
        # Symlink loop (Py3.9 RuntimeError) or ENAMETOOLONG (OSError): treat as unanalyzable if lexically in repo!
        lex_s = posixpath.normpath(str(p).replace("\\", "/"))
        rr_s = posixpath.normpath(str(rr).replace("\\", "/"))
        if lex_s == rr_s or lex_s.startswith(rr_s.rstrip("/") + "/"):
            return "<inline-script-write>"
        cwd_r = _safe_resolve(cwd)
        if cwd_r is not None:
            try:
                cwd_r.relative_to(rr)
                return "<inline-script-write>"
            except ValueError:
                pass
        return None
    try:
        rel = rp.relative_to(rr).as_posix()
        norm_rel = _norm_repo_rel(rel)
        ci = _is_case_insensitive_fs(rr) if case_insensitive is None else case_insensitive
        return _canonicalize_on_disk(norm_rel, rr, ci)
    except ValueError:
        return None


def _is_production_source(rel_path: str, allow_companion_configs: bool = True, repo_root: Path | None = None) -> bool:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_production_source"):
        try:
            return bool(mod.is_production_source(rel_path, allow_companion_configs=allow_companion_configs, repo_root=repo_root))
        except TypeError:
            return bool(mod.is_production_source(rel_path, allow_companion_configs=allow_companion_configs))
    norm = _norm_repo_rel(rel_path)
    if norm.startswith(("/tmp/", "/private/tmp/")) or norm.startswith(NON_PROD_PREFIXES):
        return False
    base = posixpath.basename(norm)
    if EPHEMERAL_ARTIFACT_BASENAME_RE.match(base) or CAPTURE_TXT_BASENAME_RE.match(base) or norm.lower().endswith((".pyc", ".pyo")):
        return False
    if TEST_DIR_SEG_RE.search(norm):
        return False
    low = norm.lower()
    if low.endswith(DOC_SUFFIXES) or low.endswith(BACKUP_SUFFIXES):
        return False
    if allow_companion_configs and (low.endswith(".lock") or base.lower() in COMPANION_CONFIG_BASENAMES):
        return False
    return not TEST_FILE_RE.search(norm)


def _is_structural_boundary(rel_path: str) -> bool:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_structural_boundary"):
        return bool(mod.is_structural_boundary(rel_path))
    return bool(STRUCTURAL_BOUNDARY_RE.search(posixpath.normpath(rel_path)))


def _is_managed_repo_dir(cand: Path) -> bool:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_managed_repo"):
        return bool(mod.is_managed_repo(cand))
    is_active_pkg = cand.parent.name == "changes"
    is_archived_pkg = cand.parent.name == "archive" and cand.parent.parent.name == "changes"
    is_archive_dir = cand.name == "archive" and cand.parent.name == "changes"
    if (is_active_pkg or is_archived_pkg or is_archive_dir) and not (
        _safe_exists(cand / ".git")
        or _safe_is_dir(cand / "openspec")
        or _safe_is_dir(cand / ".harness")
        or _safe_is_file(cand / "specs" / "index.md")
        or _safe_is_dir(cand / "specs" / "changes")
    ) and (
        is_archived_pkg
        or is_archive_dir
        or cand.parent.parent.name in ("specs", "openspec")
        or _safe_is_file(cand / "proposal.md")
        or _safe_is_file(cand / ".openspec.yaml")
    ):
        return False
    if (
        _safe_is_dir(cand / "openspec")
        or _safe_is_file(cand / "specs" / "index.md")
        or _safe_is_dir(cand / "specs" / "changes")
        or _safe_is_dir(cand / ".harness")
        or (_safe_is_dir(cand / "specs") and _has_root_proposal(cand))
    ):
        return True
    if _safe_is_dir(cand / "specs"):
        try:
            return any((cand / "specs").rglob("spec.md"))
        except OSError:
            return False
    return False


def _find_managed_root_for_path(start: Path) -> Path | None:
    """Shared managed-root discovery walking up from a target path (supports monorepo sub-packages & out-of-repo cwd)."""
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "find_managed_root"):
        try:
            return mod.find_managed_root(start)
        except Exception:
            pass
    cur = start
    while not _safe_exists(cur) and cur != cur.parent:
        cur = cur.parent
    cur_r = _safe_resolve(cur)
    if cur_r is None:
        return None
    if _safe_is_file(cur_r):
        cur_r = cur_r.parent
    for cand in (cur_r, *cur_r.parents):
        if _is_managed_repo_dir(cand):
            return cand
        if _safe_exists(cand / ".git"):
            return None
    return None


def _find_repo_root(start: Path) -> Path:
    managed = _find_managed_root_for_path(start)
    if managed is not None:
        return managed
    cur = _safe_resolve(start) or start
    for candidate in (cur, *cur.parents):
        if _safe_exists(candidate / ".git"):
            return candidate
    return cur


def _git_current_branch(repo_root: Path) -> str:
    try:
        r = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root, capture_output=True, text=True, check=False, timeout=2)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _git_toplevel_prefix(repo_root: Path) -> str:
    try:
        r = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=repo_root, capture_output=True, text=True, check=False, timeout=2)
        if r.returncode != 0 or not r.stdout.strip():
            return ""
        top = _safe_resolve(Path(r.stdout.strip()))
        rr = _safe_resolve(repo_root)
        if top is None or rr is None:
            return ""
        rel = rr.relative_to(top).as_posix()
        return "" if rel == "." else rel
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


def _git_dirty_files(repo_root: Path) -> set[str] | None:
    """Return repo-relative paths currently dirty/untracked in git (UTF-8 / -z / monorepo-subpackage safe), or None."""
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
            # In `-z` mode, rename/copy entries emit `XY new_path\0old_path\0`
            if "R" in status or "C" in status:
                i += 1
            if path_part:
                norm_p = _norm_repo_rel(path_part)
                if prefix_slash:
                    if norm_p.startswith(prefix_slash):
                        dirty.add(norm_p[len(prefix_slash):])
                else:
                    dirty.add(norm_p)
        return dirty
    except (OSError, subprocess.SubprocessError):
        return None


def _git_file_exists_in_head(repo_root: Path, rel_path: str) -> bool:
    try:
        prefix = _git_toplevel_prefix(repo_root)
        git_rel = f"{prefix}/{rel_path}" if prefix else rel_path
        r = subprocess.run(["git", "cat-file", "-e", f"HEAD:{git_rel}"], cwd=repo_root, capture_output=True, text=True, check=False, timeout=2)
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


def _file_plan_matches(rel_path: str, declared: set[str], case_insensitive: bool = False) -> bool:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "file_plan_matches"):
        if bool(mod.file_plan_matches(rel_path, declared)):
            return True
        if case_insensitive:
            return bool(mod.file_plan_matches(rel_path.casefold(), {d.casefold() for d in declared}))
        return False
    norm_r = _norm_repo_rel(rel_path)
    if norm_r in declared:
        return True
    if case_insensitive:
        return norm_r.casefold() in {d.casefold() for d in declared}
    return False


def _validate_file_plan_pattern(pattern: str) -> str | None:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "validate_file_plan_pattern"):
        return mod.validate_file_plan_pattern(pattern)
    return None


def _change_capacity_status(change: Path, baseline_ref: str | None = "HEAD") -> dict[str, object]:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "change_capacity_status"):
        try:
            return dict(mod.change_capacity_status(change, baseline_ref=baseline_ref))
        except TypeError:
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


def _validate_active_change(change: Path, baseline_ref: str | None = "HEAD") -> list[str]:
    mod = _load_spec_check()
    if mod is not None:
        try:
            try:
                errors, _ = mod.validate_change(change, require_signoff=True, baseline_ref=baseline_ref)
            except TypeError:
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
    managed = _is_managed_repo_dir(repo_root)
    if not managed:
        return False, []
    forced = include_parked_slugs or set()
    active: list[Path] = []
    seen: set[Path] = set()
    for changes_root in (repo_root / "openspec" / "changes", repo_root / "specs" / "changes", repo_root / "changes"):
        if not _safe_is_dir(changes_root):
            continue
        for d in sorted(changes_root.iterdir()):
            if not _safe_is_dir(d) or d.name == "archive" or d.name.startswith("."):
                continue
            resolved = _safe_resolve(d)
            if resolved is None or resolved in seen:
                continue
            rel_ch = ""
            rr = _safe_resolve(repo_root)
            if rr is not None:
                try:
                    rel_ch = resolved.relative_to(rr).as_posix()
                except ValueError:
                    rel_ch = ""
            if _change_phase(d) in ("parked", "draft") and d.name not in forced and rel_ch not in forced:
                continue
            if any(_safe_exists(d / f) for f in ("proposal.md", ".openspec.yaml", "tasks.md", "specs")):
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


def _git_head_sha(repo_root: Path) -> str | None:
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _git_has_stash(repo_root: Path) -> bool:
    try:
        r = subprocess.run(
            ["git", "stash", "list"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        return r.returncode == 0 and bool(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def _extract_python_subprocess_cmds(code: str) -> list[str]:
    """Extract shell/exec command strings passed to subprocess.* or os.system in Python snippets (for Rule 1)."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    cmds: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        attr = fn.attr if isinstance(fn, ast.Attribute) else ""
        if attr not in ("run", "Popen", "call", "check_call", "check_output", "system"):
            continue
        if not node.args:
            continue
        arg0 = node.args[0]
        if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
            cmds.append(arg0.value)
        elif isinstance(arg0, (ast.List, ast.Tuple)):
            parts = [el.value for el in arg0.elts if isinstance(el, ast.Constant) and isinstance(el.value, str)]
            if len(parts) == len(arg0.elts) and parts:
                cmds.append(" ".join(shlex.quote(p) for p in parts))
    return cmds


def _path_covers_repo_root(raw_p: str, base_cwd: Path, repo_root: Path) -> bool:
    if raw_p in (".", "./", ":/", ":", "*"):
        return True
    p = Path(_expand_tilde(raw_p))
    if not p.is_absolute():
        p = base_cwd / p
    rp = _safe_resolve(p)
    rr = _safe_resolve(repo_root)
    if rp is None or rr is None:
        return False
    if rp == rr:
        return True
    try:
        rr.relative_to(rp)
        return True
    except ValueError:
        return False


_SYSTEM_CRITICAL_ROOTS = frozenset({
    "/", "/etc", "/usr", "/bin", "/sbin", "/var", "/lib", "/lib64",
    "/System", "/Library", "/Users", "/home", "/root", "/boot", "/opt",
    "/private/etc", "/private/var",
})


def _check_global_cmd(cmd: str, repo_root: Path, cwd: Path | None = None, _depth: int = 0) -> str | None:
    if _depth > 3:
        return None
    marked, heredocs = _parse_heredocs(cmd)
    hd_by_idx = {hd["idx"]: hd for hd in heredocs}
    cur_cwd = cwd or repo_root
    dirty_cache: list[bool] = []
    home_str = str(Path.home())
    home_res = _safe_resolve(Path.home())
    global_vars: dict[str, str] = {"HOME": home_str}

    def _has_dirty() -> bool:
        if not dirty_cache:
            d = _git_dirty_files(repo_root)
            dirty_cache.append(bool(d))
        return dirty_cache[0]

    def _expand_gvars(s: str) -> str:
        def _sub(m: re.Match[str]) -> str:
            k = m.group(1) or m.group(2) or ""
            return global_vars.get(k, m.group(0))
        return _expand_tilde(re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)", _sub, s))

    def _is_catastrophic_dir_target(raw_t: str) -> bool:
        exp_t = _expand_gvars(raw_t)
        if exp_t in ("*", "**", "./*", "./**"):
            base_t = "."
        elif re.match(r"^/+(?:\*+|\.)?$", exp_t):
            base_t = "/"
        else:
            base_t = re.sub(r"/(?:\*+|\.)?$", "", exp_t) or "/"
        if base_t in _SYSTEM_CRITICAL_ROOTS or ".git" in Path(base_t).parts:
            return True
        p_t = Path(base_t)
        if not p_t.is_absolute():
            p_t = cur_cwd / p_t
        rp_t = _safe_resolve(p_t)
        if rp_t is None:
            return False
        rp_s = str(rp_t)
        if rp_s in _SYSTEM_CRITICAL_ROOTS or ".git" in rp_t.parts:
            return True
        if home_res is not None:
            try:
                home_res.relative_to(rp_t)
                return True
            except ValueError:
                pass
        return False

    prev_piped_seg = ""
    prev_sep = ""
    for raw_seg, _, _, sep_after in _split_segments_with_scopes(marked):
        seg = _strip_subshell_parens(raw_seg)
        if not seg:
            prev_sep = sep_after
            continue
        seg_hd_ids = re.findall(r"<<HEREDOC_(\d+)", seg)
        seg_clean = re.sub(r"<<HEREDOC_\d+", " ", seg)

        # Track pure variable assignments (`H=$HOME; rm -rf $H` — Opus P2)
        raw_toks_g = _shlex_tokens(seg_clean)
        if raw_toks_g and all(re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t) for t in raw_toks_g):
            for t in raw_toks_g:
                k, _, v = t.partition("=")
                if "$(" not in v and "`" not in v:
                    global_vars[k] = _expand_gvars(v)
            prev_piped_seg = seg_clean
            prev_sep = sep_after
            continue

        # Carbon P0-2: Recursively inspect `$(...)` and backtick command substitutions
        for sub_cmd in _extract_cmd_substitutions(seg_clean):
            err = _check_global_cmd(sub_cmd, repo_root, cwd=cur_cwd, _depth=_depth + 1)
            if err:
                return err

        tokens = _strip_env_and_sudo(raw_toks_g)
        prog = Path(tokens[0]).name if tokens else ""
        rest = tokens[1:] if tokens else []

        # Track `cd` so `cd src && git add ..` and `cd ~ && rm -rf *` resolve accurately
        if prog == "cd":
            pos_cd = _non_flag_args(rest)
            if not pos_cd:
                cur_cwd = Path.home()
            else:
                exp_cd = _expand_gvars(pos_cd[0])
                if "$" not in exp_cd:
                    p_d = Path(exp_cd)
                    cur_cwd = p_d if p_d.is_absolute() else (cur_cwd / p_d)
            prev_piped_seg = seg_clean
            prev_sep = sep_after
            continue

        # Carbon P0-2: Inspect shell and Python heredoc bodies attached to this segment
        for hd_id in seg_hd_ids:
            hd = hd_by_idx.get(hd_id)
            if not hd:
                continue
            if prog in SHELL_PROGS:
                err = _check_global_cmd(hd["body"], repo_root, cwd=cur_cwd, _depth=_depth + 1)
                if err:
                    return err
            elif prog.startswith("python"):
                for py_sub in _extract_python_subprocess_cmds(hd["body"]):
                    err = _check_global_cmd(py_sub, repo_root, cwd=cur_cwd, _depth=_depth + 1)
                    if err:
                        return err

        # Carbon P0-2: Inspect Python `-c` subprocess/os.system calls
        if prog.startswith("python"):
            for idx_c, tok in enumerate(rest):
                if (tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:])) and idx_c + 1 < len(rest):
                    for py_sub in _extract_python_subprocess_cmds(rest[idx_c + 1]):
                        err = _check_global_cmd(py_sub, repo_root, cwd=cur_cwd, _depth=_depth + 1)
                        if err:
                            return err
                    break

        for nested in _extract_nested_shell_scripts(tokens):
            err = _check_global_cmd(nested, repo_root, cwd=cur_cwd, _depth=_depth + 1)
            if err:
                return err

        # Opus P0-2 / P1-7 / P2 / Carbon P2-2: Catastrophic non-Git red lines (always enforced in both enforce and warn modes)
        if prog == "rm":
            is_rec = any(
                t == "--recursive" or (t.startswith("-") and not t.startswith("--") and ("r" in t[1:] or "R" in t[1:]))
                for t in rest
            )
            if is_rec:
                for raw_t in _non_flag_args(rest):
                    if _is_catastrophic_dir_target(raw_t):
                        return f"Blocked: catastrophic recursive delete `{raw_t}` requires explicit human confirmation."
        if prog == "find" and "-delete" in rest:
            f_roots = [t for t in rest if not t.startswith("-") and t not in ("!", "(", ")")]
            for fr in (f_roots[:1] if f_roots else ["."]):
                if _is_catastrophic_dir_target(fr):
                    return f"Blocked: catastrophic `find {fr} -delete` requires explicit human confirmation."
        if prog == "dropdb" or (prog == "mysqladmin" and "drop" in _non_flag_args(rest)):
            return f"Blocked: `{prog}` permanently destroys a database; ask the user for explicit confirmation first."
        if prog in ("psql", "mysql", "mariadb", "sqlite3", "mongosh", "mongo", "clickhouse-client", "cockroach"):
            piped_sql = prev_piped_seg if prev_sep == "|" else ""
            in_sql_parts: list[str] = []
            uq_sql = _strip_quoted_text(seg_clean)
            for m_in in INPUT_REDIRECT_RE.finditer(seg_clean):
                if m_in.start() < len(uq_sql) and uq_sql[m_in.start()] == " ":
                    continue
                in_raw = _expand_gvars((m_in.group(1) or m_in.group(2) or m_in.group(3) or "").strip("'\""))
                if in_raw:
                    in_p = Path(in_raw)
                    if not in_p.is_absolute():
                        in_p = cur_cwd / in_p
                    try:
                        if _safe_is_file(in_p) and in_p.stat().st_size <= 512_000:
                            in_sql_parts.append(in_p.read_text(encoding="utf-8", errors="replace"))
                    except OSError:
                        pass
            sql_blob = " ".join(rest) + "\n" + piped_sql + "\n" + "\n".join(in_sql_parts) + "\n" + "\n".join(hd_by_idx[h]["body"] for h in seg_hd_ids if h in hd_by_idx)
            if re.search(r"\b(?:DROP\s+(?:DATABASE|SCHEMA)|TRUNCATE\s+TABLE)\b|dropDatabase\s*\(", sql_blob, re.I):
                return f"Blocked: destructive database statement in `{prog}` requires explicit human confirmation."
        if prog in ("docker", "docker-compose", "podman", "podman-compose"):
            pos_dk = _non_flag_args(rest)
            is_compose = prog.endswith("-compose") or (bool(pos_dk) and pos_dk[0] == "compose")
            if is_compose and "down" in pos_dk:
                down_idx = next((i for i, t in enumerate(rest) if t == "down"), -1)
                after_down = rest[down_idx + 1 :] if down_idx >= 0 else []
                if any(
                    t in ("-v", "--volumes")
                    or (t.startswith("--volumes=") and t.split("=", 1)[1].lower() not in ("false", "0", "no"))
                    or (t.startswith("-") and not t.startswith("--") and "v" in t[1:])
                    for t in after_down
                ):
                    return "Blocked: `docker compose down -v` destroys database/service volumes; ask the user for explicit confirmation first."
            elif len(pos_dk) >= 2 and pos_dk[0] == "volume" and pos_dk[1] in ("rm", "prune"):
                return f"Blocked: `{prog} volume {pos_dk[1]}` permanently deletes volumes; ask the user for explicit confirmation first."
            elif len(pos_dk) >= 2 and pos_dk[0] == "system" and pos_dk[1] == "prune" and any(
                t == "--volumes" or (t.startswith("--volumes=") and t.split("=", 1)[1].lower() not in ("false", "0", "no"))
                for t in rest
            ):
                return f"Blocked: `{prog} system prune --volumes` permanently deletes volumes; ask the user for explicit confirmation first."

        sub = _git_subcommand_with_cwd(tokens, cur_cwd)
        prev_piped_seg = seg_clean
        prev_sep = sep_after
        if sub:
            sub_name, sub_args, git_cwd = sub
            eff_git_cwd = git_cwd or cur_cwd
            if sub_name in ("add", "stage"):
                if any(
                    _is_all_flag(t) or t == "--update" or _short_opt_has_flag(t, "A") or _short_opt_has_flag(t, "u")
                    for t in sub_args
                ) or any(_path_covers_repo_root(p, eff_git_cwd, repo_root) for p in _non_flag_args(sub_args)):
                    return "Blocked: bulk `git add`/`stage` (`-A`, `--all`, `-u`, `--update`, `.`, `..`, `:/`, `*`) is forbidden; stage explicit files for this task only."
            if sub_name == "commit":
                if any(_is_all_flag(t) or _short_opt_has_flag(t, "a", value_opts="mFCcuSt") for t in sub_args) or any(
                    p in (".", "./", ":/", "*") for p in _commit_positional_args(sub_args)
                ):
                    return "Blocked: bulk `git commit -a/--all/.` is forbidden; stage explicit files for this task only."
            # Opus P1-7: Guard whole-tree discard commands when uncommitted work exists
            if sub_name == "reset" and "--hard" in sub_args and _has_dirty():
                return "Blocked: `git reset --hard` would destroy uncommitted work; ask the user for explicit confirmation first."
            if sub_name == "clean":
                is_dry = any(t in ("-n", "--dry-run") or _short_opt_has_flag(t, "n") for t in sub_args)
                is_force = any(t == "--force" or _short_opt_has_flag(t, "f") for t in sub_args)
                deletes_ignored = any(_short_opt_has_flag(t, "X") or _short_opt_has_flag(t, "x") for t in sub_args)
                if is_force and not is_dry and (_has_dirty() or deletes_ignored):
                    return "Blocked: `git clean -f` (especially `-X`/`-x`) would permanently delete untracked/ignored files (such as `.env`); ask the user for explicit confirmation first."
            if sub_name == "checkout" and not any(t in ("-b", "-B", "--orphan") for t in sub_args):
                pos_co = sub_args[sub_args.index("--") + 1 :] if "--" in sub_args else _non_flag_args(sub_args)
                if any(p in (".", "./", ":/") for p in pos_co) and _has_dirty():
                    return "Blocked: `git checkout .` would discard uncommitted changes across the tree; revert explicit file path(s) only."
            if sub_name == "restore":
                staged_only = any(t in ("--staged", "-S") for t in sub_args) and not any(t in ("--worktree", "-W") for t in sub_args)
                pos_rs = sub_args[sub_args.index("--") + 1 :] if "--" in sub_args else _non_flag_args(sub_args)
                if not staged_only and any(p in (".", "./", ":/") for p in pos_rs) and _has_dirty():
                    return "Blocked: `git restore .` would discard uncommitted changes across the tree; restore explicit file path(s) only."
            if sub_name == "stash" and "clear" in _non_flag_args(sub_args) and _git_has_stash(repo_root):
                return "Blocked: `git stash clear` permanently drops all stashes; ask the user for explicit confirmation first."
    if _is_force_push_to_protected(cmd, repo_root, cwd=cwd):
        return "Blocked: force-pushing, deleting, or mirroring main/master requires explicit human confirmation."
    return None


def _check_global_guardrails(tool_name: str, tool_input: object, repo_root: Path, cwd: Path | None = None) -> str | None:
    for cmd, cmd_cwd in _extract_shell_commands_with_cwd(tool_name, tool_input, base_cwd=cwd):
        err = _check_global_cmd(cmd, repo_root, cwd=cmd_cwd)
        if err:
            return err
    for _, target in _extract_edit_targets(tool_name, tool_input, cwd=cwd, repo_root=repo_root):
        if _is_secret_path(target):
            return f"Blocked: modifying secret/key file `{target}` directly is forbidden."
        if target != "<inline-script-write>":
            p = Path(_expand_tilde(target))
            if not p.is_absolute() and cwd is not None:
                p = cwd / p
            rp = _safe_resolve(p)
            if rp is not None and _is_secret_path(str(rp)):
                return f"Blocked: target `{target}` resolves to secret/key file `{rp.name}`, which is forbidden."
    return None


def _is_git_commit_call(name: str, args: object) -> bool:
    for cmd in _extract_shell_commands(name, args):
        marked, _ = _parse_heredocs(cmd)
        for raw_seg in _split_segments(marked):
            sub = _git_subcommand(_strip_env_and_sudo(_shlex_tokens(_strip_subshell_parens(raw_seg))))
            if sub and sub[0] == "commit":
                return True
    return False


def _extract_git_head_revert_paths(
    name: str, args: object, cwd: Path | None = None, repo_root: Path | None = None
) -> tuple[bool, set[str]]:
    """Return (is_only_head_reverts, reverted_repo_rels) for `git checkout -- <paths>` / `git restore <paths>`."""
    cmds = _extract_shell_commands_with_cwd(name, args, base_cwd=cwd)
    if not cmds:
        return False, set()
    reverted: set[str] = set()
    only_reverts = True
    ci = _is_case_insensitive_fs(repo_root) if repo_root is not None else False
    for cmd, cmd_cwd in cmds:
        marked, _ = _parse_heredocs(cmd)
        cur_cwd = cmd_cwd or cwd
        for raw_seg in _split_segments(marked):
            seg = _strip_subshell_parens(raw_seg)
            if not seg:
                continue
            tokens = _strip_env_and_sudo(_shlex_tokens(seg))
            if not tokens:
                continue
            prog = Path(tokens[0]).name
            if prog == "cd":
                pos_cd = _non_flag_args(tokens[1:])
                if pos_cd and "$" not in pos_cd[0]:
                    p_d = Path(_expand_tilde(pos_cd[0]))
                    cur_cwd = p_d if p_d.is_absolute() else ((cur_cwd / p_d) if cur_cwd else p_d)
                continue
            sub = _git_subcommand_with_cwd(tokens, cur_cwd)
            if sub and sub[0] == "checkout" and "--" in sub[1]:
                dd = sub[1].index("--")
                before_dd = [t for t in sub[1][:dd] if not t.startswith("-")]
                if not before_dd or before_dd == ["HEAD"]:
                    for raw_p in sub[1][dd + 1 :]:
                        if raw_p and "$" not in raw_p and (not _has_glob_meta(raw_p) or _is_literal_bracket_route(raw_p, sub[2] or cur_cwd)):
                            r = _resolve_rel(raw_p, sub[2] or cur_cwd or Path.cwd(), repo_root, case_insensitive=ci) if repo_root else _norm_repo_rel(raw_p)
                            if r and r != "<inline-script-write>":
                                reverted.add(r)
                    continue
            if sub and sub[0] == "restore":
                sub_args = sub[1]
                staged_only = any(t in ("--staged", "-S") for t in sub_args) and not any(t in ("--worktree", "-W") for t in sub_args)
                has_non_head_src = False
                pos_rs: list[str] = []
                idx_rs = 0
                after_dd = False
                while idx_rs < len(sub_args):
                    tok = sub_args[idx_rs]
                    if not after_dd and tok == "--":
                        after_dd = True
                        idx_rs += 1
                        continue
                    if not after_dd and tok in ("-s", "--source") and idx_rs + 1 < len(sub_args):
                        if sub_args[idx_rs + 1] != "HEAD":
                            has_non_head_src = True
                        idx_rs += 2
                        continue
                    if not after_dd and tok.startswith("--source="):
                        if tok.split("=", 1)[1] != "HEAD":
                            has_non_head_src = True
                        idx_rs += 1
                        continue
                    if not after_dd and tok.startswith("-"):
                        idx_rs += 1
                        continue
                    pos_rs.append(tok)
                    idx_rs += 1
                if not staged_only and not has_non_head_src and pos_rs:
                    for raw_p in pos_rs:
                        if raw_p and "$" not in raw_p and (not _has_glob_meta(raw_p) or _is_literal_bracket_route(raw_p, sub[2] or cur_cwd)):
                            r = _resolve_rel(raw_p, sub[2] or cur_cwd or Path.cwd(), repo_root, case_insensitive=ci) if repo_root else _norm_repo_rel(raw_p)
                            if r and r != "<inline-script-write>":
                                reverted.add(r)
                    continue
            # Any non-revert mutating segment invalidates `only_reverts`
            if _extract_shell_write_targets(seg, cwd=cur_cwd, repo_root=repo_root):
                only_reverts = False
    return (only_reverts and bool(reverted)), reverted


def _find_change_dir_by_slug(repo_root: Path, slug: str) -> Path | None:
    for base in (repo_root / "openspec" / "changes", repo_root / "specs" / "changes", repo_root / "changes"):
        cand = base / slug
        if _safe_is_dir(cand):
            return cand
    return None


def _resolve_change_dir_from_rel(repo_root: Path, rel: str, ci: bool = False) -> tuple[Path | None, str]:
    """Locate the exact change directory named by `rel` (preventing cross-layout slug shadowing)."""
    m = _rx_match(CHANGE_DIR_PREFIX_RE, rel, ci)
    if m:
        exact_prefix = m.group(1)
        slug = m.group(2)
        cand = repo_root / exact_prefix
        if _safe_is_dir(cand):
            return cand, exact_prefix
        return cand, exact_prefix
    m_any = _rx_search(CHANGE_ANY_ARTIFACT_RE, rel, ci)
    if m_any:
        slug = m_any.group(1)
        found = _find_change_dir_by_slug(repo_root, slug)
        return found, slug
    return None, ""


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


def _evaluate_for_root(
    *,
    repo_root: Path,
    targets: list[tuple[str, str]],
    payload: dict,
    tool_name: str,
    tool_input: object,
    cwd: Path,
    transcript_path: object,
    session_id: str,
    turn_id: str,
    is_agy: bool,
    is_claude: bool,
    gdir: Path | None,
) -> dict:
    ci = _is_case_insensitive_fs(repo_root)
    managed, _ = _active_changes(repo_root)
    touches_meta = any(
        (rel := _resolve_rel(raw_t, cwd, repo_root, case_insensitive=ci))
        and (
            rel == "<inline-script-write>"
            or _rx_search(CHANGE_ANY_ARTIFACT_RE, rel, ci)
            or _rx_search(EMERGENCY_FILE_RE, rel, ci)
            or _rx_search(LIVING_SPEC_PATH_RE, rel, ci)
            or _rx_match(LIVING_SPEC_DIR_RE, rel, ci)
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

    # Snapshot session baseline_dirty & baseline_head early so Stop-time git reconciliation covers commits & edits
    if sess_key:
        srec_init = _read_receipt(gdir, sess_key)
        srec_changed = False
        if "baseline_dirty" not in srec_init:
            d0 = _git_dirty_files(repo_root)
            if d0 is not None:
                srec_init["baseline_dirty"] = sorted(d0)
                srec_changed = True
        if "baseline_head" not in srec_init:
            h0 = _git_head_sha(repo_root)
            if h0:
                srec_init["baseline_head"] = h0
                srec_changed = True
        if srec_changed:
            _write_receipt(gdir, sess_key, srec_init)
    sess_base_head: str | None = str(_read_receipt(gdir, sess_key).get("baseline_head") or "") or "HEAD" if sess_key else "HEAD"

    # Collect same-turn created change slugs from receipt + current-turn transcript
    same_turn_created: set[str] = set(_read_receipt(gdir, turn_key).get("created_proposals", []))
    preexisting_slugs: set[str] = set(_read_receipt(gdir, turn_key).get("preexisting_proposals", []))
    preexisting_slugs.update(_read_receipt(gdir, sess_key).get("preexisting_proposals", []))
    same_turn_parked: set[str] = set(_read_receipt(gdir, turn_key).get("parked_changes", []))
    same_turn_meta_written: set[str] = set(_read_receipt(gdir, turn_key).get("meta_written", []))

    def _ch_key(ch: Path) -> str:
        rr = _safe_resolve(repo_root)
        cr = _safe_resolve(ch)
        if rr is not None and cr is not None:
            try:
                return cr.relative_to(rr).as_posix()
            except ValueError:
                pass
        return ch.name

    prior_changes: set[str] = set()
    if entries:
        for t_name, t_args in _iter_transcript_tool_calls(entries, only_current_turn=False, before_current_turn=True):
            for _, raw_p in _extract_edit_targets(t_name, t_args, cwd=cwd, repo_root=repo_root):
                r = _resolve_rel(raw_p, cwd, repo_root, case_insensitive=ci)
                if not r:
                    continue
                _, ck = _resolve_change_dir_from_rel(repo_root, r, ci)
                m_any = _rx_search(CHANGE_ANY_ARTIFACT_RE, r, ci)
                if ck:
                    prior_changes.add(ck)
                if m_any:
                    prior_changes.add(m_any.group(1))
        for t_name, t_args in _iter_transcript_tool_calls(entries, only_current_turn=True, skip_failed=True):
            for mode, raw_p in _extract_edit_targets(t_name, t_args, cwd=cwd, repo_root=repo_root):
                r = _resolve_rel(raw_p, cwd, repo_root, case_insensitive=ci)
                if not r:
                    continue
                m_any = _rx_search(CHANGE_ANY_ARTIFACT_RE, r, ci)
                if not m_any:
                    continue
                slug = m_any.group(1)
                ch_dir, ck = _resolve_change_dir_from_rel(repo_root, r, ci)
                if _rx_search(CHANGE_META_RE, r, ci):
                    if _sets_parked_phase(t_name, t_args):
                        same_turn_parked.add(slug)
                        if ck:
                            same_turn_parked.add(ck)
                    if t_name in EXEC_TOOLS or _is_mcp_run_checks(t_name):
                        same_turn_meta_written.add(slug)
                        if ck:
                            same_turn_meta_written.add(ck)
                if _rx_search(CHANGE_NON_LOCKING_ARTIFACT_RE, r, ci):
                    if ch_dir and _safe_is_file(ch_dir / "proposal.md") and slug not in same_turn_created and ck not in same_turn_created:
                        continue
                if _rx_search(CHANGE_PROPOSAL_RE, r, ci) and _adds_unchecked_dec(t_name, t_args):
                    same_turn_created.add(slug)
                    if ck:
                        same_turn_created.add(ck)
                elif mode == "create" or (t_name in EXEC_TOOLS and mode != "delete"):
                    existed_before = slug in prior_changes or ck in prior_changes or slug in preexisting_slugs or ck in preexisting_slugs or _git_file_exists_in_head(repo_root, r)
                    if not existed_before:
                        same_turn_created.add(slug)
                        if ck:
                            same_turn_created.add(ck)

    _emergency_checked: list[bool] = []

    def _has_valid_emergency() -> bool:
        if _emergency_checked:
            return _emergency_checked[0]
        if not _safe_is_dir(repo_root / ".harness" / "emergency"):
            _emergency_checked.append(False)
            return False
        agent_emergencies: set[str] = set()
        if entries:
            for t_name, t_args in _iter_transcript_tool_calls(entries, only_current_turn=False, skip_failed=True):
                for _, raw_p in _extract_edit_targets(t_name, t_args, cwd=cwd, repo_root=repo_root):
                    r = _resolve_rel(raw_p, cwd, repo_root, case_insensitive=ci)
                    if r and _rx_search(EMERGENCY_FILE_RE, r, ci):
                        agent_emergencies.add(r)
        for rk in (k for k in (turn_key, sess_key) if k):
            agent_emergencies.update(_read_receipt(gdir, rk).get("created_emergencies", []))
        res = _emergency_active(repo_root, agent_emergencies, has_turn_context=bool(entries or turn_key))
        _emergency_checked.append(res)
        return res

    # Track current call's metadata writes (emergency, proposal, .openspec.yaml, change artifacts, drain-only ratchet)
    for mode, raw_target in targets:
        rel = _resolve_rel(raw_target, cwd, repo_root, case_insensitive=ci)
        if not rel:
            continue
        if rel == "<inline-script-write>":
            continue
        if _rx_search(EMERGENCY_FILE_RE, rel, ci):
            for rk in (k for k in (turn_key, sess_key) if k):
                rec = _read_receipt(gdir, rk)
                rec["created_emergencies"] = sorted(set(rec.get("created_emergencies", [])) | {rel})
                _write_receipt(gdir, rk, rec)
            continue

        # Carbon P0-2 / Opus P1-5: Archived changes are immutable history (only standard whole-package archive mv allowed)
        if mode != "archive" and _rx_search(ARCHIVE_ANY_PATH_RE, rel, ci):
            return _deny(
                is_agy,
                f"Blocked: `{rel}` is inside `changes/archive/`, which is immutable history; "
                "cannot create, edit, or delete archived change artifacts directly.",
                is_claude=is_claude,
            )

        m_meta = _rx_search(CHANGE_META_RE, rel, ci)
        if m_meta:
            slug = m_meta.group(1)
            ch_dir, ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            abs_meta = repo_root / rel
            existing_meta = _safe_read_text(abs_meta) if _safe_is_file(abs_meta) else ""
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
                    if ck:
                        same_turn_meta_written.add(ck)
                    if turn_key:
                        rec = _read_receipt(gdir, turn_key)
                        rec["meta_written"] = sorted(set(rec.get("meta_written", [])) | {slug, ck})
                        _write_receipt(gdir, turn_key, rec)
                    return _deny(is_agy, meta_err, is_claude=is_claude)
            if _sets_parked_phase(tool_name, tool_input):
                if ch_dir and _proposal_unchecked_decisions(ch_dir / "proposal.md"):
                    if turn_key:
                        rec = _read_receipt(gdir, turn_key)
                        rec["parked_changes"] = sorted(set(rec.get("parked_changes", [])) | {slug, ck})
                        _write_receipt(gdir, turn_key, rec)
                    return _deny(
                        is_agy,
                        f"Blocked: cannot self-park `changes/{slug}/` while `proposal.md` still has unchecked `[DEC-NN]` items.",
                        is_claude=is_claude,
                    )
                if ch_dir and _safe_is_dir(ch_dir) and _change_has_unchecked_tasks(ch_dir) and not _has_valid_emergency():
                    if turn_key:
                        rec = _read_receipt(gdir, turn_key)
                        rec["parked_changes"] = sorted(set(rec.get("parked_changes", [])) | {slug, ck})
                        _write_receipt(gdir, turn_key, rec)
                    return _deny(
                        is_agy,
                        f"Blocked: cannot self-park in-progress `changes/{slug}/` while tasks remain unfinished; "
                        "only a human may set `phase: parked`.",
                        is_claude=is_claude,
                    )

        m_delta = _rx_search(CHANGE_DELTA_SPEC_RE, rel, ci)
        m_delta_dir = _rx_search(CHANGE_DELTA_SPECS_DIR_RE, rel, ci) if not m_delta else None
        if (m_delta or m_delta_dir) and mode != "delete":
            slug = (m_delta or m_delta_dir).group(1)
            ch_dir, _ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            if ch_dir and not _has_valid_emergency():
                cap_st = _change_capacity_status(ch_dir, baseline_ref=sess_base_head) if _safe_is_dir(ch_dir) else {}
                abs_delta = repo_root / rel
                if cap_st.get("ratchet_locked"):
                    if m_delta_dir:
                        return _deny(
                            is_agy,
                            f"Blocked ([DRAIN-ONLY] ratchet): `changes/{slug}/` exceeds scope/age limits; "
                            f"cannot copy/write into `{rel}`. Split new capabilities into a separate `changes/<new-slug>/`.",
                            is_claude=is_claude,
                        )
                    if not _safe_is_file(abs_delta):
                        return _deny(
                            is_agy,
                            f"Blocked ([DRAIN-ONLY] ratchet): `changes/{slug}/` exceeds scope/age limits; "
                            f"cannot create new capability spec `{rel}`. Split new scope into a separate `changes/<new-slug>/`.",
                            is_claude=is_claude,
                        )
                    existing_delta = _safe_read_text(abs_delta)
                    base_ids = set(cap_st.get("base_req_ids") or [])
                    blocked_r, detail_r = _ratchet_adds_requirement(
                        tool_name, tool_input, existing_delta, rel, cwd=cwd, repo_root=repo_root,
                        baseline_req_ids=base_ids or None,
                    )
                    if blocked_r:
                        return _deny(
                            is_agy,
                            f"Blocked ([DRAIN-ONLY] ratchet): `changes/{slug}/` exceeds scope/age limits; {detail_r}. "
                            "Only fixes to existing wording/scenarios, code completion, `tasks.md` updates, and `merge --write` are allowed.",
                            is_claude=is_claude,
                        )
                elif m_delta and not cap_st.get("legacy_unscoped") and not cap_st.get("hist_over"):
                    # Carbon Design #3: Block single-shot Write creating >max_deltas_limit reqs or >4 caps on a new package
                    existing_delta = _safe_read_text(abs_delta) if _safe_is_file(abs_delta) else ""
                    ok_sim, after_txt = _simulate_file_edit(tool_name, tool_input, existing_delta, rel, cwd=cwd, repo_root=repo_root, allow_static_heredoc=True)
                    if ok_sim:
                        cur_total = int(cap_st.get("reqs") or 0)
                        max_lim = int(cap_st.get("max_deltas_limit") or 24)
                        proj_total = cur_total - _count_req_headers(existing_delta) + _count_req_headers(after_txt)
                        if proj_total > max_lim:
                            return _deny(
                                is_agy,
                                f"Blocked (scope limit): writing `{rel}` would push `changes/{slug}/` to {proj_total} requirements "
                                f"(hard limit {max_lim}). Split into smaller focused changes.",
                                is_claude=is_claude,
                            )
                        cur_caps = int(cap_st.get("caps") or 0)
                        if not _safe_is_file(abs_delta) and (cur_caps + 1) > 4:
                            return _deny(
                                is_agy,
                                f"Blocked (scope limit): creating `{rel}` would push `changes/{slug}/` to {cur_caps + 1} capabilities "
                                "(hard limit 4). Split into focused capability changes.",
                                is_claude=is_claude,
                            )

        m_any = _rx_search(CHANGE_ANY_ARTIFACT_RE, rel, ci)
        if m_any and mode in ("delete", "archive"):
            slug = m_any.group(1)
            ch_dir, _ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            if ch_dir and _safe_is_dir(ch_dir) and _proposal_unchecked_decisions(ch_dir / "proposal.md"):
                return _deny(
                    is_agy,
                    f"Blocked: cannot delete/archive `changes/{slug}/` while `proposal.md` has unchecked `[DEC-NN]` items.",
                    is_claude=is_claude,
                )
        if mode == "archive":
            ch_dir, _ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            if ch_dir and _safe_is_dir(ch_dir):
                for md_f in sorted(ch_dir.glob("*.md")):
                    if re.search(r"\bESCALATE\b", _strip_markdown_fences(_safe_read_text(md_f))):
                        return _deny(
                            is_agy,
                            f"Blocked: cannot archive `changes/{ch_dir.name}/` while `{md_f.name}` still contains `ESCALATE`.",
                            is_claude=is_claude,
                        )
            continue

        m_prop = _rx_search(CHANGE_PROPOSAL_RE, rel, ci)
        if m_prop:
            slug = m_prop.group(1)
            _ch_dir, ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            abs_prop = repo_root / rel
            existed_on_disk = _safe_is_file(abs_prop)
            existing_text = _safe_read_text(abs_prop) if existed_on_disk else ""
            creating_new = (mode != "delete" and not existed_on_disk) or (mode == "create" and tool_name == "apply_patch")
            adding_dec = _adds_unchecked_dec(tool_name, tool_input, existing_text, rel, cwd=cwd, repo_root=repo_root)
            # Record state BEFORE any warn-mode return so same-turn lock stays intact!
            if creating_new or adding_dec:
                same_turn_created.add(slug)
                if ck:
                    same_turn_created.add(ck)
                if turn_key:
                    rec = _read_receipt(gdir, turn_key)
                    rec["created_proposals"] = sorted(set(rec.get("created_proposals", [])) | {slug, ck})
                    _write_receipt(gdir, turn_key, rec)
            elif existed_on_disk:
                for rk in (k for k in (turn_key, sess_key) if k):
                    rec = _read_receipt(gdir, rk)
                    rec["preexisting_proposals"] = sorted(set(rec.get("preexisting_proposals", [])) | {slug, ck})
                    _write_receipt(gdir, rk, rec)
            if _checks_off_or_deletes_dec(
                tool_name, tool_input, existing_text, existed_on_disk=existed_on_disk,
                target_rel=rel, cwd=cwd, repo_root=repo_root,
            ):
                if not existed_on_disk or slug in same_turn_created or ck in same_turn_created:
                    return _deny(
                        is_agy,
                        f"Blocked: cannot pre-check, check off, or remove `[DEC-NN]` in `{rel}` in the same turn it was created. "
                        "Halt and let the human review and reply in the next turn first.",
                        is_claude=is_claude,
                    )
        elif m_any and mode != "delete":
            slug = m_any.group(1)
            ch_dir, ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            # Creating handoff.md / learnings.md / workers/*.md / design.md inside an ALREADY-existing change MUST NOT lock it!
            proposal_already_exists = bool(ch_dir and _safe_is_file(ch_dir / "proposal.md") and slug not in same_turn_created and ck not in same_turn_created)
            if not _safe_exists(repo_root / rel) and not (proposal_already_exists and _rx_search(CHANGE_NON_LOCKING_ARTIFACT_RE, rel, ci)):
                same_turn_created.add(slug)
                if ck:
                    same_turn_created.add(ck)
                if turn_key:
                    rec = _read_receipt(gdir, turn_key)
                    rec["created_proposals"] = sorted(set(rec.get("created_proposals", [])) | {slug, ck})
                    _write_receipt(gdir, turn_key, rec)

    # Re-discover active changes (including any parked in this turn so self-parking cannot bypass Rule 3)
    managed, active = _active_changes(repo_root, include_parked_slugs=same_turn_parked)

    # Dynamic/unbounded inline script writes (or symlink-loop / ENAMETOOLONG targets) cannot bypass managed-repo guards
    resolved_rels = [_resolve_rel(raw_t, cwd, repo_root, case_insensitive=ci) for _, raw_t in targets]
    if managed and not _has_valid_emergency() and any(r == "<inline-script-write>" for r in resolved_rels):
        return _deny(
            is_agy,
            "Blocked: dynamic, unexpandable, or unresolvable shell/script write (<inline-script-write>) cannot be statically bounded to "
            "File Plan, living-spec, or metadata rules. Use explicit literal paths or structured edit tools.",
            is_claude=is_claude,
        )

    # H1: Block direct edits/deletes/copies to living specs (`specs/<cap>/spec.md` or capability dirs) while any active change is in flight
    if managed and active and not _has_valid_emergency():
        for mode, raw_target in targets:
            rel = _resolve_rel(raw_target, cwd, repo_root, case_insensitive=ci)
            if not rel:
                continue
            low_rel = rel.lower()
            is_index_md = low_rel in ("specs/index.md", "openspec/specs/index.md")
            is_living_dir = bool(
                not is_index_md
                and _rx_match(LIVING_SPEC_DIR_RE, rel, ci)
                and (mode == "delete" or tool_name in EXEC_TOOLS or _is_mcp_run_checks(tool_name))
            )
            if _rx_search(LIVING_SPEC_PATH_RE, rel, ci) or is_living_dir:
                slugs_str = ", ".join(f"`changes/{ch.name}/`" for ch in active)
                return _deny(
                    is_agy,
                    f"Blocked: cannot directly modify living spec `{rel}` while active change(s) ({slugs_str}) are in flight. "
                    "Update the delta under `changes/<slug>/specs/` and run `spec_check.py merge --write`.",
                    is_claude=is_claude,
                )

    srec_cap = _read_receipt(gdir, sess_key) if sess_key else {}
    captured_outs = set(srec_cap.get("captured_output_files", []))
    prod_targets_tier0: list[str] = []
    prod_targets_strict: list[str] = []
    for t_mode, raw_target in targets:
        rel = _resolve_rel(raw_target, cwd, repo_root, case_insensitive=ci)
        if not rel:
            continue
        # Opus P1-2: Deleting a session-captured output file (e.g., `rm out.txt` / `rm custom.txt`) is allowed in both Tier 0 and Tier 1
        if t_mode == "delete" and rel in captured_outs:
            continue
        if _is_production_source(rel, allow_companion_configs=True, repo_root=repo_root):
            prod_targets_tier0.append(rel)
        if _is_production_source(rel, allow_companion_configs=False, repo_root=repo_root):
            prod_targets_strict.append(rel)
    if not prod_targets_strict or not managed:
        return _allow(is_agy)

    if _has_valid_emergency():
        return _allow(is_agy)

    # Check if this call is purely reverting already-dirty tracked file(s) back to HEAD (`git checkout --` / `git restore`)
    is_only_revert, cur_reverted = _extract_git_head_revert_paths(tool_name, tool_input, cwd=cwd, repo_root=repo_root)
    if is_only_revert and cur_reverted:
        cur_dirty = _git_dirty_files(repo_root)
        if cur_dirty is not None and all(r in cur_dirty for r in cur_reverted) and not any(_is_structural_boundary(r) for r in cur_reverted):
            for rk in (k for k in (turn_key, sess_key) if k):
                rec = _read_receipt(gdir, rk)
                if "touched_source_files" in rec:
                    rec["touched_source_files"] = sorted(set(rec["touched_source_files"]) - cur_reverted)
                    _write_receipt(gdir, rk, rec)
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
        # Current-turn non-failed edits (pruned on git commit and git checkout -- / git restore)
        turn_edits: set[str] = set()
        if entries:
            for t_name, t_args in _iter_transcript_tool_calls(entries, only_current_turn=True, skip_failed=True):
                if _is_git_commit_call(t_name, t_args):
                    turn_edits = {f for f in turn_edits if dirty is not None and f in dirty}
                    continue
                is_rev, rev_paths = _extract_git_head_revert_paths(t_name, t_args, cwd=cwd, repo_root=repo_root)
                if rev_paths:
                    turn_edits -= rev_paths
                if is_rev:
                    continue
                for _, raw_p in _extract_edit_targets(t_name, t_args, cwd=cwd, repo_root=repo_root):
                    r = _resolve_rel(raw_p, cwd, repo_root, case_insensitive=ci)
                    if r and r not in captured_outs and _is_production_source(r, allow_companion_configs=True, repo_root=repo_root):
                        turn_edits.add(r)

        # Primary Tier 0 source of truth: git dirty files minus session baseline snapshot & captured outputs
        touched: set[str] = set(turn_edits)
        srec_t0 = _read_receipt(gdir, sess_key) if sess_key else {}
        t0_captured_outs = set(srec_t0.get("captured_output_files", [])) | captured_outs
        if dirty is not None:
            if sess_key and "baseline_dirty" not in srec_t0:
                srec_t0["baseline_dirty"] = sorted(dirty - turn_edits)
                _write_receipt(gdir, sess_key, srec_t0)
            baseline = set(srec_t0.get("baseline_dirty", []))
            for rel in dirty - baseline:
                if rel in t0_captured_outs:
                    continue
                if _is_production_source(rel, allow_companion_configs=True, repo_root=repo_root):
                    touched.add(rel)

        # Allow deleting a captured output file created in this session (e.g., `rm custom_out.txt`)
        if targets and all(m == "delete" for m, _ in targets) and prod_targets_tier0 and all(p in t0_captured_outs for p in prod_targets_tier0):
            return _allow(is_agy)

        # Always merge receipts filtered by current dirty state (covers Codex headless / no-transcript sessions)
        for rk in (k for k in (turn_key, sess_key) if k):
            for r in _read_receipt(gdir, rk).get("touched_source_files", []):
                if r in t0_captured_outs:
                    continue
                if dirty is None or r in dirty:
                    if _is_production_source(r, allow_companion_configs=True, repo_root=repo_root):
                        touched.add(r)

        projected = touched | set(prod_targets_tier0)
        # Opus P2: Allow a pure single-file rename (`mv A B` / `git mv A B`) under Tier 0 when no other source file is dirty
        is_single_mv_rename = (
            len(targets) == 2
            and targets[0][0] == "delete"
            and targets[1][0] == "update"
            and len(set(prod_targets_tier0)) == 2
            and not (touched - set(prod_targets_tier0))
        )
        if len(projected) > 1 and not is_single_mv_rename:
            files_list = ", ".join(sorted(projected))
            if approved_fileplan_slugs:
                slugs_str = ", ".join(f"`changes/{s}/`" for s in approved_fileplan_slugs)
                declared_u = approved_declared_union or set()
                unlisted_set = {p for p in prod_targets_tier0 if not _file_plan_matches(p, declared_u, case_insensitive=ci)} or set(prod_targets_tier0)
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
    legacy_stock = [
        ch for ch in active
        if ch.name not in same_turn_created and _ch_key(ch) not in same_turn_created and _is_legacy_stock_openspec(ch, repo_root)
    ]
    gated = [ch for ch in active if ch not in legacy_stock]
    if not gated:
        check_leg = set(prod_targets_tier0) or set(prod_targets_strict)
        for ch in legacy_stock:
            declared_leg = _change_declared_files(ch)
            if (declared_leg and all(_file_plan_matches(p, declared_leg, case_insensitive=ci) for p in check_leg)) or (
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
        ck = _ch_key(ch)
        if ch.name in same_turn_created or ck in same_turn_created:
            blocking_errors.append((
                ch,
                f"Blocked: `changes/{ch.name}/` was created or given new open decisions in this same turn. "
                "Halt and present the proposal/decisions for explicit human sign-off before editing product code.",
            ))
            continue
        errs = _validate_active_change(ch, baseline_ref=sess_base_head)
        if errs:
            blocking_errors.append((ch, f"Blocked: active `changes/{ch.name}/` is not approved/valid ({errs[0]})."))
        else:
            declared = _change_declared_files(ch)
            if declared:
                valid_declared.append((ch, declared))
            elif (
                _is_grandfathered_change(ch, repo_root, meta_written_by_agent=(ch.name in same_turn_meta_written or ck in same_turn_meta_written))
                or bool(_change_capacity_status(ch, baseline_ref=sess_base_head).get("hist_over"))
            ):
                grandfathered_undeclared.append(ch)
            else:
                valid_undeclared.append(ch)

    # 1) Same-turn unapproved change or blocking error whose declared File Plan overlaps our targets denies immediately
    for ch, msg in blocking_errors:
        declared = _change_declared_files(ch)
        if ch.name in same_turn_created or _ch_key(ch) in same_turn_created or (declared and any(_file_plan_matches(p, declared, case_insensitive=ci) for p in prod_set)):
            return _deny(is_agy, msg, is_claude=is_claude)

    # 2) Explicit File Plan match (exact or valid depth >= 2 narrow glob; supports multi-change union for cross-change batch edits)
    check_set = set(prod_targets_tier0) or prod_set
    approved_union: set[str] = set()
    for _, declared in valid_declared:
        approved_union.update(declared)
    for ch in legacy_stock:
        approved_union.update(_change_declared_files(ch))
    if approved_union and all(_file_plan_matches(p, approved_union, case_insensitive=ci) for p in check_set):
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

    # 4) H2 (BEFORE grandfathered undeclared!): In-progress approved change WITH File Plan immediately denies unlisted production files
    active_declared = [(ch, declared) for ch, declared in valid_declared if _change_has_unchecked_tasks(ch)]
    if active_declared and prod_targets_tier0:
        slugs_str = ", ".join(f"`changes/{ch.name}/`" for ch, _ in active_declared)
        unlisted = ", ".join(sorted(
            {p for p in prod_targets_tier0 if not any(_file_plan_matches(p, d, case_insensitive=ci) for _, d in active_declared)}
            or set(prod_targets_tier0)
        ))
        return _deny(
            is_agy,
            f"Blocked (outside approved File Plan): {unlisted} is not listed in the File Plan of "
            f"in-progress {slugs_str}. If in scope, add `- [Modify] <path>` (or a depth >= 2 narrow glob) "
            "to its `design.md` or `tasks.md` and inform the user of the scope update.",
            is_claude=is_claude,
        )

    # 5) Grandfathered or historical [DRAIN-ONLY] undeclared changes with open tasks allow non-structural files (+ 1-time notice)
    for ch in grandfathered_undeclared + [c for c in legacy_stock if not _change_declared_files(c)]:
        if _change_has_unchecked_tasks(ch):
            if sess_key:
                srec_fp = _read_receipt(gdir, sess_key)
                warned = set(srec_fp.get("fp_warned", []))
                if ch.name not in warned:
                    warned.add(ch.name)
                    srec_fp["fp_warned"] = sorted(warned)
                    _write_receipt(gdir, sess_key, srec_fp)
                    print(
                        f"[guard_check notice] changes/{ch.name}/ has no ## File Plan (historical/drain-only; structural boundaries remain guarded)",
                        file=sys.stderr,
                    )
            return _allow(is_agy)

    # 6) Remaining blocking errors on active changes (prevents unapproved changes with File Plan from leaking into Tier 0)
    if blocking_errors:
        return _deny(is_agy, blocking_errors[0][1], is_claude=is_claude)

    # 7) H5: New undeclared changes (or finished File-Plan changes awaiting archive) fall back to Tier 0 single-file boundary
    approved_fp_slugs = [ch.name for ch, _ in valid_declared]
    approved_declared_union = set().union(*(d for _, d in valid_declared)) if valid_declared else set()
    undeclared_open = [ch.name for ch in valid_undeclared if _change_has_unchecked_tasks(ch)]
    return _run_tier0_gate(
        approved_fileplan_slugs=approved_fp_slugs or None,
        approved_declared_union=approved_declared_union,
        undeclared_slugs=undeclared_open or None,
    )


def _read_git_head_fast(repo_dir: Path) -> str | None:
    """Pure file I/O (<1ms, zero subprocess) git HEAD SHA lookup for SessionStart version-lag check."""
    git_entry = repo_dir / ".git"
    if git_entry.is_file():
        try:
            txt = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
            if txt.startswith("gitdir:"):
                gd = Path(txt.split(":", 1)[1].strip())
                git_entry = gd if gd.is_absolute() else (repo_dir / gd)
        except OSError:
            return None
    if not git_entry.is_dir():
        return None
    try:
        head = (git_entry / "HEAD").read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None
    if not head.startswith("ref:"):
        return head if len(head) >= 7 else None
    ref_name = head.split(":", 1)[1].strip()
    ref_file = git_entry / ref_name
    if ref_file.is_file():
        try:
            return ref_file.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            return None
    packed = git_entry / "packed-refs"
    if packed.is_file():
        try:
            for ln in packed.read_text(encoding="utf-8", errors="ignore").splitlines():
                if not ln or ln.startswith(("#", "^")):
                    continue
                parts = ln.split()
                if len(parts) >= 2 and parts[1] == ref_name:
                    return parts[0]
        except OSError:
            return None
    return None


def _compute_core_digest(repo_dir: Path) -> str | None:
    rel_files = (
        "install.sh",
        "toolkit/rules/core.md",
        "toolkit/engineering/skills/spec/scripts/spec_check.py",
        "toolkit/hooks/guard-check/guard_check.py",
        "toolkit/hooks/claim-check/claim_check.py",
    )
    h = hashlib.sha256()
    found = 0
    for rel in rel_files:
        p = repo_dir / rel
        if p.is_file():
            try:
                h.update(rel.encode("utf-8"))
                h.update(b"\x00")
                h.update(p.read_bytes())
                found += 1
            except OSError:
                return None
    return h.hexdigest()[:16] if found else None


def _check_version_lag(gdir: Path, session_id: str) -> str | None:
    """<1ms offline check comparing sibling `version.json` against source repo; deduped once per session."""
    vf_env = os.environ.get("TOOLKIT_VERSION_FILE", "").strip()
    vpath = Path(vf_env) if vf_env else Path(__file__).resolve().with_name("version.json")
    if not vpath.is_file():
        return None
    dedup_key = f"ver:{vpath}:{session_id or 'default'}"
    if _read_receipt(gdir, dedup_key).get("shown"):
        return None
    try:
        meta = json.loads(vpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(meta, dict):
        return None
    src_raw = str(meta.get("source_repo") or "").strip()
    if not src_raw:
        return None
    src_dir = Path(src_raw)
    if not src_dir.is_dir():
        return None
    inst_sha = str(meta.get("head_sha") or "").strip()
    inst_digest = str(meta.get("core_digest") or "").strip()
    cur_sha = _read_git_head_fast(src_dir) or ""
    cur_digest = _compute_core_digest(src_dir) or ""
    behind_sha = bool(inst_sha and cur_sha and inst_sha != cur_sha)
    behind_digest = bool(inst_digest and cur_digest and inst_digest != cur_digest)
    if not (behind_sha or behind_digest):
        return None
    _write_receipt(gdir, dedup_key, {"shown": True})
    inst_short = inst_sha[:7] if inst_sha else "unknown"
    cur_short = cur_sha[:7] if cur_sha else "unknown"
    dirty_note = " + local edits" if (behind_digest and not behind_sha) else (" + edits" if (behind_digest and behind_sha) else "")
    return (
        f"[ai-toolkit] Installed copy ({inst_short}) is behind source repo ({cur_short}{dirty_note}). "
        f"Run `{src_dir}/install.sh all --apply` (or `update.sh --no-external --yes`) to sync hooks & skills."
    )


def _extract_capture_output_rels(tool_name: str, tool_input: object, cwd: Path, repo_root: Path) -> list[str]:
    """Return repo-relative paths written via output-capture redirects (e.g. `pytest > custom_out.txt`)."""
    if tool_name not in EXEC_TOOLS and not _is_mcp_run_checks(tool_name):
        return []
    out_rels: list[str] = []
    ci = _is_case_insensitive_fs(repo_root)
    for cmd, cmd_cwd in _extract_shell_commands_with_cwd(tool_name, tool_input, base_cwd=cwd):
        if ">" not in cmd:
            continue
        marked, _ = _parse_heredocs(cmd)
        for seg, _, _, _ in _split_segments_with_scopes(marked):
            if ">" not in seg:
                continue
            unquoted = _strip_quoted_text(seg)
            seg_no_redir = seg
            redirs: list[str] = []
            for m in REDIRECT_RE.finditer(seg):
                if m.start() < len(unquoted) and unquoted[m.start()] == " ":
                    continue
                t = m.group(1) or m.group(2) or m.group(3) or ""
                if t:
                    redirs.append(t)
                seg_no_redir = seg_no_redir[: m.start()] + " " + seg_no_redir[m.end() :]
            tokens = _strip_env_and_sudo(_shlex_tokens(seg_no_redir))
            for tgt in redirs:
                if _is_output_capture_redirect(seg, tokens, tgt):
                    rel = _resolve_rel(tgt, cmd_cwd or cwd, repo_root, case_insensitive=ci)
                    if rel and rel != "<inline-script-write>":
                        out_rels.append(rel)
    return out_rels


def _check_commit_capacity_guard(tool_name: str, tool_input: object, repo_root: Path, baseline_head: str | None) -> str | None:
    """Prevent laundering an oversized new change (>24 reqs / >4 caps) or ratchet violation into HEAD via `git commit`."""
    if not _is_git_commit_call(tool_name, tool_input):
        return None
    managed, active = _active_changes(repo_root)
    if not managed or not active:
        return None
    for ch in active:
        cap_st = _change_capacity_status(ch, baseline_ref=baseline_head or "HEAD")
        if cap_st.get("ratchet_exceeded_reasons"):
            return (
                f"Blocked: cannot commit `changes/{ch.name}/` with [DRAIN-ONLY] ratchet violation "
                f"({cap_st['ratchet_exceeded_reasons'][0]}). Revert additions or split into a new change."
            )
        if not cap_st.get("legacy_unscoped") and not cap_st.get("hist_over"):
            if cap_st.get("over_reqs_hard"):
                return (
                    f"Blocked: cannot commit new `changes/{ch.name}/` with {cap_st.get('reqs')} requirements "
                    f"(hard limit {cap_st.get('max_deltas_limit')}). Split before committing."
                )
            if cap_st.get("over_caps_hard"):
                return (
                    f"Blocked: cannot commit new `changes/{ch.name}/` with {cap_st.get('caps')} capabilities "
                    "(hard limit 4). Split before committing."
                )
    return None


def evaluate(payload: dict) -> dict:
    is_agy = _is_antigravity(payload)
    is_claude = _is_claude_code(payload)
    gdir = _receipt_dir()

    # Carbon Design #4: Native SessionStart version-lag notice (AGY injectSteps / Claude additionalContext, <1ms offline)
    ev_name = str(payload.get("hookEventName") or payload.get("hook_event_name") or "")
    if ev_name == "SessionStart":
        sid = str(payload.get("conversationId") or payload.get("session_id") or "")
        lag_msg = _check_version_lag(gdir, sid)
        if not lag_msg:
            return {}
        if is_agy:
            return {"injectSteps": [{"type": "systemMessage", "content": lag_msg, "metadata": {"user_markdown": lag_msg}}]}
        print(lag_msg, file=sys.stderr)
        return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": lag_msg}}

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
    eff_cwd = _tool_cwd(_parse_args(tool_input), cwd) or cwd
    cwd_repo_root = _find_repo_root(eff_cwd)

    # Opus P1-5 + P0-1: Snapshot session `baseline_dirty` AND `baseline_head` on VERY FIRST tool call in a managed repo
    cwd_managed = _find_managed_root_for_path(eff_cwd)
    early_base_head: str | None = None
    if cwd_managed is not None and session_id:
        early_sess_key = f"sess:{cwd_managed}:{session_id}"
        early_srec = _read_receipt(gdir, early_sess_key)
        s_changed = False
        if "baseline_dirty" not in early_srec:
            d0 = _git_dirty_files(cwd_managed)
            if d0 is not None:
                early_srec["baseline_dirty"] = sorted(d0)
                s_changed = True
        if "baseline_head" not in early_srec:
            h0 = _git_head_sha(cwd_managed)
            if h0:
                early_srec["baseline_head"] = h0
                s_changed = True
        if "baseline_reflog_len" not in early_srec:
            try:
                rf0 = subprocess.run(
                    ["git", "log", "-g", "--format=%H", "HEAD"],
                    cwd=cwd_managed, capture_output=True, text=True, check=False, timeout=2,
                )
                if rf0.returncode == 0:
                    early_srec["baseline_reflog_len"] = len([ln for ln in rf0.stdout.splitlines() if ln.strip()])
                    s_changed = True
            except (OSError, subprocess.SubprocessError):
                pass
        early_base_head = str(early_srec.get("baseline_head") or "") or None
        cap_rels = _extract_capture_output_rels(tool_name, tool_input, eff_cwd, cwd_managed)
        if cap_rels:
            merged_cap = sorted(set(early_srec.get("captured_output_files", [])) | set(cap_rels))
            if merged_cap != early_srec.get("captured_output_files"):
                early_srec["captured_output_files"] = merged_cap
                s_changed = True
        if s_changed:
            _write_receipt(gdir, early_sess_key, early_srec)

    def _allow_with_notice() -> dict:
        if not is_agy:
            lag_msg = _check_version_lag(gdir, session_id)
            if lag_msg:
                print(lag_msg, file=sys.stderr)
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": lag_msg}}
        return _allow(is_agy)

    # Rule 1: Global high-risk Worker guardrails (ALWAYS enforced, even in default warn mode)
    global_err = _check_global_guardrails(tool_name, tool_input, cwd_repo_root, cwd=cwd)
    if global_err:
        return _deny(is_agy, global_err, hard=True, is_claude=is_claude)

    # Carbon Design #3: Block committing a new oversized change or [DRAIN-ONLY] ratchet violation into HEAD
    if cwd_managed is not None:
        commit_cap_err = _check_commit_capacity_guard(tool_name, tool_input, cwd_managed, early_base_head)
        if commit_cap_err:
            return _deny(is_agy, commit_cap_err, is_claude=is_claude)

    targets = _extract_edit_targets(tool_name, tool_input, cwd=cwd, repo_root=cwd_repo_root)
    if not targets:
        return _allow_with_notice()

    # Opus P0-3: Group targets by each target's own managed root (supports out-of-repo cwd & monorepo sub-packages!)
    root_groups: dict[Path, list[tuple[str, str]]] = {}
    fallback_root = cwd_managed if cwd_managed is not None else cwd_repo_root
    for mode, raw_t in targets:
        target_root: Path | None = None
        if raw_t != "<inline-script-write>":
            p = Path(_expand_tilde(raw_t))
            if not p.is_absolute():
                p = eff_cwd / p
            target_root = _find_managed_root_for_path(p)
        chosen = target_root if target_root is not None else fallback_root
        root_groups.setdefault(chosen, []).append((mode, raw_t))

    for target_root, group_targets in root_groups.items():
        res = _evaluate_for_root(
            repo_root=target_root,
            targets=group_targets,
            payload=payload,
            tool_name=tool_name,
            tool_input=tool_input,
            cwd=eff_cwd,
            transcript_path=transcript_path,
            session_id=session_id,
            turn_id=turn_id,
            is_agy=is_agy,
            is_claude=is_claude,
            gdir=gdir,
        )
        if res != _allow(is_agy):
            return res
    return _allow_with_notice()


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
