#!/usr/bin/env python3
"""Git helpers for the ai-toolkit hooks and `install.sh` (stdlib only, Python 3.9+)."""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from _harness_common import (
    find_git_worktree_root,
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




def text_before(repo_root: Path, rel: str, timestamp: str) -> str:
    """Committed text of `rel` as of `timestamp` ('' if it did not exist), so commits made this turn do not count."""
    git_top, _ = git_top_and_prefix(repo_root)
    if find_git_worktree_root(repo_root) is None:
        return ""
    ref = "HEAD"
    if timestamp:
        try:
            r = subprocess.run(
                ["git", "rev-list", "-n", "1", f"--before={timestamp}", "HEAD"],
                cwd=git_top, capture_output=True, text=True, check=False, timeout=2,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        ref = r.stdout.strip()
    return (git_show_text(repo_root, ref, rel) or "") if ref else ""
