#!/usr/bin/env python3
"""Layer 1 minimal Git ground-truth & version-digest helpers for ai-toolkit hooks.

Imports ONLY stdlib + `_harness_common` (Python 3.9+).
Zero whole-session Git archaeology: provides only fast O(1) current-turn primitives:
  - `read_git_head_fast` & `compute_core_digest` (shared with `install.sh`)
  - `git_top_and_prefix` (monorepo sub-package path normalization)
  - `git_dirty_paths` & `git_code_state` (turn-scoped post-verify dirty-code detection)
  - `git_head_diff_code_paths` (turn-scoped post-verify commit detection)
  - `git_file_exists_in_head` & `emergency_active` (committed `.harness/emergency/*.md`)
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from _harness_common import (
    DEC_LINE_RE,
    EMERGENCY_MAX_TTL_SECONDS,
    EPHEMERAL_CACHE_DIRS,
    file_sha256,
    find_git_worktree_root,
    is_verifiable_code_path,
    norm_rel,
    safe_is_dir,
    safe_is_file,
    safe_read_text,
    safe_resolve,
)

_CORE_DIGEST_FILES = (
    "install.sh",
    "toolkit/rules/core.md",
    "toolkit/engineering/skills/spec/scripts/spec_check.py",
    "toolkit/engineering/skills/spec/scripts/check_indexes.py",
    "toolkit/hooks/_harness_common.py",
    "toolkit/hooks/_harness_git.py",
    "toolkit/hooks/_harness_shell.py",
    "toolkit/hooks/guard-check/guard_check.py",
    "toolkit/hooks/claim-check/claim_check.py",
)


def resolve_git_dir(git_root: Path) -> Path | None:
    entry = git_root / ".git"
    if safe_is_file(entry):
        txt = safe_read_text(entry).strip()
        if txt.startswith("gitdir:"):
            gd = Path(txt.split(":", 1)[1].strip())
            entry = gd if gd.is_absolute() else (git_root / gd)
    return entry if safe_is_dir(entry) else None


def _is_reftable(gdir: Path) -> bool:
    if safe_is_dir(gdir / "reftable"):
        return True
    cd = safe_read_text(gdir / "commondir").strip()
    if cd:
        cdp = Path(cd)
        if not cdp.is_absolute():
            cdp = gdir / cdp
        if safe_is_dir(cdp / "reftable"):
            return True
    return False


def read_git_head_fast(repo_dir: Path) -> str:
    """Read HEAD SHA directly from `.git/` without spawning a subprocess (reftable falls back to `git rev-parse`)."""
    git_root = find_git_worktree_root(repo_dir)
    if git_root is None:
        return ""
    gdir = resolve_git_dir(git_root)
    if gdir is None:
        return ""
    head = safe_read_text(gdir / "HEAD").strip()
    if not head:
        return ""
    if not head.startswith("ref:"):
        return head
    ref_name = head.split(":", 1)[1].strip()
    search_dirs = [gdir]
    cd = safe_read_text(gdir / "commondir").strip()
    if cd:
        cdp = Path(cd)
        if not cdp.is_absolute():
            cdp = gdir / cdp
        if safe_is_dir(cdp) and cdp != gdir:
            search_dirs.append(cdp)
    for base in search_dirs:
        rf = base / ref_name
        if safe_is_file(rf):
            return safe_read_text(rf).strip()
    for base in search_dirs:
        packed = base / "packed-refs"
        if safe_is_file(packed):
            for ln in safe_read_text(packed).splitlines():
                if ln and not ln.startswith(("#", "^")):
                    parts = ln.split()
                    if len(parts) >= 2 and parts[1] == ref_name:
                        return parts[0]
    if _is_reftable(gdir):
        try:
            r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=git_root, capture_output=True, text=True, check=False, timeout=2)
            return r.stdout.strip() if r.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""
    return ""


def git_ref_exists(repo_dir: Path, ref: str) -> bool:
    """Return True if a pseudoref like `REVERT_HEAD` exists (0 subprocesses on `files`; `reftable` queries git)."""
    git_root = find_git_worktree_root(repo_dir)
    if git_root is None:
        return False
    gdir = resolve_git_dir(git_root)
    if gdir is None:
        return False
    if safe_is_file(gdir / ref):
        return True
    if _is_reftable(gdir):
        try:
            r = subprocess.run(
                ["git", "rev-parse", "--verify", "-q", ref],
                cwd=git_root, capture_output=True, check=False, timeout=2,
            )
            return r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    return False


def compute_core_digest(repo_dir: Path) -> str:
    """Compute stable 16-hex digest over core toolkit files (shared by `install.sh` & `guard_check`)."""
    h = hashlib.sha256()
    for rel in _CORE_DIGEST_FILES:
        p = repo_dir / rel
        h.update(rel.encode("utf-8"))
        h.update(b"\x00")
        if safe_is_file(p):
            try:
                h.update(p.read_bytes())
            except OSError:
                pass
        h.update(b"\x00")
    return h.hexdigest()[:16]


def git_top_and_prefix(repo_root: Path) -> tuple[Path, str]:
    """Return `(git_toplevel, prefix_slash)` for monorepo sub-packages (`''` at repo root)."""
    git_root = find_git_worktree_root(repo_root)
    if git_root is None:
        return repo_root, ""
    gt = safe_resolve(git_root) or git_root
    rr = safe_resolve(repo_root) or repo_root
    try:
        rel = rr.relative_to(gt).as_posix()
    except ValueError:
        return gt, ""
    if not rel or rel == ".":
        return gt, ""
    return gt, rel.rstrip("/") + "/"


def git_dirty_paths(repo_root: Path) -> set[str] | None:
    """Return working-tree dirty paths relative to `repo_root` via ONE `git status --porcelain -z` call."""
    git_top, prefix_slash = git_top_and_prefix(repo_root)
    if find_git_worktree_root(repo_root) is None:
        return None
    cmd = ["git", "-c", "core.quotepath=false", "status", "--porcelain", "-z", "--untracked-files=normal"]
    if prefix_slash:
        cmd.extend(["--", prefix_slash.rstrip("/")])
    try:
        r = subprocess.run(cmd, cwd=git_top, capture_output=True, check=False, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    tokens = r.stdout.decode("utf-8", errors="replace").split("\x00")
    out: set[str] = set()
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        i += 1
        if len(tok) < 4:
            continue
        xy, raw_p = tok[:2], tok[3:]
        paths_raw = [raw_p]
        if ("R" in xy or "C" in xy) and i < n:
            paths_raw.append(tokens[i])
            i += 1
        for rp in paths_raw:
            if prefix_slash:
                if not rp.startswith(prefix_slash):
                    continue
                rel = rp[len(prefix_slash):]
            else:
                rel = rp
            if rel.endswith("/"):
                # Bounded expansion of untracked dirs (fast even if a dir has 2,500 PNGs!)
                sub = repo_root / rel.rstrip("/")
                top_skip = EPHEMERAL_CACHE_DIRS | frozenset({"dist", "out", "coverage", "playwright-report", "test-results"})
                if safe_is_dir(sub) and sub.name not in EPHEMERAL_CACHE_DIRS and not (rel.count("/") == 1 and sub.name.lower() in top_skip):
                    added = 0
                    for root_s, dirs, fnames in os.walk(sub):
                        dirs[:] = [d for d in sorted(dirs) if d != ".git" and d not in EPHEMERAL_CACHE_DIRS]
                        for fn in sorted(fnames):
                            cand_rel = norm_rel(str((Path(root_s) / fn).relative_to(repo_root)))
                            if is_verifiable_code_path(cand_rel) or cand_rel.endswith(("spec.md", "proposal.md")):
                                out.add(cand_rel)
                                added += 1
                                if added >= 200:
                                    break
                        if added >= 200:
                            break
                continue
            nr = norm_rel(rel)
            if nr:
                out.add(nr)
    return out


def git_code_state(repo_root: Path) -> tuple[str, dict[str, str]]:
    """Return `(head_sha, {dirty_code_rel: sha256_or_DELETED})` for verifiable code files only."""
    head = read_git_head_fast(repo_root)
    dirty = git_dirty_paths(repo_root)
    if dirty is None:
        return head, {}
    hashes: dict[str, str] = {}
    for rel in sorted(dirty):
        if not is_verifiable_code_path(rel):
            continue
        p = repo_root / rel
        hashes[rel] = file_sha256(p) if safe_is_file(p) else "__DELETED__"
    return head, hashes


def git_head_diff_code_paths(repo_root: Path, old_head: str, new_head: str) -> set[str]:
    """Return verifiable code files that differ between `old_head` and `new_head` (ONE git call)."""
    if not old_head or not new_head or old_head == new_head:
        return set()
    git_top, prefix_slash = git_top_and_prefix(repo_root)
    cmd = ["git", "-c", "core.quotepath=false", "diff", "--name-only", "-z", old_head, new_head]
    if prefix_slash:
        cmd.extend(["--", prefix_slash.rstrip("/")])
    try:
        r = subprocess.run(cmd, cwd=git_top, capture_output=True, check=False, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return set()
    if r.returncode != 0:
        return set()
    out: set[str] = set()
    for raw in r.stdout.decode("utf-8", errors="replace").split("\x00"):
        if not raw:
            continue
        if prefix_slash:
            if not raw.startswith(prefix_slash):
                continue
            rel = raw[len(prefix_slash):]
        else:
            rel = raw
        nr = norm_rel(rel)
        if nr and is_verifiable_code_path(nr):
            out.add(nr)
    return out


def git_file_exists_in_head(repo_root: Path, rel: str) -> bool:
    git_top, prefix_slash = git_top_and_prefix(repo_root)
    if find_git_worktree_root(repo_root) is None:
        return False
    try:
        r = subprocess.run(
            ["git", "cat-file", "-e", f"HEAD:{prefix_slash}{norm_rel(rel)}"],
            cwd=git_top, capture_output=True, check=False, timeout=2,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def git_path_touched_since(repo_root: Path, old_head: str, rel: str) -> bool:
    """True if any commit in `old_head..HEAD` modified `rel`."""
    if not old_head or find_git_worktree_root(repo_root) is None:
        return False
    git_top, prefix_slash = git_top_and_prefix(repo_root)
    try:
        r = subprocess.run(
            ["git", "rev-list", "-n", "1", f"{old_head}..HEAD", "--", f"{prefix_slash}{norm_rel(rel)}"],
            cwd=git_top, capture_output=True, text=True, check=False, timeout=2,
        )
        return r.returncode == 0 and bool(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def git_show_text(repo_root: Path, ref: str, rel: str) -> str | None:
    """Read UTF-8 text of `<ref>:<rel>` from Git, or None if absent/unreadable."""
    git_top, prefix_slash = git_top_and_prefix(repo_root)
    if find_git_worktree_root(repo_root) is None:
        return None
    try:
        r = subprocess.run(
            ["git", "show", f"{ref}:{prefix_slash}{norm_rel(rel)}"],
            cwd=git_top, capture_output=True, text=True, check=False, timeout=2,
        )
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _checked_decs_in_text(txt: str) -> set[str]:
    out: set[str] = set()
    in_fence = False
    for ln in txt.splitlines():
        if re.match(r"^\s*(?:```|~~~)", ln):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = DEC_LINE_RE.match(ln)
        if m and m.group(1).strip() in ("x", "X"):
            out.add(m.group(2))
    return out


def proposal_approved_by_prior_git_commit(
    repo_root: Path,
    rel: str,
    added_decs: set[str],
    *,
    turn_committed_proposals: set[str] | None = None,
) -> bool:
    """True when `added_decs` in `rel` came from an existing branch/merge commit rather than a same-turn edit/commit."""
    if not added_decs or find_git_worktree_root(repo_root) is None:
        return False
    disk_txt = safe_read_text(repo_root / rel)
    if not disk_txt:
        return False
    blocked_props = turn_committed_proposals or set()
    # 1. `git switch` / `git merge --ff-only`: file matches HEAD and this proposal was not committed in this turn
    if "*" not in blocked_props and norm_rel(rel) not in blocked_props:
        head_txt = git_show_text(repo_root, "HEAD", rel)
        if head_txt is not None and head_txt == disk_txt and added_decs.issubset(_checked_decs_in_text(head_txt)):
            return True
    # 2. 2-parent merge commit (`HEAD^2`) or in-progress merge (`MERGE_HEAD`): merged branch already had `[x]`
    for merge_ref in ("HEAD^2", "MERGE_HEAD"):
        m_txt = git_show_text(repo_root, merge_ref, rel)
        if m_txt is not None and added_decs.issubset(_checked_decs_in_text(m_txt)):
            return True
    return False


def _ledger_is_active(txt: str, now_ts: float) -> bool:
    if not txt or not re.search(r"^\s*status\s*:\s*['\"]?active['\"]?\s*$", txt, re.I | re.M):
        return False
    m_exp = re.search(r"^\s*expires_at\s*:\s*(.+?)\s*$", txt, re.I | re.M)
    if not m_exp:
        return False
    raw_ts = m_exp.group(1).strip().strip("\"'")
    try:
        dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        exp = dt.timestamp()
        return now_ts < exp <= now_ts + EMERGENCY_MAX_TTL_SECONDS
    except ValueError:
        return False


def emergency_active(repo_root: Path | None, agent_emergencies: set[str] | None = None) -> bool:
    """True when an unexpired, `status: active` `.harness/emergency/*.md` ledger is committed in `HEAD` (AP-0010)."""
    if repo_root is None:
        return False
    em_dir = repo_root / ".harness" / "emergency"
    if not safe_is_dir(em_dir):
        return False
    blocked = agent_emergencies or set()
    has_git = find_git_worktree_root(repo_root) is not None
    now_ts = datetime.now(timezone.utc).timestamp()
    for f in sorted(em_dir.glob("*.md")):
        if not safe_is_file(f):
            continue
        rel = norm_rel(f".harness/emergency/{f.name}")
        if rel in blocked:
            continue
        disk_txt = safe_read_text(f)
        if not _ledger_is_active(disk_txt, now_ts):
            continue
        if has_git:
            head_txt = git_show_text(repo_root, "HEAD", rel)
            if head_txt is None or not _ledger_is_active(head_txt, now_ts):
                continue
        return True
    return False
