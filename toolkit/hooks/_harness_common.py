#!/usr/bin/env python3
"""Shared zero-dependency core for ai-toolkit hooks (`guard_check.py` & `claim_check.py`).

Layer 0 foundation:
  - Canonical constants, guard mode (`TOOLKIT_GUARD_MODE` env + sibling `version.json`), and unified JSONL warn logging
  - ELOOP-safe path resolution (Py3.9-3.15), FS case normalization, and managed-repo root discovery
  - Markdown/YAML/File Plan/proposal/change-phase helpers delegating to `spec_check.py` when present
  - HOME-isolated session receipt storage (`~/.cache/ai-toolkit/guard-state`)
  - 3-host protocol & tail-window transcript loading (Claude Code, Codex, Antigravity)

Git ground-truth helpers live in `_harness_git.py`; Shell/AST/JS analysis lives in `_harness_shell.py`.
Python 3.9+ stdlib only; no external dependencies.
"""
from __future__ import annotations

from datetime import datetime, timezone
import errno
from functools import lru_cache
import hashlib
import importlib.util
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Callable

# ---- Shared constants & canonical declarative regexes --------------------------------------

EDIT_TOOLS = frozenset({
    "Edit", "MultiEdit", "Write", "NotebookEdit",
    "edit_file", "write_file",
    "write_to_file", "replace_file_content", "multi_replace_file_content",
    "apply_patch",
})
EXEC_TOOLS = frozenset({
    "Bash", "run_command", "exec_command", "shell", "shell_command", "unified_exec",
})
RUN_TOOL_PREFIXES = (
    "mcp__playwright__", "mcp__chrome", "mcp__claude-in-chrome__",
    "mcp__claude_browser__", "browser_",
)
SUBAGENT_TOOLS = frozenset({
    "Agent", "Task", "SendMessage",
    "invoke_subagent", "send_message", "swarm", "run_workflow",
    "spawn_agent", "subagent", "dispatch_agent",
})
MCP_APPLY_EDITS_RE = re.compile(r"(?:^|[_-])(?:fast_)?apply_edits$")
MCP_RUN_CHECKS_RE = re.compile(r"(?:^|[_-])(?:fast_)?run_checks$")
PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(?:(Add|Update|Delete)\s+File|(Move)\s+to):\s+(.+?)\s*$", re.M)
UNCHECKED_DEC_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[[^xX\]]\]\s*.*\[DEC-[A-Z0-9-]+\]", re.M)
CHECKED_DEC_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[[xX]\]\s*.*\[DEC-[A-Z0-9-]+\]", re.M)
UNCHECKED_BOX_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[[^xX\]]\]\s*(.*)$")
CHECKED_BOX_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[[xX]\]\s*(.*)$")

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
EXPLICIT_NONZERO_EXIT_RE = re.compile(
    r"(?:^|\n)\s*(?:Exit code|Command exited with code|Process exited with code|VERIFY FAIL \(exit)\s*:?\s*[1-9]\d*\b",
    re.I,
)
FAILED_OUTPUT_RE = re.compile(
    r"(?:^|\n)\s*(?:Exit code|Command exited with code|Process exited with code|VERIFY FAIL \(exit)\s*:?\s*[1-9]\d*|"
    r'"exit_code"\s*:\s*[1-9]\d*|exec_command failed:|'
    r'"permissionDecision"\s*:\s*"deny"|"decision"\s*:\s*"deny"|'
    r"apply_patch verification failed|Failed to (?:read file|find expected lines)",
    re.I,
)

SECRET_BASENAME_RE = re.compile(
    r"^(?:\.env(?:\..+)?|id_rsa(?:\.pub)?|id_ed25519(?:\.pub)?|id_ecdsa(?:\.pub)?|.*\.pem|.*\.key|.*\.p12|.*\.pfx)$",
    re.I,
)
SAFE_ENV_BASENAME_RE = re.compile(r"^\.env\.(?:example|sample|template|dist|schema)$", re.I)

NON_PROD_PREFIXES = (
    "specs/", "openspec/", "changes/", "docs/", ".harness/", "tests/", "test/", "__tests__/",
    "build/", "dist/", "out/", "target/", ".cache/", "coverage/",
)
TEST_DIR_SEG_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|testdata|__snapshots__|androidTest|unitTests?|integrationTests?|e2e)/",
    re.I,
)
LOCKFILE_BASENAMES = frozenset({
    "cargo.lock", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
    "bun.lock", "bun.lockb", "uv.lock", "poetry.lock", "pipfile.lock",
    "gemfile.lock", "go.sum", "go.work.sum", "composer.lock", "flake.lock",
    "mix.lock", "pubspec.lock", "podfile.lock", "package.resolved",
    "packages.lock.json", "gradle.lockfile", "npm-shrinkwrap.json", ".terraform.lock.hcl",
})
SNAPSHOT_SUFFIXES = (".snap", ".snapshot")
COMPANION_CONFIG_BASENAMES = LOCKFILE_BASENAMES | frozenset({
    "pyproject.toml", "package.json", "cargo.toml", "go.mod", "gemfile",
    "requirements.txt", "requirements-dev.txt",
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
    "mypy", "pyright", "tsc", "eslint", "ruff", "flake8", "pylint", "coverage", "gotestsum",
    "git", "diff", "ls", "find", "rg", "grep", "ps", "env", "time", "wc", "du", "df",
})
EPHEMERAL_CLEANUP_DIRS = frozenset({
    ".pytest_cache", "__pycache__", ".mypy_cache", ".ruff_cache", ".tox", ".nox",
    ".venv", "venv", "node_modules", ".cache", ".nyc_output",
    ".next", ".nuxt", ".svelte-kit", ".parcel-cache", ".turbo",
    "htmlcov", ".eggs",
})
ROOT_BUILD_ARTIFACT_DIRS = frozenset({"dist", "build", "out", "target", "coverage"})
MONOREPO_SUBPKG_ROOTS = frozenset({"packages", "apps", "services", "modules", "libs"})
EPHEMERAL_GLOB_SUFFIXES = (".log", ".out", ".err", ".tmp", ".bak", ".orig", ".pyc", ".pyo", ".swp")
EPHEMERAL_ARTIFACT_BASENAME_RE = re.compile(
    r"^(?:\.coverage(?:\..+)?|coverage\.xml|cobertura\.xml|junit[^/]*\.xml|test-results[^/]*\.xml|report\.xml|\.ds_store|thumbs\.db)$",
    re.I,
)
UNTRACKED_ARTIFACT_SUFFIXES = (
    ".sqlite", ".sqlite3", ".db", ".db-wal", ".db-shm",
    ".pyc", ".pyo", ".class", ".o", ".obj", ".so", ".dylib", ".dll",
    ".whl", ".egg", ".lcov", ".gcda", ".gcno", ".profraw", ".profdata",
    ".tsbuildinfo",
)
UNTRACKED_REPORT_BASENAME_RE = re.compile(
    r"^(?:build[-_]?info|build[-_]?manifest|test[-_]?results|coverage|coverage[-_]?summary|"
    r"coverage[-_]?final|playwright[-_]?report|vitest[-_]?results|jest[-_]?results)\.json$",
    re.I,
)
_SOURCE_TREE_DIRS = frozenset({
    "src", "lib", "app", "pkg", "internal", "cmd", "components", "locales", "i18n", "schemas", "config",
})
_UNTRACKED_MEDIA_TEST_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf")
_NON_TEST_ASSET_DIRS = _SOURCE_TREE_DIRS | frozenset({"public", "static", "assets"})
CAPTURE_TXT_BASENAME_RE = re.compile(
    r"^(?:log|results|test[-_]?results|pytest[-_]?out|test[-_]?out|out|output|stdout|stderr|benchmark|profile)[^/]*\.txt$",
    re.I,
)
CONFIG_TXT_BASENAMES = frozenset({
    "cmakelists.txt", "robots.txt", "humans.txt", "security.txt", "llms.txt",
})
SCRATCH_TARGET_RE = re.compile(r"^(?:/dev/|/tmp(?:/|$)|/private/tmp(?:/|$)|/var/folders/|\$TMPDIR(?:/|$)|\$\{TMPDIR\}(?:/|$))")
CONTENT_WRITERS_RE = re.compile(r"^\s*(?:echo|printf|cat|tee)\b")
TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:test_[^/]+|[^/]+_test\.[^/]+|[^/]+\.(?:test|spec)\.[^/]+|[A-Za-z0-9_]+(?:Test|Tests|IT|Spec)\.[^/]+)$",
)
STRUCTURAL_BOUNDARY_RE = re.compile(
    r"(?:^|/)migrations/|\.sql$|(?:^|/)schema\.[^/]+$|\.tf(?:\.json|vars)?$|(?:^|/)Dockerfile[^/]*$|(?:^|/)\.github/workflows/",
    re.I,
)
LIVING_SPEC_PATH_RE = re.compile(r"^(?:openspec/)?specs/(?!changes(?:/|$)).+/spec\.md$")

_FP_PATH_CHARS = r"\w./@()+\[\]*$-"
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

SHELL_PROGS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
HEREDOC_INTERPRETER_RE = re.compile(
    r"^\s*(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*)(?:(?:sudo|env|command|nohup|time|nice|exec|doas|stdbuf)\s+)*"
    r"(?:python(?:\d+(?:\.\d+)*)?|node|bash|sh|zsh|perl|ruby|php|osascript)\b"
)
_SHELL_WORD_ATOM_PAT = r"""(?:\$'(?:\\.|[^'\\\n])*'|\$\((?:[^()\n]|\([^()\n]*\))*\)|`[^`\n]*`|'[^'\n]*'|"(?:\\.|[^"\\\n])*"|\\[^\n]|[^\s|&;<>()'"\\\n])+"""
_HEREDOC_OPENER_RE = re.compile(rf"""(?<!<)<<(-?)\s*(?!<)({_SHELL_WORD_ATOM_PAT})""")
REDIRECT_RE = re.compile(rf"""(?<![>])(?:&>>?|>&(?![ \t]*(?:\d+|-)(?:\s|$|[|&;<>)\x60"']))|(?:[012])?(?:>>?|>\|\s*))\s*(?!&)({_SHELL_WORD_ATOM_PAT})""")
INPUT_REDIRECT_RE = re.compile(rf"""(?<![<])<\s*(?![<&])({_SHELL_WORD_ATOM_PAT})""")

RECEIPT_TTL_SECONDS = 24 * 3600
EMERGENCY_MAX_TTL_SECONDS = 24 * 3600 + 60
TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024
MAX_SHELL_PARSE_BYTES = 131_072
MAX_CONTENT_HASH_BYTES = 16 * 1024 * 1024
MAX_TOTAL_HASH_BYTES = 128 * 1024 * 1024


# ---- Guard mode & unified JSONL warn logging -----------------------------------------------

def read_guard_mode(script_file: str | Path | None = None) -> str:
    """Resolve active guard mode: `TOOLKIT_GUARD_MODE` env overrides sibling `version.json`, defaulting to `enforce`."""
    env_mode = os.environ.get("TOOLKIT_GUARD_MODE", "").strip().lower()
    if env_mode in ("warn", "enforce"):
        return env_mode
    vf_env = os.environ.get("TOOLKIT_VERSION_FILE", "").strip()
    cands: list[Path] = []
    if vf_env:
        cands.append(Path(vf_env))
    if script_file is not None:
        cands.append(Path(script_file).resolve().with_name("version.json"))
    cands.append(Path(__file__).resolve().with_name("version.json"))
    for vpath in cands:
        if vpath.is_file():
            try:
                meta = json.loads(vpath.read_text(encoding="utf-8"))
                if isinstance(meta, dict):
                    gm = str(meta.get("guard_mode") or "").strip().lower()
                    if gm in ("warn", "enforce"):
                        return gm
            except (OSError, json.JSONDecodeError):
                pass
    return "enforce"


def guard_warn_log_path() -> Path:
    override = os.environ.get("TOOLKIT_GUARD_LOG", "").strip()
    return Path(override) if override else (Path.home() / ".cache" / "ai-toolkit" / "guard-warn.log")


def log_guard_warning(
    hook_or_msg: str,
    reason: str | None = None,
    *,
    mode: str = "warn",
    hard: bool = False,
) -> None:
    """Emit a single-line human warning to stderr and a single-line JSONL record to `guard-warn.log`."""
    if reason is None:
        hook, text = "toolkit-hook", hook_or_msg
    else:
        hook, text = hook_or_msg, reason
    first_line = text.splitlines()[0] if text else ""
    stderr_tag = "guard_check warn" if hook == "guard-check" and mode == "warn" else (f"{hook} {mode}" if mode == "warn" else hook)
    print(f"[{stderr_tag}] {first_line}", file=sys.stderr)
    try:
        log_path = guard_warn_log_path()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": int(time.time()),
            "hook": hook,
            "mode": mode,
            "hard": hard,
            "reason": text,
        }
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ---- Safe path, FS casing & spec_check loader ----------------------------------------------

def _safe_resolve(p: Path) -> Path | None:
    """Resolve path safely; returns None on ELOOP symlink loops (even on child paths `loop_a/foo.py`) across Py3.9-3.15."""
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


def _file_sha256(p: Path) -> str:
    try:
        if not p.is_file():
            return ""
        st = p.stat()
        if st.st_size > MAX_CONTENT_HASH_BYTES:
            return f"stat:{st.st_size}:{st.st_mtime_ns}"
        return hashlib.sha256(p.read_bytes()).hexdigest()
    except (OSError, RuntimeError):
        return ""


def _expand_tilde(target: str) -> str:
    if target == "~" or target.startswith("~/"):
        return os.path.expanduser(target)
    return target


def _norm_repo_rel(raw: str) -> str:
    norm = posixpath.normpath(unicodedata.normalize("NFC", raw.replace("\\", "/")))
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _strip_dot_slash(p: str) -> str:
    while p.startswith("./"):
        p = p[2:]
    return p


def _filter_container_dir_updates(
    targets: list[tuple[str, str]],
    cwd: Path | None,
    *,
    case_insensitive: bool = False,
) -> list[tuple[str, str]]:
    """Drop container-directory `update` targets ONLY when concrete child `update` targets beneath them exist."""
    if len(targets) < 2:
        return list(targets)
    norms: list[str] = []
    update_norms: set[str] = set()
    for m, rt in targets:
        s = str(rt).strip()
        if not s or s == "<inline-script-write>":
            norms.append("")
            continue
        p = Path(_expand_tilde(s))
        if not p.is_absolute() and cwd is not None:
            p = cwd / p
        rp = _safe_resolve(p)
        n = (rp or p).as_posix().rstrip("/") or "/"
        if case_insensitive:
            n = n.lower()
        norms.append(n)
        if m == "update":
            update_norms.add(n)
    out: list[tuple[str, str]] = []
    for (m, rt), n in zip(targets, norms):
        if m == "update" and n:
            prefix = "/" if n == "/" else (n + "/")
            if any(un != n and un.startswith(prefix) for un in update_norms):
                continue
        out.append((m, rt))
    return out


def _is_secret_path(path_str: str) -> bool:
    base = Path(path_str).name
    return not SAFE_ENV_BASENAME_RE.match(base) and bool(SECRET_BASENAME_RE.match(base))


def _is_safe_env_template(path_str: str) -> bool:
    return bool(SAFE_ENV_BASENAME_RE.match(Path(path_str).name))


_CI_FS_CACHE: dict[str, bool] = {}


def _is_case_insensitive_fs(root: Path) -> bool:
    key = str(root)
    if key in _CI_FS_CACHE:
        return _CI_FS_CACHE[key]
    res = sys.platform == "darwin" or os.name == "nt"
    try:
        entries = list(root.iterdir())
        for entry in entries[:20]:
            name = entry.name
            swapped = name.swapcase()
            if swapped != name:
                alt = root / swapped
                if alt.exists():
                    try:
                        res = os.path.samefile(entry, alt)
                    except OSError:
                        res = True
                    break
                res = False
                break
    except OSError:
        pass
    _CI_FS_CACHE[key] = res
    return res


def _canonicalize_on_disk(rel: str, repo_root: Path, case_insensitive: bool) -> str:
    """Resolve each path component to its real on-disk directory entry name on case-insensitive filesystems."""
    if not case_insensitive or not rel:
        return rel
    parts = [p for p in rel.split("/") if p]
    cur = repo_root
    out: list[str] = []
    for idx, part in enumerate(parts):
        if _safe_is_dir(cur):
            matched: str | None = None
            try:
                low = part.casefold()
                for child in cur.iterdir():
                    if child.name.casefold() == low:
                        matched = child.name
                        break
            except OSError:
                matched = None
            if matched is not None:
                out.append(matched)
                cur = cur / matched
                continue
        if idx == 0 and part.casefold() in ("specs", "openspec", "changes"):
            out.append(part.lower())
            cur = cur / part.lower()
        elif idx == 1 and out and out[0] in ("specs", "openspec") and part.casefold() in ("changes", "specs"):
            out.append(part.lower())
            cur = cur / part.lower()
        elif part.casefold() in (".openspec.yaml", "spec.md", "proposal.md", "tasks.md", "design.md", "archive"):
            out.append(part.lower())
            cur = cur / part.lower()
        else:
            out.append(part)
            cur = cur / part
    return "/".join(out)


_SPEC_CHECK_MOD: list[object | None] = []


def _load_spec_check():
    """Dynamically load `spec_check.py` (once per process) from repo or installed skills store."""
    if _SPEC_CHECK_MOD:
        return _SPEC_CHECK_MOD[0]
    here = Path(__file__).resolve()
    candidates = [
        here.parents[1] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py",
        here.parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py",
        Path.home() / ".agents" / "skills" / "spec" / "scripts" / "spec_check.py",
        Path.home() / ".claude" / "skills" / "spec" / "scripts" / "spec_check.py",
        Path.home() / ".gemini" / "config" / "skills" / "spec" / "scripts" / "spec_check.py",
    ]
    for cand in candidates:
        if cand.is_file():
            try:
                spec = importlib.util.spec_from_file_location("_toolkit_spec_check", cand)
                if spec and spec.loader:
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules["_toolkit_spec_check"] = mod
                    spec.loader.exec_module(mod)
                    _SPEC_CHECK_MOD.append(mod)
                    return mod
            except Exception:
                continue
    _SPEC_CHECK_MOD.append(None)
    return None


def _has_root_proposal(cand: Path) -> bool:
    changes = cand / "changes"
    if not _safe_is_dir(changes):
        return False
    try:
        return any(
            _safe_is_dir(d) and d.name != "archive" and _safe_is_file(d / "proposal.md")
            for d in changes.iterdir()
        )
    except OSError:
        return False


def _is_managed_repo_dir(cand: Path) -> bool:
    """True when `cand` is a spec-managed repository root (all 3 layouts; never a change dir or `archive/`)."""
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_managed_repo"):
        return bool(mod.is_managed_repo(cand))
    if cand.name == "openspec" and not _safe_exists(cand / ".git"):
        return False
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


def _find_managed_root_for_path(start: Path | str | None) -> Path | None:
    if not start:
        return None
    p_start = Path(start)
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "find_managed_root"):
        try:
            return mod.find_managed_root(p_start)
        except Exception:
            pass
    cur = p_start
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


def _find_git_worktree_root(path: Path | None) -> Path | None:
    """Return the enclosing directory containing `.git` (file or dir) with zero subprocesses."""
    if path is None:
        return None
    p = _safe_resolve(path) or path
    cur = p if _safe_is_dir(p) else p.parent
    for cand in (cur, *cur.parents):
        if _safe_exists(cand / ".git"):
            return cand
    return None


def _read_git_common_dir_fast(path: Path | None) -> Path | None:
    """Return resolved git common-dir path via pure filesystem inspection (zero subprocesses)."""
    if path is None:
        return None
    p = _safe_resolve(path) or path
    cur = p if _safe_is_dir(p) else p.parent
    for cand in (cur, *cur.parents):
        dot_git = cand / ".git"
        if _safe_is_dir(dot_git):
            return _safe_resolve(dot_git) or dot_git
        if _safe_is_file(dot_git):
            raw = _safe_read_text(dot_git).strip()
            if raw.lower().startswith("gitdir:"):
                gd_raw = Path(raw.split(":", 1)[1].strip())
                gd = gd_raw if gd_raw.is_absolute() else (cand / gd_raw)
                gd_r = _safe_resolve(gd) or gd
                comm = gd_r / "commondir"
                if _safe_is_file(comm):
                    c_raw = Path(_safe_read_text(comm).strip())
                    c_p = c_raw if c_raw.is_absolute() else (gd_r / c_raw)
                    return _safe_resolve(c_p) or c_p
                return gd_r
            return None
    return None


def _find_repo_root(start: Path) -> Path:
    managed = _find_managed_root_for_path(start)
    if managed is not None:
        return managed
    p = _safe_resolve(start) or start
    cur = p if _safe_is_dir(p) else p.parent
    for _ in range(15):
        if _safe_exists(cur / ".git"):
            return cur
        if cur == cur.parent:
            break
        cur = cur.parent
    return p if _safe_is_dir(p) else p.parent


def _is_test_dir_path(low: str) -> bool:
    if TEST_DIR_SEG_RE.search(low):
        return True
    parts = [p for p in low.split("/")[:-1] if p]
    if "fixtures" in parts:
        idx = parts.index("fixtures")
        return not any(p in _SOURCE_TREE_DIRS for p in parts[:idx])
    return False


def _is_production_source(
    rel_path: str,
    allow_companion_configs: bool = True,
    repo_root: Path | None = None,
    *,
    allow_untracked_runtime_artifacts: bool = True,
) -> bool:
    norm = _norm_repo_rel(rel_path)
    if not norm or norm == "." or norm.startswith(".."):
        return False
    low = norm.lower()
    if low.startswith(NON_PROD_PREFIXES) or f"{low}/".startswith(NON_PROD_PREFIXES) or low.endswith(DOC_SUFFIXES) or low.endswith(BACKUP_SUFFIXES):
        return False
    if _is_test_dir_path(low) or _is_test_dir_path(f"{low}/") or low.endswith(SNAPSHOT_SUFFIXES) or TEST_FILE_RE.search(norm):
        return False
    base = posixpath.basename(low)
    if base.startswith(".env") or base == ".openspec.yaml":
        return False
    if EPHEMERAL_ARTIFACT_BASENAME_RE.match(base) or CAPTURE_TXT_BASENAME_RE.match(base):
        return False
    if allow_companion_configs and (low.endswith(".lock") or base in COMPANION_CONFIG_BASENAMES):
        return False
    if repo_root is not None and _is_ephemeral_or_ignored_path(
        repo_root / norm, repo_root, allow_untracked_runtime_artifacts=allow_untracked_runtime_artifacts
    ):
        return False
    return True


def _is_structural_boundary(rel_path: str) -> bool:
    norm = _norm_repo_rel(rel_path)
    if not norm or norm.startswith(("specs/", "openspec/", "changes/", "docs/", ".harness/")):
        return False
    return bool(STRUCTURAL_BOUNDARY_RE.search(norm))


def _gitignore_mtime_ns(rr_str: str) -> int:
    try:
        return (Path(rr_str) / ".gitignore").stat().st_mtime_ns
    except OSError:
        return 0


@lru_cache(maxsize=16)
def _git_tracked_files_cached(rr_str: str, index_mtime_ns: int) -> frozenset[str] | None:
    try:
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false", "ls-files", "-z"],
            cwd=rr_str, capture_output=True, check=False, timeout=3,
        )
        if r.returncode != 0:
            return frozenset()
        return frozenset(
            _norm_repo_rel(p)
            for p in r.stdout.decode("utf-8", errors="replace").split("\x00")
            if p
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _git_is_tracked_cached(rr_str: str, index_mtime_ns: int, rel: str) -> bool:
    tracked = _git_tracked_files_cached(rr_str, index_mtime_ns)
    if tracked is not None:
        return _norm_repo_rel(rel) in tracked
    try:
        r = subprocess.run(["git", "ls-files", "--error-unmatch", "--", rel], cwd=rr_str, capture_output=True, check=False, timeout=1)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


_GIT_IGNORED_BATCH_CACHE: dict[tuple[str, int, str], bool] = {}


def _prime_git_ignored_cache(repo_root: Path | None, rel_paths: set[str] | list[str]) -> None:
    """Batch-populate `_GIT_IGNORED_BATCH_CACHE` via a single `git check-ignore -z --stdin` call for >=4 paths."""
    if repo_root is None or len(rel_paths) < 4:
        return
    rr = _safe_resolve(repo_root)
    if rr is None:
        return
    rr_str = str(rr)
    gi_m = _gitignore_mtime_ns(rr_str)
    missing = [r for r in rel_paths if r and (rr_str, gi_m, r) not in _GIT_IGNORED_BATCH_CACHE]
    if len(missing) < 4:
        return
    for start in range(0, len(missing), 400):
        chunk = missing[start : start + 400]
        try:
            r = subprocess.run(
                ["git", "check-ignore", "-z", "--stdin"],
                input=("\x00".join(chunk) + "\x00").encode("utf-8", errors="surrogateescape"),
                cwd=rr_str, capture_output=True, check=False, timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode not in (0, 1):
            continue
        ignored = {
            _norm_repo_rel(p)
            for p in r.stdout.decode("utf-8", errors="replace").split("\x00")
            if p
        }
        for rel in chunk:
            _GIT_IGNORED_BATCH_CACHE[(rr_str, gi_m, rel)] = rel in ignored


@lru_cache(maxsize=4096)
def _git_is_ignored_cached(rr_str: str, gi_mtime_ns: int, rel: str, also_dir: bool) -> bool:
    if not also_dir:
        cached = _GIT_IGNORED_BATCH_CACHE.get((rr_str, gi_mtime_ns, rel))
        if cached is not None:
            return cached
    args = ["git", "check-ignore", "--", rel]
    if also_dir and not rel.endswith("/"):
        args.append(f"{rel}/")
    try:
        r = subprocess.run(args, cwd=rr_str, capture_output=True, check=False, timeout=1)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _git_index_mtime_ns(rr_str: str) -> int:
    try:
        git_root = _find_git_worktree_root(Path(rr_str)) or Path(rr_str)
        git_entry = git_root / ".git"
        if git_entry.is_file():
            txt = _safe_read_text(git_entry).strip()
            if txt.startswith("gitdir:"):
                gd = Path(txt.split(":", 1)[1].strip())
                git_entry = gd if gd.is_absolute() else (git_root / gd)
        st_idx = (git_entry / "index").stat()
        return st_idx.st_mtime_ns ^ (st_idx.st_size << 1)
    except OSError:
        return 0


def _is_untracked_runtime_artifact(rel_path: str, repo_root: Path | None = None) -> bool:
    """True for untracked runtime DB/binary/root CI-report artifacts (never structural, source-tree JSON, or git-tracked files)."""
    norm = _norm_repo_rel(rel_path)
    if not norm or norm == "." or norm.startswith("..") or _is_structural_boundary(norm):
        return False
    low = norm.lower()
    parts = [p for p in low.split("/") if p]
    base = parts[-1] if parts else ""
    is_bin_art = low.endswith(UNTRACKED_ARTIFACT_SUFFIXES)
    is_rep_art = bool(UNTRACKED_REPORT_BASENAME_RE.match(base)) and not any(p in _SOURCE_TREE_DIRS for p in parts[:-1])
    is_media_art = low.endswith(_UNTRACKED_MEDIA_TEST_SUFFIXES) and not any(p in _NON_TEST_ASSET_DIRS for p in parts[:-1])
    if not (is_bin_art or is_rep_art or is_media_art):
        return False
    if repo_root is not None:
        rr = _safe_resolve(repo_root)
        if rr is not None:
            rr_str = str(rr)
            if _git_is_tracked_cached(rr_str, _git_index_mtime_ns(rr_str), norm):
                return False
    return True


def _is_ephemeral_or_ignored_path(
    abs_p: Path, repo_root: Path | None, *, is_delete: bool = False, allow_untracked_runtime_artifacts: bool = True
) -> bool:
    """True for cache/root-build/artifact or gitignored paths (NEVER secret, structural, or git-tracked source)."""
    if _is_secret_path(str(abs_p)):
        return False
    if repo_root is None:
        raw_s = str(abs_p).replace("\\", "/")
        low_s = raw_s.lower()
        if any(s in f"/{low_s}/" for s in ("/specs/", "/openspec/", "/changes/", "/.harness/")):
            return False
        if _is_structural_boundary(raw_s):
            return False
        parts = [pt for pt in raw_s.split("/") if pt and pt != "."]
        if not parts:
            return False
        low_base = parts[-1].lower()
        in_src_tree = any(pt.lower() in _SOURCE_TREE_DIRS for pt in parts[:-1])
        in_asset_dir = any(pt.lower() in _NON_TEST_ASSET_DIRS for pt in parts[:-1])
        if (
            low_base.endswith(CAPTURE_SUFFIXES)
            or low_base.endswith(EPHEMERAL_GLOB_SUFFIXES)
            or CAPTURE_TXT_BASENAME_RE.match(low_base)
            or (
                allow_untracked_runtime_artifacts
                and (
                    low_base.endswith(UNTRACKED_ARTIFACT_SUFFIXES)
                    or (UNTRACKED_REPORT_BASENAME_RE.match(low_base) and not in_src_tree)
                    or (low_base.endswith(_UNTRACKED_MEDIA_TEST_SUFFIXES) and not in_asset_dir)
                )
            )
        ):
            return True
        if any(pt.lower() in EPHEMERAL_CLEANUP_DIRS or pt.endswith(".egg-info") for pt in parts):
            return True
        if low_base in EPHEMERAL_CLEANUP_DIRS or EPHEMERAL_ARTIFACT_BASENAME_RE.match(low_base):
            return True
        if not raw_s.startswith("/") and (
            parts[0].lower() in ROOT_BUILD_ARTIFACT_DIRS
            or (len(parts) >= 3 and parts[0].lower() in MONOREPO_SUBPKG_ROOTS and parts[2].lower() in ROOT_BUILD_ARTIFACT_DIRS)
        ):
            return True
        return False
    rr = _safe_resolve(repo_root)
    rp = _safe_resolve(abs_p)
    if rr is None or rp is None:
        return False
    try:
        rel = _norm_repo_rel(rp.relative_to(rr).as_posix())
    except ValueError:
        return False
    if not rel or rel == "." or rel.startswith(".."):
        return False
    if _is_secret_path(rel):
        return False
    parts = [pt for pt in rel.split("/") if pt]
    if any(pt in ("specs", "openspec", "changes", ".harness") for pt in parts[:2]):
        return False
    if _is_structural_boundary(rel):
        return False
    if allow_untracked_runtime_artifacts:
        mod = _load_spec_check()
        if mod is not None and hasattr(mod, "is_ephemeral_artifact"):
            try:
                if mod.is_ephemeral_artifact(rel, repo_root=rr):
                    return True
            except TypeError:
                if mod.is_ephemeral_artifact(rel):
                    return True
    low_base = parts[-1].lower()
    if any(pt.lower() in EPHEMERAL_CLEANUP_DIRS or pt.endswith(".egg-info") for pt in parts):
        return True
    if low_base in EPHEMERAL_CLEANUP_DIRS or EPHEMERAL_ARTIFACT_BASENAME_RE.match(low_base):
        return True
    if low_base.endswith(EPHEMERAL_GLOB_SUFFIXES) or CAPTURE_TXT_BASENAME_RE.match(low_base):
        return True
    if allow_untracked_runtime_artifacts and _is_untracked_runtime_artifact(rel, rr):
        return True
    rr_str = str(rr)
    idx_m = _git_index_mtime_ns(rr_str)
    if parts[0].lower() in ROOT_BUILD_ARTIFACT_DIRS or (
        len(parts) >= 3 and parts[0].lower() in MONOREPO_SUBPKG_ROOTS and parts[2].lower() in ROOT_BUILD_ARTIFACT_DIRS
    ):
        if not _git_is_tracked_cached(rr_str, idx_m, rel):
            return True
    gi_m = _gitignore_mtime_ns(rr_str)
    also_dir = is_delete and not _safe_exists(abs_p)
    if _git_is_ignored_cached(rr_str, gi_m, rel, also_dir):
        if not _git_is_tracked_cached(rr_str, idx_m, rel):
            return True
    return False


# ---- Markdown, YAML, File Plan & Change Discovery helpers ----------------------------------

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


def _parse_yaml_simple_exact(text: str) -> dict[str, object]:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "parse_simple_yaml_text"):
        return dict(mod.parse_simple_yaml_text(text))
    out: dict[str, object] = {}
    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith("#") or ":" not in ln:
            continue
        k, _, v = ln.partition(":")
        k = k.strip()
        if not k or " " in k:
            continue
        v = re.sub(r"\s+#.*$", "", v).strip().strip("'\"")
        low = v.lower()
        out[k] = True if low == "true" else (False if low == "false" else v)
    return out


def _clean_file_plan_path(raw: str) -> str | None:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "_clean_file_plan_path"):
        return mod._clean_file_plan_path(raw)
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
    return case_insensitive and norm_r.casefold() in {d.casefold() for d in declared}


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


def _proposal_open_dec_keys(proposal: Path) -> list[str]:
    """Return canonical open sign-off identifiers (`DEC-NN` or trimmed item text) from a proposal."""
    if not _safe_is_file(proposal):
        return []
    txt = _strip_markdown_fences(_safe_read_text(proposal))
    keys: set[str] = set()
    for ln in txt.splitlines():
        if UNCHECKED_DEC_RE.match(ln):
            for dec_id in re.findall(r"\[(DEC-[A-Z0-9-]+)\]", ln, re.I):
                keys.add(dec_id.upper())
    for item in _proposal_unchecked_decisions(proposal):
        m = re.search(r"\[(DEC-[A-Z0-9-]+)\]", item, re.I)
        keys.add(m.group(1).upper() if m else item.strip())
    return sorted(k for k in keys if k)


def _proposal_checked_dec_keys(proposal: Path) -> list[str]:
    """Return canonical checked sign-off identifiers (`DEC-NN` or checked sign-off item text) from a proposal."""
    if not _safe_is_file(proposal):
        return []
    txt = _strip_markdown_fences(_safe_read_text(proposal))
    keys: set[str] = set()
    in_sec = False
    for ln in txt.splitlines():
        if CHECKED_DEC_RE.match(ln):
            for dec_id in re.findall(r"\[(DEC-[A-Z0-9-]+)\]", ln, re.I):
                keys.add(dec_id.upper())
        if ln.startswith("## "):
            in_sec = ln[3:].strip().lower() == "decisions needing sign-off"
            continue
        if in_sec:
            m_cb = CHECKED_BOX_RE.match(ln)
            if m_cb:
                item = m_cb.group(1).strip()
                m_id = re.search(r"\[(DEC-[A-Z0-9-]+)\]", item, re.I)
                keys.add(m_id.group(1).upper() if m_id else item)
    return sorted(k for k in keys if k)


def _iter_active_proposal_files(repo_root: Path) -> list[tuple[str, Path]]:
    rr = _safe_resolve(repo_root) or repo_root
    out: list[tuple[str, Path]] = []
    for changes_root in (repo_root / "openspec" / "changes", repo_root / "specs" / "changes", repo_root / "changes"):
        if not _safe_is_dir(changes_root):
            continue
        try:
            entries = sorted(changes_root.iterdir())
        except OSError:
            continue
        for d in entries:
            if not _safe_is_dir(d) or d.name == "archive" or d.name.startswith("."):
                continue
            prop = d / "proposal.md"
            if not _safe_is_file(prop):
                continue
            rp = _safe_resolve(prop) or prop
            try:
                rel = rp.relative_to(rr).as_posix()
            except ValueError:
                continue
            out.append((rel, prop))
    return out


def _snapshot_active_proposals(repo_root: Path) -> dict[str, list[str]]:
    """Snapshot all non-archive `changes/<slug>/proposal.md` files on disk -> sorted open DEC keys."""
    return {rel: _proposal_open_dec_keys(prop) for rel, prop in _iter_active_proposal_files(repo_root)}


def _snapshot_active_checked_proposals(repo_root: Path) -> dict[str, list[str]]:
    """Snapshot all non-archive `changes/<slug>/proposal.md` files on disk -> sorted checked DEC keys."""
    return {rel: _proposal_checked_dec_keys(prop) for rel, prop in _iter_active_proposal_files(repo_root)}


def _checked_dec_matches_open(checked_key: str, open_keys: set[str]) -> bool:
    if checked_key in open_keys:
        return True
    if not checked_key.startswith("DEC-"):
        return any(checked_key.startswith(ok) for ok in open_keys if ok and not ok.startswith("DEC-"))
    return False


def _check_same_turn_proposal_invariant(
    repo_root: Path,
    srec: dict,
    *,
    tainted_out: dict[str, list[str]] | None = None,
) -> tuple[str | None, set[str]]:
    """Language-agnostic disk invariant: block same-turn pre-checked/self-approved `[DEC-NN]` & cross-turn taint."""
    cur_props = _snapshot_active_proposals(repo_root)
    cur_checked = _snapshot_active_checked_proposals(repo_root)

    # 0. Cross-turn taint lock: keep blocking until previously self-checked or deleted items are restored to `- [ ]`
    prev_tainted = srec.get("tainted_proposal_decs") if isinstance(srec.get("tainted_proposal_decs"), dict) else {}
    eff_tainted: dict[str, list[str]] = {}
    for rel, raw_decs in prev_tainted.items():
        if not isinstance(raw_decs, list):
            continue
        rel_s = str(rel)
        cur_chk_set = set(cur_checked.get(rel_s) or [])
        cur_open_set = set(cur_props.get(rel_s) or [])
        prop_exists = rel_s in cur_props
        still_bad: list[str] = []
        for raw_d in raw_decs:
            d = str(raw_d) if raw_d else ""
            if not d:
                continue
            if d.startswith("missing:"):
                key = d[8:]
                if prop_exists and key and key not in cur_open_set:
                    still_bad.append(d)
            elif d in cur_chk_set:
                still_bad.append(d)
        if still_bad:
            eff_tainted[rel_s] = sorted(set(still_bad))

    def _finish_taint(err_msg: str | None, created: set[str]) -> tuple[str | None, set[str]]:
        if tainted_out is not None:
            tainted_out.clear()
            tainted_out.update(eff_tainted)
        return err_msg, created

    if eff_tainted:
        t_rel, t_decs = next(iter(sorted(eff_tainted.items())))
        disp_decs = [d[8:] if d.startswith("missing:") else d for d in t_decs[:3]]
        return _finish_taint(
            f"Blocked: `{t_rel}` still contains unapproved self-checked or removed sign-off item(s) ({', '.join(disp_decs)}) "
            "from an earlier turn. Restore them to `- [ ]` and wait for human sign-off in a later turn.",
            set(),
        )

    start_props = srec.get("turn_start_proposals")
    if not isinstance(start_props, dict):
        return _finish_taint(None, set())
    start_checked = srec.get("turn_start_checked_decs") if isinstance(srec.get("turn_start_checked_decs"), dict) else {}
    added_decs = srec.get("turn_added_decs") if isinstance(srec.get("turn_added_decs"), dict) else {}

    # 1A. Newly created proposal already containing pre-checked `[DEC-NN]` / sign-off items
    newly_created_rels = sorted(set(cur_props) - set(start_props))
    for rel in newly_created_rels:
        bad_checked = cur_checked.get(rel) or []
        if bad_checked:
            eff_tainted[rel] = sorted(bad_checked)
            return _finish_taint(
                f"Blocked: newly created `{rel}` already contains pre-checked sign-off item(s) ({', '.join(bad_checked[:3])}). "
                "Create decisions unchecked (`- [ ]`) and wait for human sign-off in the next turn.",
                set(),
            )

    # 1B. Preexisting proposal gaining newly invented & pre-checked `[DEC-NN]` / sign-off items in the same turn
    for rel in sorted(set(cur_checked) & set(start_props)):
        start_open_set = {str(x) for x in (start_props.get(rel) or []) if x}
        start_chk_set = {str(x) for x in (start_checked.get(rel) or []) if x}
        invented = [
            d for d in (cur_checked.get(rel) or [])
            if d not in start_chk_set and not _checked_dec_matches_open(d, start_open_set)
        ]
        if invented:
            eff_tainted[rel] = sorted(invented)
            return _finish_taint(
                f"Blocked: `{rel}` gained newly pre-checked sign-off item(s) ({', '.join(invented[:3])}) in the same turn "
                "without human approval. Create decisions unchecked (`- [ ]`) and wait for human sign-off in the next turn.",
                set(),
            )

    # 1C. Unchecked sign-off item added earlier in this turn was checked off or removed in the same turn
    for rel in sorted(added_decs):
        expected = {str(x) for x in (added_decs.get(rel) or []) if x}
        if not expected:
            continue
        cur_open = set(cur_props.get(rel) or [])
        missing = sorted(expected - cur_open)
        if missing:
            cur_chk_set = set(cur_checked.get(rel) or [])
            taint_items = sorted({d if d in cur_chk_set else f"missing:{d}" for d in missing})
            if taint_items:
                eff_tainted[rel] = taint_items
            return _finish_taint(
                f"Blocked: `{rel}` had newly added unchecked sign-off item(s) ({', '.join(missing[:3])}) earlier in this turn "
                "that were checked off or removed within the same turn without human approval. "
                "Restore them and wait for the human's reply in the next turn.",
                set(),
            )

    newly_created: set[str] = set()
    for rel in newly_created_rels:
        ch_rel = rel.rsplit("/proposal.md", 1)[0]
        slug = ch_rel.rsplit("/", 1)[-1]
        newly_created.add(ch_rel)
        newly_created.add(slug)
    return _finish_taint(None, newly_created)


def _change_phase(change: Path) -> str:
    """Return lowercased `phase:` from `<change>/.openspec.yaml` (empty string if unset)."""
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "parse_change_meta"):
        try:
            return str(mod.parse_change_meta(change).get("phase") or "").lower()
        except Exception:
            pass
    meta = change / ".openspec.yaml"
    if not _safe_is_file(meta):
        return ""
    m = re.search(r"^\s*phase\s*:\s*['\"]?([A-Za-z0-9_-]+)['\"]?\s*(?:#.*)?$", _safe_read_text(meta), re.I | re.M)
    return m.group(1).lower() if m else ""


def _discover_active_change_dirs(
    repo_root: Path, include_parked_slugs: set[str] | None = None
) -> list[Path]:
    """Discover active (non-parked, non-draft, non-archive) change directories across all 3 spec layouts."""
    forced = include_parked_slugs or set()
    active: list[Path] = []
    seen: set[Path] = set()
    rr = _safe_resolve(repo_root)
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
    return active


def _is_legacy_stock_openspec(change: Path, repo_root: Path) -> bool:
    mod = _load_spec_check()
    return bool(mod.is_legacy_stock_openspec(change, repo_root)) if (mod and hasattr(mod, "is_legacy_stock_openspec")) else False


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
    prop = change / "proposal.md"
    if not prop.is_file():
        return ["proposal.md is missing"]
    return [f"decision awaiting sign-off: {item}" for item in _proposal_unchecked_decisions(prop)]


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


# ---- HOME-isolated session receipt storage -------------------------------------------------

def _receipt_dir() -> Path | None:
    """Return session receipt directory (override `TOOLKIT_GUARD_DIR`, else `~/.cache/ai-toolkit/guard-state`)."""
    override = os.environ.get("TOOLKIT_GUARD_DIR", "").strip()
    candidates = [Path(override)] if override else [
        Path.home() / ".cache" / "ai-toolkit" / "guard-state",
        Path(tempfile.gettempdir()) / f"toolkit-guard-{os.getuid()}",
    ]
    for d in candidates:
        try:
            if d.is_symlink():
                continue
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(d, 0o700)
            if d.stat().st_uid != os.getuid():
                continue
            now = time.time()
            for f in d.glob("*.json"):
                try:
                    if now - f.stat().st_mtime > RECEIPT_TTL_SECONDS:
                        f.unlink(missing_ok=True)
                except OSError:
                    continue
            return d
        except OSError:
            continue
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
    tmp_p = gdir / f".{p.name}.{os.getpid()}.tmp"
    try:
        tmp_p.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(tmp_p, 0o600)
        os.replace(tmp_p, p)
    except OSError:
        try:
            tmp_p.unlink(missing_ok=True)
        except OSError:
            pass


def _update_receipt(gdir: Path | None, key: str, mutator: Callable[[dict], bool]) -> dict:
    """Atomically read-modify-write a receipt under `fcntl.flock` so parallel hooks never drop updates."""
    if gdir is None or not key:
        return {}
    lock_p = _receipt_path(gdir, key).with_suffix(".lock")
    lock_fd: int | None = None
    try:
        try:
            import fcntl
            lock_fd = os.open(str(lock_p), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        except (ImportError, OSError):
            lock_fd = None
        data = _read_receipt(gdir, key)
        if mutator(data):
            _write_receipt(gdir, key, data)
        return data
    finally:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass


# ---- 3-Host protocol & transcript loading helpers ------------------------------------------

def _is_antigravity(payload: dict) -> bool:
    return any(k in payload for k in ("hookEventName", "transcriptPath", "terminationReason", "executionNum", "toolCall"))


def _is_claude_code(payload: dict) -> bool:
    if _is_antigravity(payload):
        return False
    if "hook_event_name" in payload and "turn_id" not in payload and "model" not in payload:
        return True
    return str(payload.get("tool_name") or "") in ("Bash", "Edit", "MultiEdit", "Write", "Read", "NotebookEdit")


def _unwrap_json_scalar(v: object) -> object:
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


def _tool_cwd(parsed: object, base_cwd: Path | None) -> Path | None:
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
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, str) and v.strip():
            return v
    return None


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
    """True when a tool_result reports an error, non-zero exit, or hook denial (checks explicit exit code even with is_error=false)."""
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
        return bool(HOOK_DENY_OUTPUT_RE.search(joined) or EXPLICIT_NONZERO_EXIT_RE.search(joined))
    return bool(FAILED_OUTPUT_RE.search(joined))


def _collect_turn_tool_result_ids(entries: list[dict]) -> tuple[set[str], set[str]]:
    """Return `(completed_call_ids, failed_call_ids)` for the current turn across Claude, Codex, and Antigravity."""
    if not entries:
        return set(), set()
    start = max((i for i, e in enumerate(entries) if _is_user_prompt(e)), default=-1)
    turn = entries[start + 1 :]
    completed: set[str] = set()
    failed: set[str] = set()
    pending_agy: list[str] = []
    for row_idx, e in enumerate(turn):
        if not isinstance(e, dict):
            continue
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
                        if cid:
                            cs = str(cid)
                            completed.add(cs)
                            if _entry_is_failed(c):
                                failed.add(cs)
        elif etype == "response_item":
            p = e.get("payload", {})
            if isinstance(p, dict) and p.get("type") in ("function_call_output", "custom_tool_call_output"):
                cid = p.get("call_id") or p.get("id")
                if cid:
                    cs = str(cid)
                    completed.add(cs)
                    if _entry_is_failed(p):
                        failed.add(cs)
        elif etype in ("TOOL_RESULT", "tool_result", "GENERIC"):
            cid = e.get("tool_call_id") or e.get("call_id") or e.get("id")
            if not cid and pending_agy:
                cid = pending_agy.pop(0)
            if cid:
                cs = str(cid)
                completed.add(cs)
                if _entry_is_failed(e):
                    failed.add(cs)
        elif e.get("toolResult") or e.get("tool_result"):
            tr = e.get("toolResult") or e.get("tool_result")
            if isinstance(tr, dict):
                cid = tr.get("toolCallId") or tr.get("tool_use_id") or tr.get("tool_call_id") or tr.get("id")
                if cid:
                    cs = str(cid)
                    completed.add(cs)
                    if _entry_is_failed(tr):
                        failed.add(cs)
    return completed, failed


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
        elif etype in ("TOOL_RESULT", "tool_result", "GENERIC"):
            cid = e.get("tool_call_id") or e.get("call_id") or e.get("id")
            if not cid and pending_agy:
                cid = pending_agy.pop(0)
            if cid and _entry_is_failed(e):
                failed.add(str(cid))
    return failed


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


def _load_transcript_entries(path: Path) -> list[dict]:
    """Read tail window (`TRANSCRIPT_TAIL_BYTES`) of a JSONL transcript cleanly."""
    out: list[dict] = []
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > TRANSCRIPT_TAIL_BYTES:
                fh.seek(size - TRANSCRIPT_TAIL_BYTES)
                fh.readline()
            raw = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return out
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            continue
    return out


def _latest_user_turn_fingerprint(
    entries: list[dict],
    fallback: str = "",
    *,
    raw_path: Path | None = None,
) -> str:
    """Return a stable fingerprint for the latest user turn, invariant across all file sizes and >4MB tail-window truncation."""
    for idx in range(len(entries) - 1, -1, -1):
        e = entries[idx]
        if not _is_user_prompt(e):
            continue
        parts = [
            f"{k}={e[k]}"
            for k in ("uuid", "promptId", "id", "timestamp", "created_at", "step_index")
            if e.get(k) is not None and str(e.get(k))
        ]
        if parts:
            return "|".join(parts)
        base = json.dumps(e, sort_keys=True)[:512]
        if raw_path is not None:
            try:
                size = raw_path.stat().st_size
                with raw_path.open("rb") as fh:
                    if size > TRANSCRIPT_TAIL_BYTES:
                        fh.seek(size - TRANSCRIPT_TAIL_BYTES)
                        fh.readline()
                    pos = fh.tell()
                    last_off = -1
                    while True:
                        line_off = pos
                        raw_ln = fh.readline()
                        if not raw_ln:
                            break
                        pos = fh.tell()
                        s_ln = raw_ln.strip()
                        if not s_ln:
                            continue
                        try:
                            obj = json.loads(s_ln.decode("utf-8", errors="replace"))
                        except json.JSONDecodeError:
                            continue
                        if isinstance(obj, dict) and _is_user_prompt(obj):
                            last_off = line_off
                    if last_off >= 0:
                        return f"off={last_off}:{base}"
            except OSError:
                pass
        return f"{idx}:{base}"
    return fallback

