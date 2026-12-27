#!/usr/bin/env python3
"""Layer 0 minimal shared core for ai-toolkit hooks (`guard_check.py` & `claim_check.py`).

Zero internal dependencies (stdlib only, Python 3.9+). Provides:
  - Canonical tool names, path classifiers (code vs docs vs tests vs structural), and guard-mode/logging
  - ELOOP-safe path resolution, repo/managed-root discovery, and `spec_check.py` / `check_indexes.py` bridge
  - Compact File Plan & proposal `[DEC-NN]` parsers
  - Tiny turn-scoped `HOME`-isolated state store (`~/.cache/ai-toolkit/guard-state`, under `fcntl.flock`)
  - 3-host protocol & tail-window transcript iterator (Claude Code, Codex, Antigravity)
"""
from __future__ import annotations

import errno
import hashlib
import importlib.util
import json
import os
import posixpath
import re
import sys
import time
import unicodedata
from pathlib import Path
from typing import Callable, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

# ---- Tool sets & canonical regexes ---------------------------------------------------------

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
DEC_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[([^\]]+)\]\s*.*(\[DEC-[A-Z0-9-]+\])", re.M)
UNCHECKED_TASK_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[ \]\s+\S", re.M)

INJECTED_PREFIXES = (
    "<task-notification", "<system-reminder", "<local-command", "<command-",
    "<SYSTEM_MESSAGE>", "<task-notification>", "[SYSTEM NOTIFICATION - NOT USER INPUT]",
    "<environment_context", "<permissions", "<collaboration_mode",
    "<hook_prompt", "<INSTRUCTIONS>", "# AGENTS.md instructions",
    "Caveat:", "[Request interrupted",
)
INJECTED_BLOCK_RE = re.compile(
    r"<(?:INSTRUCTIONS|environment_context|hook_prompt\b[^>]*|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE|task-notification)>.*?"
    r"</(?:INSTRUCTIONS|environment_context|hook_prompt|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE|task-notification)>"
    r"(?:\s*Read the output file to retrieve the result:[^\r\n]*)?",
    re.S,
)
DENIED_OUTPUT_RE = re.compile(
    r'"permissionDecision"\s*:\s*"deny"|"decision"\s*:\s*"deny"|'
    r"apply_patch verification failed|Failed to (?:read file|find expected lines)|Atomic edit aborted",
    re.I,
)
FAILED_OUTPUT_RE = re.compile(
    r"(?:^|\n)\s*(?:Exit code|Command exited with code|Process exited with code|VERIFY FAIL \(exit)\s*:?\s*[1-9]\d*|"
    r'"exit_code"\s*:\s*[1-9]\d*|exec_command failed:|'
    r'"permissionDecision"\s*:\s*"deny"|"decision"\s*:\s*"deny"|'
    r"apply_patch verification failed|Failed to (?:read file|find expected lines)|Atomic edit aborted",
    re.I,
)
POLL_FAIL_XML_RE = re.compile(
    r"<exit[-_]code>\s*(?!0\s*</exit[-_]code>)-?\d+\s*</exit[-_]code>|"
    r"<status>\s*(?:failed|error|killed|timed_out|stopped|cancelled|canceled|aborted)\s*</status>|"
    r"(?:^|\n)\s*Status\s*:\s*(?:failed|error|killed|timed_out|stopped|cancelled|canceled|aborted)\b",
    re.I,
)
BG_OUTPUT_RE = re.compile(
    r"Process running with session ID\s+(?P<codex_id>\S+)|"
    r"Command running in background(?:\s+with\s+ID:\s*(?P<claude_id>\S+))?|"
    r"(?:moved to the background|manually backgrounded by user)\s*(?:\(\s*|with\s+)ID:\s*(?P<moved_id>[^)\s]+)|"
    r"Tool is running as a background task with task id:\s*(?P<agy_id>\S+)",
    re.I,
)
_BG_OUTPUT_RE = BG_OUTPUT_RE
_BG_EXIT0_RE = re.compile(r"(?:^|\n)\s*(?:Process|Command) exited with code\s+0\b", re.I)

SECRET_BASENAME_RE = re.compile(
    r"^(?:\.env(?:\..+)?|id_rsa(?:\.pub)?|id_ed25519(?:\.pub)?|id_ecdsa(?:\.pub)?|.*\.pem|.*\.key|.*\.p12|.*\.pfx)$",
    re.I,
)
SAFE_ENV_BASENAME_RE = re.compile(r"^\.env(?:\.[^/]+)*\.(?:example|sample|template|dist|schema|bak|backup)$", re.I)

NON_PROD_PREFIXES = (
    "specs/", "openspec/", "changes/", "docs/", ".harness/", "tests/", "test/", "__tests__/",
    "build/", "dist/", "out/", "target/", ".cache/", "coverage/",
)
TEST_DIR_SEG_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|testdata|__snapshots__|androidTest|unitTests?|integrationTests?|e2e)/",
    re.I,
)
TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:test_[^/]+|[^/]+_test\.[^/]+|[^/]+\.(?:test|spec)\.[^/]+|[A-Za-z0-9_]+(?:Test|Tests|IT|Spec)\.[^/]+)$",
)
DOC_SUFFIXES = (".md", ".mdx", ".rst", ".adoc", ".diff", ".patch", ".log", ".out", ".err", ".csv", ".tsv", ".stamp")
CONFIG_TXT_BASENAMES = frozenset({"cmakelists.txt", "robots.txt", "humans.txt", "security.txt", "llms.txt"})
LOCKFILE_BASENAMES = frozenset({
    "cargo.lock", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
    "bun.lock", "bun.lockb", "uv.lock", "poetry.lock", "pipfile.lock",
    "gemfile.lock", "go.sum", "go.work.sum", "composer.lock", "flake.lock",
    "mix.lock", "pubspec.lock", "podfile.lock", "package.resolved",
    "packages.lock.json", "gradle.lockfile", "npm-shrinkwrap.json", ".terraform.lock.hcl",
})
COMPANION_CONFIG_BASENAMES = LOCKFILE_BASENAMES | frozenset({
    "pyproject.toml", "package.json", "cargo.toml", "go.mod", "gemfile",
    "requirements.txt", "requirements-dev.txt", "setup.cfg", "setup.py",
    "tsconfig.json", "makefile", ".gitignore", ".editorconfig",
    ".prettierrc", ".eslintrc", "ruff.toml", "pytest.ini", "tox.ini",
    "license", "changelog", "credits.md", "readme", "conftest.py",
    ".env.example", ".env.sample", ".env.template", ".openspec.yaml",
})
EPHEMERAL_CACHE_DIRS = frozenset({
    ".pytest_cache", "__pycache__", ".mypy_cache", ".ruff_cache", ".tox", ".nox",
    ".venv", "venv", "node_modules", ".cache", ".nyc_output",
    ".next", ".nuxt", ".svelte-kit", ".parcel-cache", ".turbo",
    "htmlcov", ".eggs",
})
BUILD_ARTIFACT_DIRS = frozenset({"build", "dist", "out", "target", "coverage", "playwright-report", "test-results"})
EPHEMERAL_CLEANUP_DIRS = EPHEMERAL_CACHE_DIRS | frozenset({"playwright-report", "test-results", "coverage"})
_MONOREPO_ROOT_PARENTS = frozenset({"packages", "apps", "services", "modules", "libs"})
UNTRACKED_NOISE_SUFFIXES = (
    ".sqlite", ".sqlite3", ".db", ".db-wal", ".db-shm",
    ".pyc", ".pyo", ".class", ".o", ".obj", ".so", ".dylib", ".dll",
    ".whl", ".egg", ".lcov", ".gcda", ".gcno", ".profraw", ".profdata",
    ".tsbuildinfo", ".tmp", ".bak", ".orig", ".swp", ".snap", ".snapshot",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf",
)
STRUCTURAL_BOUNDARY_RE = re.compile(
    r"(?:^|/)migrations/|\.sql$|(?:^|/)schema\.[^/]+$|\.tf(?:\.json|vars)?$|(?:^|/)Dockerfile[^/]*$|(?:^|/)\.github/workflows/",
    re.I,
)
LIVING_SPEC_PATH_RE = re.compile(r"^(?:openspec/)?specs/(?!changes(?:/|$)).+/spec\.md$")
LIVING_SPEC_DIR_RE = re.compile(r"^(?:openspec/)?specs/(?!changes(?:/|$))[^/]+(?:/.*)?$")
ARCHIVE_ANY_PATH_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/archive(?:/|$)")
CHANGE_PROPOSAL_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)/proposal\.md$")
EMERGENCY_FILE_RE = re.compile(r"(?:^|/)\.harness/emergency(?:/[^/]+|[^/]*)\.md$", re.I)

_FP_PATH_CHARS = r"\w./@()+\[\]*$-"
FILE_OP_PREFIX_RE = re.compile(
    rf"(?:\*\*|`)?\[(Create|Modify|Delete)\](?:\*\*|`)?\s*(?::|—|–|-|\|)?\s*`?([{_FP_PATH_CHARS}]+)`?",
    re.I,
)
FILE_OP_SUFFIX_RE = re.compile(
    rf"`?([{_FP_PATH_CHARS}]+)`?\s*(?::|—|–|-|\|)?\s*(?:\*\*|`)?\[(Create|Modify|Delete)\](?:\*\*|`)?",
    re.I,
)

RECEIPT_TTL_SECONDS = 24 * 3600
EMERGENCY_MAX_TTL_SECONDS = 24 * 3600 + 60
TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024
MAX_CONTENT_HASH_BYTES = 16 * 1024 * 1024


# ---- Guard mode & logging ------------------------------------------------------------------

def read_guard_mode(script_file: str | Path | None = None) -> str:
    """Resolve guard mode: `TOOLKIT_GUARD_MODE` env overrides sibling `version.json`, default `enforce`."""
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


def log_guard_warning(hook: str, reason: str, *, mode: str = "warn", hard: bool = False) -> None:
    first_line = reason.splitlines()[0] if reason else ""
    tag = "guard_check warn" if (hook == "guard-check" and mode == "warn") else (f"{hook} {mode}" if mode == "warn" else hook)
    print(f"[{tag}] {first_line}", file=sys.stderr)
    try:
        lp = guard_warn_log_path()
        lp.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts": int(time.time()), "hook": hook, "mode": mode, "hard": hard, "reason": reason}
        with lp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ---- ELOOP-safe path helpers & repo/managed-root discovery ---------------------------------

def expand_tilde(raw: str) -> str:
    if raw == "~":
        return str(Path.home())
    if raw.startswith("~/"):
        return str(Path.home() / raw[2:])
    return raw


def safe_resolve(p: Path) -> Path | None:
    try:
        return p.resolve()
    except OSError:
        return None


def safe_is_file(p: Path) -> bool:
    try:
        return p.is_file()
    except OSError:
        return False


def safe_is_dir(p: Path) -> bool:
    try:
        return p.is_dir()
    except OSError:
        return False


def safe_read_text(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def file_sha256(p: Path) -> str:
    try:
        st = p.stat()
        if not os.path.isfile(p) or st.st_size > MAX_CONTENT_HASH_BYTES:
            return f"BIG:{st.st_size}:{st.st_mtime_ns}" if os.path.isfile(p) else ""
        return hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        return ""


def norm_rel(raw: str) -> str:
    s = unicodedata.normalize("NFC", raw.replace("\\", "/").strip())
    while s.startswith("./"):
        s = s[2:]
    return posixpath.normpath(s) if s else ""


def resolve_rel(raw: str, cwd: Path, repo_root: Path) -> str | None:
    """Resolve `raw` path relative to `repo_root` (returns None if outside `repo_root` or ELOOP)."""
    if not raw or not raw.strip():
        return None
    p = Path(expand_tilde(raw.strip()))
    if not p.is_absolute():
        p = cwd / p
    rp = safe_resolve(p)
    rr = safe_resolve(repo_root)
    if rp is None or rr is None:
        return None
    try:
        rel = rp.relative_to(rr).as_posix()
    except ValueError:
        return None
    return norm_rel(rel)


def is_scratch_temp_path(raw: str, cwd: Path | None = None) -> bool:
    s = expand_tilde(raw.strip())
    if not s:
        return False
    p = Path(s)
    if not p.is_absolute() and cwd is not None:
        p = cwd / p
    rp = safe_resolve(p) or p
    ps = rp.as_posix()
    tmp_env = os.environ.get("TMPDIR", "").strip().rstrip("/")
    prefixes = ["/tmp", "/private/tmp", "/var/folders", "/private/var/folders"]
    if tmp_env:
        tr = safe_resolve(Path(tmp_env))
        if tr is not None:
            prefixes.append(tr.as_posix())
    return any(ps == pref or ps.startswith(pref + "/") for pref in prefixes)


def find_git_worktree_root(start: Path) -> Path | None:
    cur = safe_resolve(start) or start
    if safe_is_file(cur):
        cur = cur.parent
    for cand in (cur, *cur.parents):
        g = cand / ".git"
        try:
            if g.exists():
                return cand
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                continue
    return None


def find_repo_root(start: Path) -> Path:
    cur = safe_resolve(start) or start
    if safe_is_file(cur):
        cur = cur.parent
    return find_git_worktree_root(cur) or cur


def is_managed_repo_dir(d: Path) -> bool:
    """True when `d` is a spec-managed root (contains `openspec/`, `specs/changes/`, `specs/index.md`, or root `changes/`)."""
    if not safe_is_dir(d):
        return False
    # Never misclassify `<repo>/specs/`, `<repo>/openspec/`, or a `changes/<slug>` / `changes/archive/<slug>` dir as a repo root
    # (exempt a real Git checkout root whose directory happens to be named `specs` or `openspec`)
    is_git_top = False
    try:
        is_git_top = (d / ".git").exists()
    except OSError:
        pass
    if (
        (d.name in ("specs", "openspec") and not is_git_top)
        or d.parent.name == "changes"
        or (d.parent.name == "archive" and d.parent.parent.name == "changes")
    ):
        return False
    if safe_is_dir(d / "openspec" / "changes") or safe_is_dir(d / "openspec" / "specs"):
        return True
    if safe_is_dir(d / "specs" / "changes") or safe_is_file(d / "specs" / "index.md"):
        return True
    if safe_is_dir(d / "specs") and any(safe_is_file(p) for p in (d / "specs").glob("*/spec.md")):
        return True
    if safe_is_dir(d / "changes") and (safe_is_dir(d / "specs") or any(safe_is_file(p) for p in (d / "changes").glob("*/proposal.md"))):
        return True
    return False


def find_managed_root(start: Path) -> Path | None:
    """Walk up from `start` (stopping at git root) to find the nearest spec-managed root (monorepo-aware)."""
    cur = safe_resolve(start) or start
    if safe_is_file(cur):
        cur = cur.parent
    git_root = find_git_worktree_root(cur)
    for cand in (cur, *cur.parents):
        if is_managed_repo_dir(cand):
            return cand
        if git_root is not None and cand == git_root:
            break
    return None


# ---- Path classification (Code vs Docs vs Tests vs Structural) -----------------------------

def _is_root_or_pkg_dir(dir_parts: list[str], target_dirs: frozenset[str]) -> bool:
    return bool(
        (dir_parts and dir_parts[0] in target_dirs)
        or (len(dir_parts) >= 3 and dir_parts[0] in _MONOREPO_ROOT_PARENTS and dir_parts[2] in target_dirs)
    )


def is_doc_or_non_code_path(rel: str) -> bool:
    """True for docs, markdown, specs, plain notes, and ephemeral/noise files (NEVER triggers test-run demands)."""
    r = norm_rel(rel)
    if not r or r == ".":
        return True
    low = r.lower()
    base = posixpath.basename(low)
    parts = [p for p in low.split("/") if p]
    dir_parts = parts[:-1]
    if any(p in EPHEMERAL_CACHE_DIRS or p.endswith(".egg-info") for p in parts):
        return True
    if low.startswith(("docs/", "specs/", "openspec/", "changes/", ".harness/")):
        return True
    if base in (
        ".openspec.yaml", "readme", "readme.md", "changelog", "changelog.md",
        "license", "license.md", "credits.md", ".ds_store", ".gitignore",
        ".coverage", "coverage.json", "coverage-summary.json", "coverage.xml", "junit.xml",
        "test-results.json", "test-results.xml", "build-info.json",
    ) or base.startswith(".coverage."):
        return True
    if low in BUILD_ARTIFACT_DIRS or _is_root_or_pkg_dir(dir_parts, BUILD_ARTIFACT_DIRS):
        return True
    if low.endswith(DOC_SUFFIXES) or low.endswith(UNTRACKED_NOISE_SUFFIXES):
        return True
    if low.endswith(".txt") and base not in CONFIG_TXT_BASENAMES and not base.startswith("requirements"):
        return True
    return False


def _is_non_source_fixtures_path(rel: str) -> bool:
    parts = [p for p in norm_rel(rel).lower().split("/")[:-1] if p]
    if "fixtures" in parts:
        idx = parts.index("fixtures")
        return not any(p in _STRUCT_SOURCE_TREE_DIRS for p in parts[:idx])
    return False


def is_test_path(rel: str) -> bool:
    r = norm_rel(rel)
    return bool(TEST_DIR_SEG_RE.search(r) or TEST_FILE_RE.search(r) or _is_non_source_fixtures_path(r))


_COLOCATED_SCHEMA_TEST_RE = re.compile(
    r"(?:^|/)(?:schema\.(?:test|spec)\.[^/]+|test_schema\.[^/]+|schema_test\.[^/]+)$",
    re.I,
)
_STRUCT_ROOT_OUTPUT_DIRS = frozenset({"dist", "out", "playwright-report", "test-results"})
_STRUCT_SOURCE_TREE_DIRS = frozenset({
    "src", "lib", "app", "pkg", "internal", "cmd", "components", "locales", "i18n", "schemas", "config",
})


def is_structural_boundary(rel: str) -> bool:
    r = norm_rel(rel)
    low = r.lower()
    base = posixpath.basename(low)
    parts = [p for p in low.split("/")[:-1] if p]
    if low.startswith(("docs/", "specs/", "openspec/", "changes/", ".harness/")):
        return False
    if _is_root_or_pkg_dir(parts, _STRUCT_ROOT_OUTPUT_DIRS):
        return False
    if low.endswith(DOC_SUFFIXES) or low.endswith(UNTRACKED_NOISE_SUFFIXES):
        return False
    if low.endswith(".txt") and base not in CONFIG_TXT_BASENAMES and not base.startswith("requirements"):
        return False
    if TEST_DIR_SEG_RE.search(r) or _COLOCATED_SCHEMA_TEST_RE.search(low):
        return False
    if "fixtures" in parts:
        idx = parts.index("fixtures")
        if not any(p in _STRUCT_SOURCE_TREE_DIRS for p in parts[:idx]):
            return False
    return bool(STRUCTURAL_BOUNDARY_RE.search(r))


def is_prod_source_path(rel: str) -> bool:
    """True for production code/config files subject to Spec Tier 0/1 gates (excludes docs, specs, tests, lockfiles)."""
    r = norm_rel(rel)
    if not r or r == ".":
        return False
    if is_structural_boundary(r):
        return True
    if is_doc_or_non_code_path(r) or is_test_path(r):
        return False
    low = r.lower()
    if low in ("specs", "openspec", "changes", "docs", ".harness", "tests", "test", "__tests__") or low.startswith(NON_PROD_PREFIXES):
        return False
    base = posixpath.basename(low)
    if low.endswith(".lock") or base in COMPANION_CONFIG_BASENAMES or SAFE_ENV_BASENAME_RE.match(base) or SECRET_BASENAME_RE.match(base):
        return False
    return True


def is_verifiable_code_path(rel: str) -> bool:
    """True for any code/test/config file whose edit requires verification before claiming tests pass."""
    r = norm_rel(rel)
    if not r or r == ".":
        return False
    if is_structural_boundary(r):
        return True
    if is_doc_or_non_code_path(r):
        return False
    low = r.lower()
    base = posixpath.basename(low)
    if low.endswith(".lock") or base in LOCKFILE_BASENAMES or SAFE_ENV_BASENAME_RE.match(base):
        return False
    return True


# ---- `spec_check.py` / `check_indexes.py` in-process bridge --------------------------------

def _load_script_module(script_name: str, mod_key: str) -> object | None:
    if mod_key in sys.modules:
        return sys.modules[mod_key]
    here = Path(__file__).resolve()
    cands = [
        here.parents[1] / "engineering" / "skills" / "spec" / "scripts" / script_name,
        here.parents[2] / "engineering" / "skills" / "spec" / "scripts" / script_name,
        Path.home() / ".agents" / "skills" / "spec" / "scripts" / script_name,
        Path.home() / ".claude" / "skills" / "spec" / "scripts" / script_name,
        Path.home() / ".gemini" / "config" / "skills" / "spec" / "scripts" / script_name,
    ]
    for p in cands:
        if safe_is_file(p):
            try:
                spec = importlib.util.spec_from_file_location(mod_key, p)
                if spec and spec.loader:
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules[mod_key] = mod
                    spec.loader.exec_module(mod)
                    return mod
            except Exception:
                sys.modules.pop(mod_key, None)
    return None


def load_spec_check() -> object | None:
    return _load_script_module("spec_check.py", "_toolkit_spec_check")


def load_check_indexes() -> object | None:
    return _load_script_module("check_indexes.py", "_toolkit_check_indexes")


# ---- Active change, `[DEC-NN]`, and File Plan helpers --------------------------------------

def parse_change_meta(ch_dir: Path) -> dict[str, object]:
    meta_f = ch_dir / ".openspec.yaml"
    if not safe_is_file(meta_f):
        return {}
    out: dict[str, object] = {}
    for raw in safe_read_text(meta_f).splitlines():
        ln = raw.split("#", 1)[0].strip()
        if ":" not in ln:
            continue
        k, v = (x.strip() for x in ln.split(":", 1))
        if v.lower() == "true":
            out[k] = True
        elif v.lower() == "false":
            out[k] = False
        else:
            out[k] = v.strip("\"'")
    return out


def discover_active_change_dirs(repo_root: Path) -> list[Path]:
    out: list[Path] = []
    seen: set[Path] = set()
    for cr in (repo_root / "openspec" / "changes", repo_root / "specs" / "changes", repo_root / "changes"):
        if not safe_is_dir(cr):
            continue
        try:
            for d in sorted(cr.iterdir()):
                if not safe_is_dir(d) or d.name == "archive" or d.name.startswith("."):
                    continue
                rd = safe_resolve(d) or d
                if rd in seen:
                    continue
                meta = parse_change_meta(d)
                if str(meta.get("phase") or "").lower() == "parked":
                    continue
                seen.add(rd)
                out.append(d)
        except OSError:
            continue
    return out


def proposal_dec_states(prop_path: Path) -> tuple[set[str], set[str]]:
    """Return `(unchecked_dec_ids, checked_dec_ids)` from `proposal.md`."""
    unchecked: set[str] = set()
    checked: set[str] = set()
    if not safe_is_file(prop_path):
        return unchecked, checked
    in_fence = False
    for ln in safe_read_text(prop_path).splitlines():
        if re.match(r"^\s*(?:```|~~~)", ln):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = DEC_LINE_RE.match(ln)
        if not m:
            continue
        mark, dec_id = m.group(1).strip(), m.group(2)
        if mark in ("x", "X"):
            checked.add(dec_id)
        else:
            unchecked.add(dec_id)
    return unchecked, checked


def proposal_has_open_decisions(prop_path: Path) -> bool:
    unchecked, _ = proposal_dec_states(prop_path)
    return bool(unchecked)


def extract_file_plan(ch_dir: Path) -> tuple[bool, list[str]]:
    """Return `(has_file_plan_section, declared_patterns)` from `tasks.md` / `design.md`."""
    patterns: list[str] = []
    has_section = False
    for fname in ("tasks.md", "design.md"):
        fp = ch_dir / fname
        if not safe_is_file(fp):
            continue
        in_fence = False
        in_fp = False
        for ln in safe_read_text(fp).splitlines():
            if re.match(r"^\s*(?:```|~~~)", ln):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            if re.match(r"^#{1,3}\s+File\s+Plan\b", ln, re.I):
                has_section = True
                in_fp = True
                continue
            if in_fp and re.match(r"^#{1,3}\s+", ln):
                in_fp = False
            if not in_fp:
                continue
            m = FILE_OP_PREFIX_RE.search(ln)
            if m:
                patterns.append(norm_rel(m.group(2)))
                continue
            m2 = FILE_OP_SUFFIX_RE.search(ln)
            if m2:
                patterns.append(norm_rel(m2.group(1)))
    return has_section, patterns


def file_plan_matches(rel: str, patterns: list[str]) -> bool:
    r = norm_rel(rel)
    if not r or not patterns:
        return False
    import fnmatch
    for pat in patterns:
        p = norm_rel(pat).rstrip("/")
        if not p:
            continue
        if r == p or r.startswith(p + "/") or fnmatch.fnmatch(r, p):
            return True
    return False


# ---- Tiny turn-scoped HOME-isolated state store --------------------------------------------

def state_dir() -> Path:
    override = os.environ.get("TOOLKIT_GUARD_DIR", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".cache" / "ai-toolkit" / "guard-state"


def _state_path(key: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    return state_dir() / f"{digest}.json"


def session_state_key(repo_root: Path, session_id: str) -> str:
    rr = safe_resolve(repo_root) or repo_root
    return f"v2:{rr.as_posix()}:{session_id}"


def read_state(key: str) -> dict:
    if not key:
        return {}
    p = _state_path(key)
    if not safe_is_file(p):
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        ts = data.get("_ts")
        if isinstance(ts, (int, float)) and time.time() - ts > RECEIPT_TTL_SECONDS:
            return {}
        return data
    except (OSError, json.JSONDecodeError):
        return {}


def update_state(key: str, mutator: Callable[[dict], bool]) -> dict:
    """Atomically read-modify-write state JSON under `fcntl.flock`."""
    if not key:
        return {}
    p = _state_path(key)
    lock_fd: int | None = None
    try:
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if fcntl is not None:
            lock_fd = os.open(str(p.with_suffix(".lock")), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        cur = read_state(key)
        if mutator(cur):
            cur["_ts"] = time.time()
            tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, p)
        return cur
    except OSError:
        return {}
    finally:
        if lock_fd is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(lock_fd)
            except OSError:
                pass


def snapshot_active_proposals(repo_root: Path) -> dict[str, dict[str, list[str]]]:
    snap: dict[str, dict[str, list[str]]] = {}
    for ch in discover_active_change_dirs(repo_root):
        prop = ch / "proposal.md"
        if not safe_is_file(prop):
            continue
        rel = resolve_rel(str(prop), repo_root, repo_root)
        if not rel:
            continue
        unc, chk = proposal_dec_states(prop)
        snap[rel] = {"unchecked": sorted(unc), "checked": sorted(chk)}
    return snap


def check_turn_dec_invariant(
    repo_root: Path,
    turn_snap: dict[str, dict[str, list[str]]] | None,
    *,
    approved_from_git: Callable[[str, set[str]], bool] | None = None,
) -> str | None:
    """Block if any active `proposal.md` gained a checked `[x] [DEC-NN]` since the start of this turn."""
    if not isinstance(turn_snap, dict):
        return None
    for ch in discover_active_change_dirs(repo_root):
        prop = ch / "proposal.md"
        if not safe_is_file(prop):
            continue
        rel = resolve_rel(str(prop), repo_root, repo_root)
        if not rel:
            continue
        _, cur_chk = proposal_dec_states(prop)
        if not cur_chk:
            continue
        prev_entry = turn_snap.get(rel) or {}
        prev_known = set(prev_entry.get("checked") or ()) | set(prev_entry.get("unchecked") or ())
        added_set = cur_chk - prev_known
        if added_set and approved_from_git is not None and approved_from_git(rel, added_set):
            continue
        added_chk = sorted(added_set)
        if added_chk:
            return (
                f"Blocked: `{rel}` has decision(s) {', '.join(added_chk)} checked `[x]` in the same turn they were "
                "created. Only the human may sign off `[DEC-NN]` items; revert them to `- [ ]` and wait for human approval."
            )
    return None


# ---- 3-Host protocol & unified transcript parsing ------------------------------------------

def is_antigravity(payload: dict) -> bool:
    return any(k in payload for k in ("hookEventName", "transcriptPath", "terminationReason", "executionNum", "toolCall"))


def is_claude_code(payload: dict) -> bool:
    if is_antigravity(payload):
        return False
    if "hook_event_name" in payload and "turn_id" not in payload and "model" not in payload:
        return True
    return str(payload.get("tool_name") or "") in ("Bash", "Edit", "MultiEdit", "Write", "Read", "NotebookEdit")


def parse_args(args: object) -> object:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return args
    if isinstance(args, dict):
        out = {}
        for k, v in args.items():
            if isinstance(v, str) and len(v) >= 2 and ((v[0] in '[{"' and v[-1] in ']}"') or v in ("true", "false")):
                try:
                    out[k] = json.loads(v)
                    continue
                except json.JSONDecodeError:
                    pass
            out[k] = v
        return out
    return args


def is_truthy(v: object) -> bool:
    return v if isinstance(v, bool) else (isinstance(v, str) and v.strip().lower() == "true")


def is_mcp_apply_edits(name: str) -> bool:
    return bool(MCP_APPLY_EDITS_RE.search(name))


def is_mcp_run_checks(name: str) -> bool:
    return bool(MCP_RUN_CHECKS_RE.search(name))


def tool_cwd(parsed: object, base_cwd: Path) -> Path:
    if isinstance(parsed, dict):
        for k in ("workdir", "Cwd", "cwd"):
            raw = parsed.get(k)
            if isinstance(raw, str) and raw.strip():
                p = Path(expand_tilde(raw.strip()))
                return p if p.is_absolute() else (base_cwd / p)
    return base_cwd


def command_of(args: object) -> str | None:
    parsed = parse_args(args)
    if isinstance(parsed, str):
        return parsed.strip() or None
    if not isinstance(parsed, dict):
        return None
    for k in ("command", "CommandLine", "cmd"):
        v = parsed.get(k)
        if isinstance(v, list) and v:
            if len(v) >= 3 and Path(str(v[0])).name in ("bash", "sh", "zsh") and str(v[1]).startswith("-") and "c" in str(v[1]):
                v = str(v[-1])
            else:
                v = " ".join(str(x) for x in v)
        if isinstance(v, str) and v.strip():
            return v
    return None


def resolve_codex_transcript(session_id: str) -> str:
    if not session_id:
        return ""
    sess_dir = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")) / "sessions"
    if not safe_is_dir(sess_dir):
        return ""
    try:
        matches = sorted(sess_dir.rglob(f"*{session_id}*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        return str(matches[0]) if matches else ""
    except OSError:
        return ""


def resolve_agy_transcript(payload: dict) -> str:
    raw = payload.get("transcriptPath")
    if isinstance(raw, str) and raw.strip():
        p = Path(raw)
        if p.name == "transcript.jsonl" and safe_is_file(p.with_name("transcript_full.jsonl")):
            return str(p.with_name("transcript_full.jsonl"))
        if safe_is_file(p):
            return raw
    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir.strip():
        logs = Path(art_dir) / ".system_generated" / "logs"
        for fn in ("transcript_full.jsonl", "transcript.jsonl"):
            cand = logs / fn
            if safe_is_file(cand):
                return str(cand)
    return ""


def load_transcript_entries(path: Path) -> list[dict]:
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
    for ln in raw.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            continue
    return out


def is_user_prompt(entry: dict) -> bool:
    t = entry.get("type")
    if t == "USER_INPUT":
        src = str(entry.get("source") or "")
        if src and src != "USER_EXPLICIT":
            return False
        content = entry.get("content", "")
        txt = content if isinstance(content, str) else ""
        cleaned = INJECTED_BLOCK_RE.sub("", txt).strip()
        return bool(cleaned) and not cleaned.startswith(INJECTED_PREFIXES)
    if t == "response_item":
        p = entry.get("payload")
        if isinstance(p, dict) and p.get("type") == "message" and p.get("role") == "user":
            parts = p.get("content") or []
            if isinstance(parts, list):
                for c in parts:
                    if isinstance(c, dict) and c.get("type") in ("input_text", "text"):
                        cleaned = INJECTED_BLOCK_RE.sub("", str(c.get("text") or "")).strip()
                        if cleaned and not cleaned.startswith(INJECTED_PREFIXES):
                            return True
        return False
    if t == "user":
        if entry.get("isMeta") or entry.get("isCompactSummary"):
            return False
        origin = entry.get("origin")
        if isinstance(origin, dict) and origin.get("kind") == "task-notification":
            return False
        msg = entry.get("message")
        content = msg.get("content") if isinstance(msg, dict) else entry.get("content")
        if isinstance(content, str):
            cleaned = INJECTED_BLOCK_RE.sub("", content).strip()
            return bool(cleaned) and not cleaned.startswith(INJECTED_PREFIXES)
        if isinstance(content, list):
            if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                return False
            for b in content:
                if isinstance(b, dict) and b.get("type") == "text":
                    cleaned = INJECTED_BLOCK_RE.sub("", str(b.get("text") or "")).strip()
                    if cleaned and not cleaned.startswith(INJECTED_PREFIXES):
                        return True
    return False


def latest_user_turn_fingerprint(entries: list[dict], fallback: str = "") -> str:
    for idx in range(len(entries) - 1, -1, -1):
        e = entries[idx]
        if not is_user_prompt(e):
            continue
        parts = [f"{k}={e[k]}" for k in ("uuid", "promptId", "id", "timestamp", "created_at", "step_index") if e.get(k)]
        if parts:
            return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]
        return hashlib.sha256(json.dumps(e, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
    if fallback:
        return hashlib.sha256(fallback.encode("utf-8")).hexdigest()[:12]
    return ""


def result_text(obj: dict) -> str:
    parts: list[str] = []
    for k in ("content", "output", "stdout", "stderr", "error"):
        v = obj.get(k)
        if isinstance(v, str) and v:
            parts.append(v)
        elif isinstance(v, list):
            for it in v:
                if isinstance(it, dict) and isinstance(it.get("text"), str):
                    parts.append(it["text"])
                elif isinstance(it, str):
                    parts.append(it)
    return "\n".join(parts)


def strip_xml_output_body(text: str) -> str:
    """Strip `<output>...</output>` / `<result>...</result>` body so stdout literals don't spoof envelope status tags."""
    if "<output>" not in text and "<result>" not in text:
        return text
    return re.sub(r"<(output|result)>.*?</\1>", "", text, flags=re.I | re.S)


def _parse_task_notif(raw_n: str) -> tuple[str, bool] | None:
    env = strip_xml_output_body(raw_n)
    m_tid = re.search(r"<task-id>\s*([^<\s]+)\s*</task-id>", env)
    if not m_tid:
        return None
    m_st = re.search(r"<status>\s*([^<\s]+)\s*</status>", env, re.I)
    m_ec = re.search(r"<exit[-_]code>\s*(-?\d+)\s*</exit[-_]code>", env, re.I)
    st_val = m_st.group(1).lower() if m_st else ""
    ec_val = int(m_ec.group(1)) if m_ec else None
    explicit_ok = (st_val == "completed" and (ec_val is None or ec_val == 0)) or (not st_val and ec_val == 0)
    is_fail = bool(
        not explicit_ok
        or st_val in ("failed", "error", "killed", "timed_out", "stopped", "cancelled", "canceled", "aborted")
        or (ec_val is not None and ec_val != 0)
        or POLL_FAIL_XML_RE.search(env)
        or FAILED_OUTPUT_RE.search(env)
    )
    return m_tid.group(1), is_fail


def _iter_task_notifs(raw_s: str):
    for blk in re.split(r"(?=<task-notification>)", raw_s):
        if "<task-notification>" not in blk:
            continue
        parsed_n = _parse_task_notif(blk)
        if parsed_n is not None:
            yield ("bg_done", blk, parsed_n[1], parsed_n[0])


def iter_turn_events(entries: list[dict]) -> Iterator[tuple[str, object, object, str | None]]:
    """Yield unified `(kind, a, b, call_id)` events for Claude Code, Codex, and Antigravity.

    - `("tool", tool_name, tool_input, call_id)`
    - `("result", output_text, is_failed_bool, call_id)`
    - `("text", assistant_text, None, None)`
    """
    pending_agy: list[str] = []
    bg_tool_ids: set[str] = set()
    for row_idx, e in enumerate(entries):
        t = e.get("type")
        if t == "assistant":
            content = (e.get("message") or {}).get("content", [])
            if isinstance(content, list):
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "tool_use":
                        tid = str(b.get("id") or "") or None
                        tinp = b.get("input")
                        if tid and isinstance(tinp, dict) and is_truthy(tinp.get("run_in_background")):
                            bg_tool_ids.add(tid)
                        yield ("tool", str(b.get("name") or ""), tinp, tid)
                    elif bt == "text" and isinstance(b.get("text"), str):
                        yield ("text", b["text"], None, None)
        elif t == "user":
            content = (e.get("message") or {}).get("content", [])
            if isinstance(content, str) and "<task-notification>" in content:
                yield from _iter_task_notifs(content)
            elif isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        txt = result_text(b)
                        tid = str(b.get("tool_use_id") or "") or None
                        is_bg = bool((tid and tid in bg_tool_ids) or (_BG_OUTPUT_RE.search(txt) and not _BG_EXIT0_RE.search(txt)))
                        chk_txt = strip_xml_output_body(txt) if "<retrieval_status>" in txt else txt
                        failed = bool(b.get("is_error") or is_bg or FAILED_OUTPUT_RE.search(chk_txt))
                        yield ("result", txt, failed, tid)
                    elif isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) and "<task-notification>" in b["text"]:
                        yield from _iter_task_notifs(b["text"])
        elif t == "attachment":
            att = e.get("attachment")
            if isinstance(att, dict) and att.get("type") == "queued_command" and att.get("commandMode") == "task-notification":
                raw_att = att.get("prompt") if isinstance(att.get("prompt"), str) else att.get("content")
                if isinstance(raw_att, str) and "<task-notification>" in raw_att:
                    yield from _iter_task_notifs(raw_att)
        elif t == "SYSTEM_MESSAGE" or (t == "USER_INPUT" and str(e.get("source") or "") != "USER_EXPLICIT"):
            raw_s = e.get("content") if isinstance(e.get("content"), str) else result_text(e)
            if raw_s and "finished with result:" in raw_s and (t == "SYSTEM_MESSAGE" or "<SYSTEM_MESSAGE>" in raw_s):
                for blk in re.split(r'(?=Task id "[^"\s]+" finished with result:)', raw_s):
                    m_agy = re.search(r'Task id "([^"\s]+)" finished with result:', blk)
                    if not m_agy:
                        continue
                    m_ec = re.search(r"(?:^|\n)\s*(?:Command|Process) exited with code\s+(-?\d+)\b", blk, re.I)
                    ec_val = int(m_ec.group(1)) if m_ec else None
                    is_fail = bool(ec_val is None or ec_val != 0)
                    yield ("bg_done", blk, is_fail, m_agy.group(1))
        elif t == "PLANNER_RESPONSE":
            if isinstance(e.get("content"), str) and e["content"]:
                yield ("text", e["content"], None, None)
            for tc_idx, tc in enumerate(e.get("tool_calls") or []):
                if isinstance(tc, dict):
                    cid = str(tc.get("id") or tc.get("call_id") or f"agy:{row_idx}:{tc_idx}")
                    pending_agy.append(cid)
                    yield ("tool", str(tc.get("name") or ""), tc.get("args"), cid)
        elif t in ("TOOL_RESULT", "TOOL_RESPONSE", "tool_result", "GENERIC"):
            res_obj = e.get("toolResult") if isinstance(e.get("toolResult"), dict) else e
            cid = str(e.get("tool_call_id") or e.get("call_id") or e.get("id") or res_obj.get("tool_call_id") or res_obj.get("call_id") or "")
            if cid:
                if cid in pending_agy:
                    pending_agy.remove(cid)
            elif pending_agy:
                cid = pending_agy.pop(0)
            txt = result_text(res_obj)
            ec = res_obj.get("exit_code")
            if ec is None:
                ec = e.get("exit_code")
            st_u = str(res_obj.get("status") or e.get("status") or "").upper()
            if st_u == "RUNNING" and not _BG_OUTPUT_RE.search(txt):
                txt = f"Tool is running as a background task with task id: {cid or 'bg'}\n{txt}"
            failed = bool(
                e.get("is_error")
                or res_obj.get("is_error")
                or e.get("error")
                or res_obj.get("error")
                or st_u in ("ERROR", "FAILED", "RUNNING", "KILLED", "CANCELLED", "CANCELED", "TIMED_OUT", "ABORTED")
                or (isinstance(ec, int) and ec != 0)
                or FAILED_OUTPUT_RE.search(txt)
            )
            yield ("result", txt, failed, cid or None)
        elif t == "response_item":
            p = e.get("payload")
            if not isinstance(p, dict):
                continue
            pt = p.get("type")
            if pt in ("function_call", "custom_tool_call"):
                raw_args = p.get("arguments") if pt == "function_call" else p.get("input")
                yield ("tool", str(p.get("name") or ""), parse_args(raw_args), str(p.get("call_id") or "") or None)
            elif pt in ("function_call_output", "custom_tool_call_output"):
                txt = result_text(p)
                is_bg = bool(_BG_OUTPUT_RE.search(txt) and not _BG_EXIT0_RE.search(txt))
                failed = bool(is_bg or FAILED_OUTPUT_RE.search(txt))
                yield ("result", txt, failed, str(p.get("call_id") or "") or None)
            elif pt == "message" and p.get("role") == "assistant":
                parts = p.get("content") or []
                if isinstance(parts, list):
                    txt = "".join(str(c.get("text") or "") for c in parts if isinstance(c, dict) and c.get("type") in ("output_text", "text"))
                    if txt:
                        yield ("text", txt, None, None)
