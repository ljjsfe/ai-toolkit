#!/usr/bin/env python3
"""Shared core for the ai-toolkit hooks (stdlib only, Python 3.9+).

Tool names and path classifiers, repo and managed-root discovery, the `spec_check.py` bridge, and one
transcript iterator for the three hosts (Claude Code, Codex, Antigravity).
"""
from __future__ import annotations

import errno
import importlib.util
import json
import os
import posixpath
import re
import sys
import unicodedata
from pathlib import Path
from typing import Iterator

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
# `- [x] [DEC-01] …`: the decision's own line, not a task line that cites it.
DEC_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d{1,3}[.)])\s*\[([ xX])\]\s*[*`]*\[(DEC-[A-Z0-9-]+)\]", re.M)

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
    r"PreToolUse:\S+ hook error|The user doesn't want to proceed with this tool use|Permission to use \S+ has been denied|"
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

DOC_SUFFIXES = (".md", ".mdx", ".rst", ".adoc", ".diff", ".patch", ".log", ".out", ".err", ".csv", ".tsv", ".stamp")
CONFIG_TXT_BASENAMES = frozenset({"cmakelists.txt", "robots.txt", "humans.txt", "security.txt", "llms.txt"})
LOCKFILE_BASENAMES = frozenset({
    "cargo.lock", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
    "bun.lock", "bun.lockb", "uv.lock", "poetry.lock", "pipfile.lock",
    "gemfile.lock", "go.sum", "go.work.sum", "composer.lock", "flake.lock",
    "mix.lock", "pubspec.lock", "podfile.lock", "package.resolved",
    "packages.lock.json", "gradle.lockfile", "npm-shrinkwrap.json", ".terraform.lock.hcl",
})
EPHEMERAL_CACHE_DIRS = frozenset({
    ".pytest_cache", "__pycache__", ".mypy_cache", ".ruff_cache", ".tox", ".nox",
    ".venv", "venv", "node_modules", ".cache", ".nyc_output",
    ".next", ".nuxt", ".svelte-kit", ".parcel-cache", ".turbo",
    "htmlcov", ".eggs",
})
BUILD_ARTIFACT_DIRS = frozenset({"build", "dist", "out", "target", "coverage", "playwright-report", "test-results"})
_MONOREPO_ROOT_PARENTS = frozenset({"packages", "apps", "services", "modules", "libs"})
UNTRACKED_NOISE_SUFFIXES = (
    ".sqlite", ".sqlite3", ".db", ".db-wal", ".db-shm",
    ".pyc", ".pyo", ".class", ".o", ".obj", ".so", ".dylib", ".dll",
    ".whl", ".egg", ".lcov", ".gcda", ".gcno", ".profraw", ".profdata",
    ".tsbuildinfo", ".tmp", ".bak", ".orig", ".swp", ".snap", ".snapshot",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf",
)


TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024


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


def is_verifiable_code_path(rel: str) -> bool:
    """True for any code/test/config file whose edit requires verification before claiming tests pass."""
    r = norm_rel(rel)
    if not r or r == ".":
        return False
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


# ---- `[DEC-NN]` helper ---------------------------------------------------------------------

def checked_decisions(proposal_text: str) -> set[str]:
    """IDs of ticked `- [x] ... [DEC-NN]` lines outside code fences."""
    out: set[str] = set()
    in_fence = False
    for ln in proposal_text.splitlines():
        if re.match(r"^\s*(?:```|~~~)", ln):
            in_fence = not in_fence
        m = None if in_fence else DEC_LINE_RE.match(ln)
        if m and m.group(1) in "xX":
            out.add(m.group(2))
    return out


# ---- 3-Host protocol & unified transcript parsing ------------------------------------------

def is_antigravity(payload: dict) -> bool:
    return any(k in payload for k in ("hookEventName", "transcriptPath", "terminationReason", "executionNum", "toolCall"))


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


def edited_paths(name: str, args: object) -> list[str]:
    """Paths a structured edit tool call writes (absolute, or relative to the call's own cwd)."""
    parsed = parse_args(args)
    if name == "apply_patch":
        text = parsed if isinstance(parsed, str) else ""
        if isinstance(parsed, dict):
            text = str(parsed.get("input") or parsed.get("patch") or parsed.get("command") or "")
        return [m[2] for m in PATCH_FILE_RE.findall(text)]
    if not isinstance(parsed, dict):
        return []
    if is_mcp_apply_edits(name):
        edits = parsed.get("edits")
        if is_truthy(parsed.get("dryRun")) or not isinstance(edits, list):
            return []
        return [str(e["path"]) for e in edits if isinstance(e, dict) and e.get("path")]
    # Antigravity saves its plan and walkthrough artifacts through edit tools; those are not workspace files.
    if name not in EDIT_TOOLS or parsed.get("ArtifactMetadata"):
        return []
    for key in ("file_path", "path", "Path", "TargetFile", "target_file", "notebook_path", "AbsolutePath"):
        if isinstance(parsed.get(key), str) and parsed[key].strip():
            return [parsed[key].strip()]
    return []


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
