#!/usr/bin/env python3
"""Shared zero-dependency core for ai-toolkit hooks (`guard_check.py` & `claim_check.py`).

Single source of truth for:
  - Guard mode (`TOOLKIT_GUARD_MODE` env + sibling `version.json`) & warn logging
  - Safe path/symlink resolution (ELOOP-safe across Py3.9–3.15), FS casing, managed-repo root discovery
  - Git queries, merge/rebase/conflict detection, emergency checks, and session receipts
  - Host protocol helpers (Claude Code, Codex Code Mode JS `exec`, Antigravity) & tail-window transcript loading
  - Unified shell tokenization, heredoc parsing, variable/export/for expansion, wrapper unwrapping, & glob expansion
  - Unified Python AST extractor (file writes + subprocess commands + rmtree/remove targets)

Python 3.9+ stdlib only; no external dependencies.
"""
from __future__ import annotations

from datetime import datetime, timezone
import ast
import errno
from functools import lru_cache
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

RECEIPT_TTL_SECONDS = 24 * 3600
EMERGENCY_MAX_TTL_SECONDS = 24 * 3600 + 60
TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024

_DOCKER_GLOBAL_VALUE_FLAGS = frozenset({
    "-H", "--host", "--context", "-c", "--config", "-l", "--log-level",
    "--tlscacert", "--tlscert", "--tlskey",
})
_DOCKER_EXEC_VALUE_FLAGS = frozenset({
    "-u", "--user", "-w", "--workdir", "-e", "--env", "--env-file", "--detach-keys", "--index",
})


# ---- Guard mode & warn logging (single source of truth for Guard + Stop) -------------------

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


def log_guard_warning(msg: str) -> None:
    print(msg, file=sys.stderr)
    try:
        log_path = guard_warn_log_path()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"{ts} {msg}\n")
    except OSError:
        pass


# ---- Safe path, FS casing & spec_check loader ----------------------------------------------

def _safe_resolve(p: Path) -> Path | None:
    """Resolve path safely; returns None on ELOOP symlink loops (even on child paths `loop_a/foo.py`) across Py3.9–3.15."""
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
                res = os.path.samefile(probe, alt) if alt.exists() else False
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


_SPEC_CHECK_SENTINEL = object()
_SPEC_CHECK_CACHE: object = _SPEC_CHECK_SENTINEL


def _load_spec_check():
    global _SPEC_CHECK_CACHE
    if _SPEC_CHECK_CACHE is not _SPEC_CHECK_SENTINEL:
        return _SPEC_CHECK_CACHE
    here = Path(__file__).resolve()
    candidates = [
        here.parents[1] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py",
        here.parents[2] / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py",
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


def _find_repo_root(start: Path) -> Path:
    managed = _find_managed_root_for_path(start)
    if managed is not None:
        return managed
    cur = _safe_resolve(start) or start
    for candidate in (cur, *cur.parents):
        if _safe_exists(candidate / ".git"):
            return candidate
    return cur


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


def _is_ephemeral_or_ignored_path(abs_p: Path, repo_root: Path | None) -> bool:
    """True for cache/root-build/artifact or gitignored paths (NEVER secret, structural, or git-tracked source)."""
    if _is_secret_path(str(abs_p)):
        return False
    if repo_root is None:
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
    if parts[0].lower() in ROOT_BUILD_ARTIFACT_DIRS or (
        len(parts) >= 3 and parts[0].lower() in ("packages", "apps", "services", "modules", "libs")
        and parts[2].lower() in ROOT_BUILD_ARTIFACT_DIRS
    ):
        try:
            r_ls = subprocess.run(
                ["git", "ls-files", "--error-unmatch", "--", rel],
                cwd=rr, capture_output=True, check=False, timeout=1,
            )
            if r_ls.returncode != 0:
                return True
        except (OSError, subprocess.SubprocessError):
            return True
    try:
        r = subprocess.run(
            ["git", "check-ignore", "-q", "--", rel],
            cwd=rr, capture_output=True, check=False, timeout=1,
        )
        if r.returncode == 0:
            r_tr = subprocess.run(
                ["git", "ls-files", "--error-unmatch", "--", rel],
                cwd=rr, capture_output=True, check=False, timeout=1,
            )
            if r_tr.returncode != 0:
                return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


# ---- Markdown, YAML & File Plan helpers ----------------------------------------------------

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
    out: dict[str, object] = {}
    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith("#") or ":" not in ln:
            continue
        k, _, v = ln.partition(":")
        k = k.strip()
        v = v.split("#", 1)[0].strip().strip("'\"")
        low = v.lower()
        if low == "true":
            out[k] = True
        elif low == "false":
            out[k] = False
        else:
            out[k] = v
    return out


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


def _extract_git_head_revert_paths_from_tokens(
    tokens: list[str], cur_cwd: Path | None
) -> tuple[list[str], Path | None]:
    """Extract raw paths reverted to HEAD by `git checkout -- <paths>` or `git restore <paths>` along with effective git cwd."""
    sub = _git_subcommand_with_cwd(tokens, cur_cwd)
    if not sub:
        return [], cur_cwd
    sub_name, sub_args, g_cwd = sub
    if sub_name == "checkout" and "--" in sub_args:
        dd = sub_args.index("--")
        before_dd = [t for t in sub_args[:dd] if not t.startswith("-")]
        if not before_dd or before_dd == ["HEAD"]:
            return list(sub_args[dd + 1 :]), g_cwd
    elif sub_name == "restore":
        staged_only = any(t in ("--staged", "-S") for t in sub_args) and not any(t in ("--worktree", "-W") for t in sub_args)
        has_non_head_src = False
        pos_rs: list[str] = []
        idx, after_dd = 0, False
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
            return pos_rs, g_cwd
    return [], g_cwd


# ---- Git, emergency & session receipt helpers ----------------------------------------------

def _git_dir_path(repo_root: Path) -> Path | None:
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return None
        gd = Path(r.stdout.strip())
        return gd if gd.is_absolute() else (repo_root / gd)
    except (OSError, subprocess.SubprocessError):
        return None


def _git_in_progress_op(repo_root: Path) -> str | None:
    """Return active git state (`merge`, `rebase`, `cherry-pick`, `squash`) if repo has in-progress git op (Opus P1-1/P2)."""
    gd = _git_dir_path(repo_root)
    if gd is None:
        return None
    if (gd / "MERGE_HEAD").is_file():
        return "merge"
    if (gd / "REBASE_HEAD").is_file() or (gd / "rebase-merge").is_dir() or (gd / "rebase-apply").is_dir():
        return "rebase"
    if (gd / "CHERRY_PICK_HEAD").is_file():
        return "cherry-pick"
    if (gd / "SQUASH_MSG").is_file():
        return "squash"
    return None


def _git_unmerged_files(repo_root: Path) -> set[str]:
    """Return repo-relative paths currently in git unmerged conflict state (Opus P1-1)."""
    try:
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false", "diff", "--name-only", "--diff-filter=U", "-z"],
            cwd=repo_root, capture_output=True, check=False, timeout=2,
        )
        if r.returncode != 0:
            return set()
        prefix = _git_toplevel_prefix(repo_root)
        prefix_slash = f"{prefix}/" if prefix else ""
        out: set[str] = set()
        for raw in r.stdout.decode("utf-8", errors="replace").split("\x00"):
            raw = raw.strip("\r\n")
            if not raw:
                continue
            norm_p = _norm_repo_rel(raw)
            if prefix_slash:
                if norm_p.startswith(prefix_slash):
                    out.add(norm_p[len(prefix_slash):])
            else:
                out.add(norm_p)
        return out
    except (OSError, subprocess.SubprocessError):
        return set()


def _git_current_branch(repo_root: Path) -> str:
    try:
        r = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root, capture_output=True, text=True, check=False, timeout=2)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _git_head_sha(repo_root: Path) -> str | None:
    try:
        r = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=repo_root, capture_output=True, text=True, check=False, timeout=2)
        return r.stdout.strip() if (r.returncode == 0 and r.stdout.strip()) else None
    except (OSError, subprocess.SubprocessError):
        return None


def _git_has_stash(repo_root: Path) -> bool:
    try:
        r = subprocess.run(["git", "stash", "list"], cwd=repo_root, capture_output=True, text=True, check=False, timeout=2)
        return r.returncode == 0 and bool(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def _git_stash_oids(repo_root: Path, limit: int = 5) -> list[str]:
    """Return top `limit` pre-existing stash commit OIDs (0 subprocess calls when no stash exists)."""
    gdir = _git_dir_path(repo_root)
    if gdir is None or not (gdir / "refs" / "stash").is_file():
        return []
    try:
        r = subprocess.run(
            ["git", "rev-list", "-g", f"-n{limit}", "refs/stash"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        if r.returncode != 0:
            return []
        return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    except (OSError, subprocess.SubprocessError):
        return []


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


def _emergency_active(repo_root: Path | None, blocked: set[str], has_turn_context: bool = True) -> bool:
    """Only honor unexpired emergency files committed into git HEAD (immune to shell creation)."""
    if repo_root is None:
        return False
    emerg_dir = repo_root / ".harness" / "emergency"
    if not emerg_dir.is_dir():
        return False
    now = datetime.now(timezone.utc)
    for p in emerg_dir.glob("*.md"):
        try:
            rel = p.resolve().relative_to(repo_root.resolve()).as_posix()
        except (ValueError, OSError, RuntimeError):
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


# ---- Host protocol, transcript & Codex JS `exec` helpers -----------------------------------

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
            if not lit or (ch == "`" and "${" in lit):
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
    js_vars: dict[str, str] = {}
    for m in re.finditer(r"\b(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=", raw_code):
        vname = m.group(1)
        pos, n = m.end(), len(raw_code)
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


def _extract_js_string_field(obj_raw: str, keys: tuple[str, ...], js_vars: dict[str, str] | None = None) -> str | None:
    key_pat = "|".join(re.escape(k) for k in keys)
    m = re.search(rf"""(?:["']?(?:{key_pat})["']?)\s*:\s*""", obj_raw)
    if not m:
        return None
    pos, n = m.end(), len(obj_raw)
    quote: str | None = None
    esc, depth, end = False, 0, pos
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
    n, depth = len(text), 1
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


_CODEX_CALL_PAT = re.compile(
    r"""\btools(?:\.(exec_command|apply_patch|write_stdin)|\[\s*(['"`])(exec_command|apply_patch|write_stdin)\2\s*\]|\[\s*([^\]]+)\s*\])\s*\("""
)


def _extract_codex_exec_calls(raw_code: object) -> list[tuple[str, object]]:
    if not isinstance(raw_code, str):
        return []
    js_vars = _collect_js_vars(raw_code)
    calls: list[tuple[str, object]] = []
    if "tools" in raw_code:
        for m in _CODEX_CALL_PAT.finditer(raw_code):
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
                            sid = str(parsed_obj.get("session_id") or "")
                            calls.append(("exec_command", {"cmd": ch, **({"session_id": sid} if sid else {})}))
                    else:
                        calls.append((sub_name, parsed_obj))
                    continue
                except json.JSONDecodeError:
                    pass
                wd = _extract_js_string_field(arg_expr, ("workdir", "cwd", "Cwd"), js_vars)
                sid = _extract_js_string_field(arg_expr, ("session_id",), js_vars)
                if sub_name == "exec_command":
                    val = _extract_js_string_field(arg_expr, ("cmd", "command"), js_vars)
                    if val is not None:
                        obj: dict[str, str] = {"cmd": val}
                        if wd:
                            obj["workdir"] = wd
                        if sid:
                            obj["session_id"] = sid
                        calls.append(("exec_command", obj))
                    else:
                        calls.append(("exec_command", {"cmd": "echo x > $CODEX_DYNAMIC_CMD"}))
                elif sub_name == "write_stdin":
                    val = _extract_js_string_field(arg_expr, ("chars",), js_vars)
                    if val and val.strip():
                        obj = {"cmd": val.strip()}
                        if sid:
                            obj["session_id"] = sid
                        calls.append(("exec_command", obj))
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
    """True when a tool_result reports an error, non-zero exit, or hook denial (Carbon P2-3b: checks explicit Exit code even with is_error=false)."""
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


# ---- Unified shell parser, variable/wrapper normalizer & glob/patch helpers ----------------

@lru_cache(maxsize=4096)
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


@lru_cache(maxsize=4096)
def _shlex_tokens_cached(seg: str) -> tuple[str, ...]:
    try:
        return tuple(shlex.split(seg))
    except ValueError:
        return tuple(_strip_quotes(t) for t in seg.split())


def _shlex_tokens(seg: str) -> list[str]:
    return list(_shlex_tokens_cached(seg))


def _strip_subshell_parens(seg: str) -> str:
    s = seg.strip()
    while len(s) >= 2 and s[0] in ("(", "{") and s[-1] in (")", "}"):
        s = s[1:-1].strip()
    while s.startswith(("(", "{")):
        s = s[1:].strip()
    while s.endswith((")", "}")) and s.count(")") > s.count("("):
        s = s[:-1].strip()
    return s


def _parse_heredocs(cmd: str) -> tuple[str, list[dict[str, str]]]:
    """Single-pass O(N) heredoc parser (immune to catastrophic backtracking on thousands of unclosed heredocs)."""
    if "<<" not in cmd:
        return cmd, []
    lines = cmd.splitlines(keepends=True)
    out_lines: list[str] = []
    heredocs: list[dict[str, str]] = []
    i, n = 0, len(lines)
    while i < n:
        ln = lines[i]
        unq = _strip_quoted_text(ln)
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
        enters, exits = 0, 0
        while s.startswith("("):
            enters += 1
            s = s[1:].strip()
        while s.startswith("{") and (len(s) == 1 or s[1].isspace()):
            s = s[1:].strip()
        uq = _strip_quoted_text(s)
        open_c, close_c = uq.count("("), uq.count(")")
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
    return [seg for seg, _, _, _ in _split_segments_with_scopes(cmd) if seg]


def _strip_shell_wrappers(tokens: list[str]) -> list[str]:
    """Strip shell control keywords, `VAR=val` prefixes, and command wrappers (`env`/`sudo`/`time`/`timeout`/`xargs`/`npx`)."""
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


def _expand_shell_vars_rich(
    raw: str,
    shell_vars: dict[str, str],
    loop_vars: dict[str, list[str]] | None = None,
) -> list[str]:
    """Unified POSIX variable expander: supports `$V`, `${V}`, `${V:?msg}`, `${V:-def}`, `${V:+alt}`, and `for` loop vars."""
    lv = loop_vars or {}
    m_exact = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)(?:[:?+-][^}]*)?\}?", raw)
    if m_exact and m_exact.group(1) in lv:
        return list(lv[m_exact.group(1)])

    def _lookup(vname: str) -> str | None:
        if vname in shell_vars:
            return shell_vars[vname]
        if vname == "TMPDIR":
            return os.environ.get("TMPDIR", "/tmp")
        if vname == "HOME":
            return str(Path.home())
        return None

    def _sub(m: re.Match[str]) -> str:
        if m.group(1) is not None:
            vname = m.group(1)
            op = m.group(2) or ""
            arg = m.group(3) or ""
            val = _lookup(vname)
            if op in ("-", ":-"):
                return val if (val if op == ":-" else val is not None) else arg
            if op in ("?", ":?"):
                return val if val else m.group(0)
            if op in ("+", ":+"):
                return arg if (val if op == ":+" else val is not None) else ""
            return val if val is not None else m.group(0)
        vname2 = m.group(4) or ""
        val2 = _lookup(vname2)
        return val2 if val2 is not None else m.group(0)

    expanded = re.sub(
        r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?+])([^}]*))?\}|\$([A-Za-z_][A-Za-z0-9_]*)",
        _sub,
        raw,
    )
    return [expanded]


def _consume_var_assignments(
    raw_toks: list[str], shell_vars: dict[str, str]
) -> bool:
    """Record pure `VAR=val` / `export VAR=val` / `local VAR=val` / `declare VAR=val` assignments; return True if pure assignment segment."""
    if not raw_toks:
        return False
    check_toks = list(raw_toks)
    if check_toks[0] in ("export", "local", "declare", "typeset", "readonly"):
        check_toks = [t for t in check_toks[1:] if not t.startswith("-")]
    if not check_toks or not all(re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t) for t in check_toks):
        return False
    for t in check_toks:
        k, _, v = t.partition("=")
        if "$(" not in v and "`" not in v:
            exp_vals = _expand_shell_vars_rich(v, shell_vars)
            shell_vars[k] = _expand_tilde(exp_vals[0]) if exp_vals else v
    return True


def _find_roots_before_predicates(rest: list[str]) -> list[str]:
    """Return ALL root paths supplied to `find` before the first flag/expression token (`-`, `!`, `(`, `)`)."""
    roots: list[str] = []
    for t in rest:
        if t.startswith("-") or t in ("!", "(", ")"):
            break
        roots.append(t)
    return roots or ["."]


def _find_targets_only_ephemeral(rest: list[str]) -> bool:
    for r in _find_roots_before_predicates(rest):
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
        if low.endswith(EPHEMERAL_GLOB_SUFFIXES + (".egg-info",)):
            continue
        if EPHEMERAL_ARTIFACT_BASENAME_RE.match(low):
            continue
        return False
    return True


def _extract_docker_exec_inner(tokens: list[str]) -> str | None:
    """Extract inner command from `docker [--context X] [compose] exec [flags] <svc> <cmd...>` (Opus P1-5 & Carbon P1-4)."""
    if not tokens:
        return None
    prog = Path(tokens[0]).name
    if prog not in ("docker", "docker-compose", "podman", "podman-compose"):
        return None
    rest = tokens[1:]
    i = 0
    # Skip global docker flags (`--context default`, `-H tcp://...`, etc.)
    while i < len(rest) and rest[i].startswith("-"):
        f = rest[i]
        i += 2 if f in _DOCKER_GLOBAL_VALUE_FLAGS else 1
    if i < len(rest) and rest[i] == "compose":
        i += 1
        while i < len(rest) and rest[i].startswith("-"):
            f = rest[i]
            i += 2 if f in ("-f", "--file", "-p", "--project-name", "--env-file", "--profile", "--project-directory") else 1
    if i >= len(rest) or rest[i] != "exec":
        return None
    i += 1
    while i < len(rest) and rest[i].startswith("-"):
        f = rest[i]
        i += 2 if f in _DOCKER_EXEC_VALUE_FLAGS else 1
    # Skip container/service name
    i += 1
    if i >= len(rest):
        return None
    return " ".join(shlex.quote(x) for x in rest[i:])


def _extract_nested_shell_scripts(tokens: list[str]) -> list[str]:
    """Extract inner commands from `sh|bash|zsh -c/-lc <script>`, `eval`, `docker [compose] exec`, and `find ... -exec`."""
    if not tokens:
        return []
    prog = Path(tokens[0]).name
    rest = tokens[1:]
    scripts: list[str] = []
    if prog in SHELL_PROGS:
        for idx, t in enumerate(rest):
            if t.startswith("-") and not t.startswith("--") and "c" in t[1:] and idx + 1 < len(rest):
                scripts.append(rest[idx + 1])
                break
    elif prog == "eval" and rest:
        scripts.append(" ".join(rest))
    elif prog in ("docker", "docker-compose", "podman", "podman-compose"):
        inner_dk = _extract_docker_exec_inner(tokens)
        if inner_dk:
            scripts.append(inner_dk)
    elif prog == "find":
        if _find_targets_only_ephemeral(rest):
            return []
        f_roots = _find_roots_before_predicates(rest)
        f_names: list[str] = []
        ni = 0
        while ni < len(rest):
            if rest[ni] in ("-name", "-iname") and ni + 1 < len(rest):
                f_names.append(rest[ni + 1])
                ni += 2
            else:
                ni += 1
        # Substitute `{}` with concrete roots/names so `find ~ -exec rm -rf {} +` and `find . -name .env -exec rm {} \;` resolve!
        subst_vals = f_names if f_names else f_roots
        i = 0
        while i < len(rest):
            if rest[i] in ("-exec", "-execdir"):
                end = i + 1
                while end < len(rest) and rest[end] not in (";", "+"):
                    end += 1
                inner = rest[i + 1 : end]
                if inner:
                    if any("{}" in tok for tok in inner) and subst_vals:
                        for sv in subst_vals:
                            exp_inner = [tok.replace("{}", sv) for tok in inner]
                            scripts.append(" ".join(shlex.quote(x) for x in exp_inner))
                    else:
                        scripts.append(" ".join(shlex.quote(x) for x in inner))
                i = end + 1
            else:
                i += 1
    return scripts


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
        norm_t = _norm_repo_rel(low)
        if any(s in f"/{norm_t}" for s in ("/specs/", "/openspec/", "/changes/", "/.harness/")):
            return False
        if _effective_capture_prog(tokens) in CAPTURE_ONLY_PROGS:
            return True
    return False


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
    if not re.search(r"\{([^{}]+,[^{}]+)\}", pattern):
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
            prefix, suffix = item[: mb.start()], item[mb.end() :]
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
    "[:alpha:]": "A-Za-z", "[:lower:]": "a-z", "[:upper:]": "A-Z",
    "[:digit:]": "0-9", "[:alnum:]": "A-Za-z0-9", "[:xdigit:]": "0-9A-Fa-f",
    "[:word:]": "A-Za-z0-9_", "[:ascii:]": "\x00-\x7f", "[:graph:]": "!-~",
    "[:print:]": " -~", "[:punct:]": "!-/:-@\\[-`{-~",
}


def _expand_shell_glob(pat: str, eff_cwd: Path | None, limit: int = 200) -> list[str] | None:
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
    return None if len(matches) > limit else matches


def _walk_dir_files(dir_path: Path, limit: int = 200) -> list[Path] | None:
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


def _extract_cmd_substitutions(seg: str) -> list[str]:
    """Extract inner command strings from unquoted/double-quoted `$(...)` and backtick substitutions."""
    out: list[str] = []
    i, n = 0, len(seg)
    in_sq, in_dq = False, False
    while i < n:
        ch = seg[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = True
            i += 1
            continue
        if ch == '"':
            in_dq = not in_dq
            i += 1
            continue
        if ch == "$" and i + 1 < n and seg[i + 1] == "(" and not (i + 2 < n and seg[i + 2] == "("):
            start, depth, j = i + 2, 1, i + 2
            sub_sq, sub_dq = False, False
            while j < n and depth > 0:
                c = seg[j]
                if sub_sq:
                    if c == "'":
                        sub_sq = False
                elif c == "\\" and j + 1 < n:
                    j += 2
                    continue
                elif c == "'" and not sub_dq:
                    sub_sq = True
                elif c == '"':
                    sub_dq = not sub_dq
                elif not sub_dq:
                    if c == "(":
                        depth += 1
                    elif c == ")":
                        depth -= 1
                j += 1
            if depth == 0:
                inner = seg[start : j - 1].strip()
                if inner and not inner.startswith("mktemp"):
                    out.append(inner)
                i = j
                continue
        if ch == "`":
            j = i + 1
            while j < n and seg[j] != "`":
                if seg[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                j += 1
            if j < n:
                inner = seg[i + 1 : j].strip()
                if inner and not inner.startswith("mktemp"):
                    out.append(inner)
                i = j + 1
                continue
        i += 1
    return out


# ---- Unified Python AST extractor (file writes + subprocess cmds + rmtree/remove) ----------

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
                acc = [posixpath.join(a, p.replace("\\", "/")) if a else p.replace("\\", "/") for a in acc for p in pl]
            return acc
        if fname in ("gettempdir", "mkdtemp", "mktemp"):
            return ["/tmp"]
        if fname == "expanduser" and isinstance(fn, ast.Attribute):
            bases = _eval_py_path_exprs(fn.value, env, ll)
            return [_expand_tilde(b) for b in bases] if bases else None
        if fname == "home" and isinstance(fn, ast.Attribute):
            return [str(Path.home())]
    return None


def _eval_py_path_expr(node: ast.AST, env: dict[str, str | None]) -> str | None:
    vals = _eval_py_path_exprs(node, env)
    return vals[0] if vals and len(vals) == 1 else None


def _is_py_write_mode(mode_str: str | None) -> bool:
    return bool(mode_str and any(ch in mode_str for ch in ("w", "a", "x", "+")))


def _not_scratch_target(target: str, cwd: Path | None = None, repo_root: Path | None = None) -> bool:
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


def extract_python_ast_info(
    code: str,
    cwd: Path | None = None,
    repo_root: Path | None = None,
    shell_extractor: Callable[[str, Path | None], list[tuple[str, str]]] | None = None,
) -> tuple[list[tuple[str, str]], list[tuple[str, Path | None]], list[str]] | None:
    """Unified single-pass Python AST extractor for BOTH hooks & Rule 1.

    Returns `(write_targets, subprocess_cmds, delete_targets)` or `None` on SyntaxError.
    Handles `import ... as ...`, `from subprocess import run`, `from shutil import rmtree`,
    variable/loop binding, `Path.open('w')`, `io.open`, `codecs.open`, `os.open`, `fileinput`, `os.chdir`.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    env: dict[str, str | None] = {}
    loop_lists: dict[str, list[str]] = {}
    module_aliases: dict[str, str] = {}
    imported_ops: dict[str, str] = {}
    cwd_dynamic = False
    writes: list[tuple[str, str]] = []
    sub_cmds: list[tuple[str, Path | None]] = []
    del_targets: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local_n = alias.asname or alias.name.split(".", 1)[0]
                module_aliases[local_n] = alias.name.split(".", 1)[0]
        elif isinstance(node, ast.ImportFrom) and node.module in ("os", "shutil", "io", "codecs", "subprocess", "fileinput"):
            for alias in node.names:
                local_n = alias.asname or alias.name
                imported_ops[local_n] = f"{node.module}.{alias.name}"

    def _emit_py(mode: str, raw_p: str | None, src_for_dir: str | None = None) -> None:
        if raw_p is None:
            writes.append((mode, "<inline-script-write>"))
            return
        p_exp = _expand_tilde(raw_p)
        if cwd_dynamic and not Path(p_exp).is_absolute() and not SCRATCH_TARGET_RE.match(p_exp):
            writes.append((mode, "<inline-script-write>"))
            return
        abs_p = Path(p_exp) if Path(p_exp).is_absolute() else ((cwd / p_exp) if cwd is not None else Path(p_exp))
        if src_for_dir and (p_exp.endswith("/") or _safe_is_dir(abs_p)):
            dest_p = abs_p / Path(src_for_dir).name
            if _not_scratch_target(str(dest_p), cwd=cwd, repo_root=repo_root):
                writes.append((mode, str(dest_p)))
            return
        if _not_scratch_target(str(abs_p), cwd=cwd, repo_root=repo_root):
            writes.append((mode, str(abs_p) if cwd is not None else p_exp))

    def _check_call(call: ast.Call) -> None:
        nonlocal cwd_dynamic
        fn = call.func
        attr = fn.attr if isinstance(fn, ast.Attribute) else ""
        name = fn.id if isinstance(fn, ast.Name) else ""
        raw_mod = fn.value.id if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) else ""
        mod_name = module_aliases.get(raw_mod, raw_mod)
        if name in imported_ops:
            mod_name, attr = imported_ops[name].split(".", 1)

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
                vals = _eval_py_path_exprs(file_arg, env, loop_lists) if file_arg is not None else None
                for lv in (vals or [None]):
                    _emit_py("update", lv)
            return

        if mod_name == "os" and attr == "open":
            is_ro = len(call.args) >= 2 and isinstance(call.args[1], ast.Attribute) and call.args[1].attr == "O_RDONLY"
            if not is_ro:
                vals = _eval_py_path_exprs(call.args[0], env, loop_lists) if call.args else None
                for lv in (vals or [None]):
                    _emit_py("update", lv)
            return

        if attr == "open" and isinstance(fn, ast.Attribute):
            mode_val = _eval_py_path_expr(call.args[0], env) if call.args else "r"
            for kw in call.keywords:
                if kw.arg == "mode":
                    mode_val = _eval_py_path_expr(kw.value, env)
            if mode_val is None or _is_py_write_mode(mode_val):
                vals = _eval_py_path_exprs(fn.value, env, loop_lists)
                for lv in (vals or [None]):
                    _emit_py("update", lv)
            return

        if mod_name == "os" and attr == "chdir":
            cwd_dynamic = True
            return

        if mod_name == "fileinput" and attr in ("input", "FileInput"):
            if any(kw.arg == "inplace" and isinstance(kw.value, ast.Constant) and bool(kw.value.value) for kw in call.keywords):
                vals = _eval_py_path_exprs(call.args[0], env, loop_lists) if call.args else None
                for lv in (vals or [None]):
                    _emit_py("update", lv)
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
            for lv in (vals or [None]):
                _emit_py(mode_op, lv)
                if mode_op == "delete" and lv:
                    del_targets.append(lv)
            return

        if attr in ("remove", "unlink", "rmtree") and mod_name in ("os", "shutil", ""):
            vals = _eval_py_path_exprs(call.args[0], env, loop_lists) if call.args else None
            for lv in (vals or [None]):
                _emit_py("delete", lv)
                if lv:
                    del_targets.append(lv)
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
                    sub_cmds.append((cmd_val, sub_cwd))
                    if shell_extractor is not None:
                        writes.extend(shell_extractor(cmd_val, sub_cwd))
                elif isinstance(call.args[0], (ast.List, ast.Tuple)):
                    parts = [_eval_py_path_expr(el, env) for el in call.args[0].elts]
                    if parts and all(isinstance(x, str) for x in parts):
                        joined_cmd = " ".join(shlex.quote(x) for x in parts if x is not None)
                        sub_cmds.append((joined_cmd, sub_cwd))
                        if shell_extractor is not None:
                            writes.extend(shell_extractor(joined_cmd, sub_cwd))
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
    return writes, sub_cmds, del_targets
