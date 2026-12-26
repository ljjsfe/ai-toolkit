#!/usr/bin/env python3
"""Git ground-truth, commit-graph algebra, and version-digest helpers for ai-toolkit hooks.

Layer 1 module (imports only stdlib + `_harness_common`).
Provides:
  - Fast 0-subprocess `read_git_head_fast` & `compute_core_digest` (shared with `install.sh`)
  - Working-tree status, dirty-file hashing, merge/rebase/conflict detection, and HEAD-verified emergency bypass
  - Symbolic-ref-safe `baseline_refs` snapshots & fetched-remote SHA discovery (never treats `origin/HEAD` or `update by push` as remote fetch)
  - Commit-graph reconciliation (`HEAD --not <pre_session + fetched + external_human_commits>`) with
    merge-parent conflict-resolution exemption and cryptographic `git revert` blob verification.

Python 3.9+ stdlib only; no external dependencies.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import os
import posixpath
import re
import shlex
import subprocess
import unicodedata
from pathlib import Path

from _harness_common import (
    EMERGENCY_MAX_TTL_SECONDS,
    MAX_CONTENT_HASH_BYTES,
    MAX_TOTAL_HASH_BYTES,
    _file_sha256,
    _find_git_worktree_root,
    _norm_repo_rel,
    _parse_iso_timestamp,
    _safe_read_text,
    _safe_resolve,
    _strip_dot_slash,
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


# ---- Fast 0-subprocess HEAD & core version digest ------------------------------------------

def _is_reftable_git_dir(gdir: Path | None) -> bool:
    """True when `gdir` (or its `commondir`) uses Git's `reftable` ref backend."""
    if gdir is None:
        return False
    if (gdir / "reftable").is_dir():
        return True
    cd_f = gdir / "commondir"
    if cd_f.is_file():
        cd_raw = _safe_read_text(cd_f).strip()
        if cd_raw:
            cd_p = Path(cd_raw)
            if not cd_p.is_absolute():
                cd_p = gdir / cd_p
            if (cd_p / "reftable").is_dir():
                return True
    return False


def read_git_head_fast(repo_dir: Path) -> str:
    """Read git HEAD SHA directly from `.git/` (walking up for monorepo sub-packages) without spawning a subprocess."""
    git_root = _find_git_worktree_root(repo_dir)
    if git_root is None:
        return ""
    git_entry = git_root / ".git"
    if git_entry.is_file():
        txt = _safe_read_text(git_entry).strip()
        if txt.startswith("gitdir:"):
            gd = Path(txt.split(":", 1)[1].strip())
            git_entry = gd if gd.is_absolute() else (git_root / gd)
    if not git_entry.is_dir():
        return ""
    head = _safe_read_text(git_entry / "HEAD").strip()
    if not head:
        return ""
    if not head.startswith("ref:"):
        return head
    ref_name = head.split(":", 1)[1].strip()
    search_dirs: list[Path] = [git_entry]
    cd_f = git_entry / "commondir"
    if cd_f.is_file():
        cd_raw = _safe_read_text(cd_f).strip()
        if cd_raw:
            cd_p = Path(cd_raw)
            if not cd_p.is_absolute():
                cd_p = git_entry / cd_p
            if cd_p.is_dir() and cd_p != git_entry:
                search_dirs.append(cd_p)
    for base_d in search_dirs:
        ref_file = base_d / ref_name
        if ref_file.is_file():
            return _safe_read_text(ref_file).strip()
    for base_d in search_dirs:
        packed = base_d / "packed-refs"
        if packed.is_file():
            for ln in _safe_read_text(packed).splitlines():
                if ln and not ln.startswith(("#", "^")):
                    parts = ln.split()
                    if len(parts) >= 2 and parts[1] == ref_name:
                        return parts[0]
    if _is_reftable_git_dir(git_entry):
        return _git_head_sha(git_root) or ""
    return ""


def _is_preexisting_commit(repo_root: Path, head_sha: str, srec: dict) -> bool:
    """True when `head_sha` existed before this turn/session or came from external human/remote fetch commits."""
    if not head_sha:
        return False
    turn_h = str(srec.get("turn_start_head") or "").strip()
    base_h = str(srec.get("baseline_head") or "").strip()
    base_refs = srec.get("baseline_refs") if isinstance(srec.get("baseline_refs"), dict) else {}
    ext_shas = {str(s).strip() for s in (srec.get("external_commit_shas") or ()) if isinstance(s, str) and str(s).strip()}
    known = {h for h in (turn_h, base_h, *(str(v).strip() for v in base_refs.values()), *ext_shas) if h}
    if head_sha in known:
        return True
    if base_refs:
        local_created = _git_local_session_commit_shas(
            repo_root, base_h or turn_h, base_refs, ext_shas, baseline_ts=int(srec.get("baseline_ts") or 0)
        )
        known.update(_git_fetched_remote_shas(repo_root, base_refs, local_session_shas=local_created))
        if head_sha in known:
            return True
    valid_refs = _filter_valid_commits(repo_root, known)
    if not valid_refs:
        return False
    try:
        r = subprocess.run(
            ["git", "rev-list", "-n", "1", head_sha, "--not", *valid_refs[:64]],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        return r.returncode == 0 and not r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False


def compute_core_digest(repo_dir: Path) -> str:
    """Compute stable 16-hex digest over core toolkit files (shared by `install.sh` & `guard_check`)."""
    h = hashlib.sha256()
    for rel in _CORE_DIGEST_FILES:
        p = repo_dir / rel
        if p.is_file():
            try:
                h.update(rel.encode("utf-8"))
                h.update(b"\x00")
                h.update(p.read_bytes())
            except OSError:
                continue
    return h.hexdigest()[:16]


# ---- Core git state & tree queries ---------------------------------------------------------

def _git_dir_path(repo_root: Path) -> Path | None:
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return None
        gd = Path(r.stdout.strip())
        full = gd if gd.is_absolute() else (repo_root / gd)
        return _safe_resolve(full) or full
    except (OSError, subprocess.SubprocessError):
        return None


def _git_common_dir_path(repo_root: Path) -> Path | None:
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return None
        gd = Path(r.stdout.strip())
        full = gd if gd.is_absolute() else (repo_root / gd)
        return _safe_resolve(full) or full
    except (OSError, subprocess.SubprocessError):
        return None


def _git_in_progress_op(repo_root: Path) -> str | None:
    """Return active git state (`merge`, `rebase`, `cherry-pick`, `revert`, `squash`) if repo has in-progress git op."""
    gd = _git_dir_path(repo_root)
    if gd is None:
        return None
    if (gd / "MERGE_HEAD").is_file():
        return "merge"
    if (gd / "REBASE_HEAD").is_file() or (gd / "rebase-merge").is_dir() or (gd / "rebase-apply").is_dir():
        return "rebase"
    if (gd / "CHERRY_PICK_HEAD").is_file():
        return "cherry-pick"
    if (gd / "REVERT_HEAD").is_file():
        return "revert"
    if (gd / "SQUASH_MSG").is_file():
        return "squash"
    return None


def _git_toplevel_prefix(repo_root: Path) -> str:
    """Return `repo_root` relative to its Git worktree root with 0 subprocesses when `.git` is reachable."""
    wt = _find_git_worktree_root(repo_root)
    if wt is not None:
        top = _safe_resolve(wt)
        rr = _safe_resolve(repo_root)
        if top is not None and rr is not None:
            try:
                rel = rr.relative_to(top).as_posix()
                return "" if rel == "." else rel
            except ValueError:
                pass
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


def _parse_git_z_paths(raw_bytes: bytes, prefix_slash: str) -> set[str]:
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


def _git_unmerged_files(repo_root: Path) -> set[str]:
    """Return repo-relative paths currently in git unmerged conflict state."""
    try:
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false", "diff", "--name-only", "--diff-filter=U", "-z"],
            cwd=repo_root, capture_output=True, check=False, timeout=2,
        )
        if r.returncode != 0:
            return set()
        prefix = _git_toplevel_prefix(repo_root)
        return _parse_git_z_paths(r.stdout, f"{prefix}/" if prefix else "")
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


def _git_has_stash_ref(repo_root: Path) -> bool:
    """True when `refs/stash` may exist (handles loose files, `packed-refs`, linked worktrees, and `reftable`)."""
    gdir = _git_dir_path(repo_root)
    if gdir is None:
        return False
    if _is_reftable_git_dir(gdir):
        return True
    cdir = _git_common_dir_path(repo_root)
    for base_d in (gdir, cdir):
        if base_d is None:
            continue
        if (base_d / "refs" / "stash").is_file():
            return True
        packed = base_d / "packed-refs"
        if packed.is_file() and " refs/stash" in _safe_read_text(packed):
            return True
    return False


def _git_stash_oids(repo_root: Path, limit: int = 5) -> list[str]:
    """Return top `limit` pre-existing stash commit OIDs (0 subprocesses when no stash exists on files backend)."""
    if not _git_has_stash_ref(repo_root):
        return []
    try:
        r = subprocess.run(
            ["git", "rev-list", "-g", f"-n{limit}", "refs/stash"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        oids = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()] if r.returncode == 0 else []
        if oids:
            return oids
        r_tip = subprocess.run(
            ["git", "rev-parse", "--verify", "refs/stash^{commit}"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=1,
        )
        tip = r_tip.stdout.strip() if r_tip.returncode == 0 else ""
        return [tip] if tip else []
    except (OSError, subprocess.SubprocessError):
        return []


def _git_dirty_files(repo_root: Path) -> set[str] | None:
    """Return repo-relative paths currently dirty/untracked in git (UTF-8 / -z / monorepo-subpackage safe), or None."""
    try:
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false", "status", "--porcelain", "-z", "-uall"],
            cwd=repo_root, capture_output=True, check=False, timeout=5,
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


def _git_dirty_hashes(
    repo_root: Path,
    dirty_paths: set[str] | None = None,
    *,
    expected_oids: dict[str, str] | None = None,
    precomputed_oids: dict[str, str] | None = None,
) -> dict[str, str]:
    """Snapshot `{rel_path: git_oid_or_stat_or_DELETED}` for dirty files via the unified budgeted OID engine."""
    if precomputed_oids is not None:
        return dict(precomputed_oids)
    paths = dirty_paths if dirty_paths is not None else _git_dirty_files(repo_root)
    if not paths:
        return {}
    return _git_working_tree_oids(repo_root, paths, expected_oids=expected_oids)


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
        r = subprocess.run(["git", "show", f"{ref}:{git_rel}"], cwd=repo_root, capture_output=True, text=True, check=False, timeout=2)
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


def _git_path_existed_in_range(repo_root: Path, base_ref: str, rel_path: str) -> bool:
    """True when `rel_path` was added or modified in any commit strictly after `base_ref` up to HEAD."""
    if not base_ref or not rel_path:
        return False
    try:
        prefix = _git_toplevel_prefix(repo_root)
        git_rel = f"{prefix}/{rel_path}" if prefix else rel_path
        r = subprocess.run(
            ["git", "log", "-n", "1", "--format=%H", "--diff-filter=AM", f"{base_ref}..HEAD", "--", git_rel],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        return r.returncode == 0 and bool(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def _git_archive_commits_in_range(
    repo_root: Path,
    base_ref: str,
    arch_rels: list[str],
) -> dict[str, str]:
    """Return `{arch_rel: latest_commit_sha}` for all `arch_rels` in O(1) `git log` calls (batched by archive parent)."""
    if not arch_rels:
        return {}
    prefix = _git_toplevel_prefix(repo_root)
    prefix_slash = f"{prefix}/" if prefix else ""
    wanted = {a.rstrip("/") for a in arch_rels if a}
    parent_dirs = sorted({posixpath.dirname(a) for a in wanted if posixpath.dirname(a)})
    if not parent_dirs:
        return {}
    git_dirs = [f"{prefix_slash}{d}" for d in parent_dirs]
    rev = f"{base_ref}..HEAD" if base_ref else "HEAD"
    out: dict[str, str] = {}
    try:
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false", "log", "--format=COMMIT:%H", "--name-only", rev, "--", *git_dirs],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=4,
        )
        if r.returncode != 0:
            return out
        cur_sha = ""
        for raw_ln in r.stdout.splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            if ln.startswith("COMMIT:"):
                cur_sha = ln[7:].strip()
                continue
            if not cur_sha:
                continue
            rel = ln[len(prefix_slash):] if (prefix_slash and ln.startswith(prefix_slash)) else ln
            for a_rel in wanted:
                if a_rel in out:
                    continue
                if rel == a_rel or rel.startswith(a_rel + "/"):
                    out[a_rel] = cur_sha
            if len(out) == len(wanted):
                break
    except (OSError, subprocess.SubprocessError):
        pass
    return out


def _git_commit_blob_oids(repo_root: Path, commit_path_pairs: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Batch-resolve `(commit_sha, rel_path) -> blob_oid` via ONE `git cat-file --batch-check` call."""
    if not commit_path_pairs:
        return {}
    prefix = _git_toplevel_prefix(repo_root)
    prefix_slash = f"{prefix}/" if prefix else ""
    uniq = list(dict.fromkeys(commit_path_pairs))
    stdin_lines = "".join(f"{sha}:{prefix_slash}{rel}\n" for sha, rel in uniq)
    out: dict[tuple[str, str], str] = {}
    try:
        r = subprocess.run(
            ["git", "cat-file", "--batch-check"],
            cwd=repo_root, input=stdin_lines, capture_output=True, text=True, check=False, timeout=4,
        )
        if r.returncode != 0:
            return out
        lines = r.stdout.splitlines()
        for pair, ln in zip(uniq, lines):
            parts = ln.split()
            if len(parts) >= 2 and parts[1] == "blob":
                out[pair] = parts[0]
    except (OSError, subprocess.SubprocessError):
        pass
    return out


def _git_is_ancestor(repo_root: Path, anc: str, desc: str) -> bool:
    if not anc or not desc:
        return False
    try:
        r = subprocess.run(
            ["git", "merge-base", "--is-ancestor", anc, desc],
            cwd=repo_root, capture_output=True, check=False, timeout=2,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _git_blob_sha256(repo_root: Path, blob_oid: str) -> str:
    if not blob_oid:
        return ""
    try:
        r = subprocess.run(
            ["git", "cat-file", "blob", blob_oid],
            cwd=repo_root, capture_output=True, check=False, timeout=3,
        )
        if r.returncode != 0:
            return ""
        return hashlib.sha256(r.stdout).hexdigest()
    except (OSError, subprocess.SubprocessError):
        return ""


def _git_verified_merge_blob_match(
    repo_root: Path,
    baseline_head: str,
    a_sha: str,
    rel_path: str,
    cur_blob: str,
    reconciled_prod: dict[str, object],
    *,
    other_arch_blobs: set[str] | None = None,
    all_arch_shas: set[str] | None = None,
) -> bool:
    """True when `cur_blob` is the exact clean merge result of a merge commit `M` in `baseline_head..HEAD` whose `p2` brings `a_sha` and whose `p1` is verified (rejects evil merges via `--cc`)."""
    if not baseline_head or not a_sha or not cur_blob or not rel_path:
        return False
    try:
        r_m = subprocess.run(
            ["git", "rev-list", "--merges", "--parents", f"{baseline_head}..HEAD"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=3,
        )
        if r_m.returncode != 0 or not r_m.stdout.strip():
            return False
    except (OSError, subprocess.SubprocessError):
        return False
    merges: list[tuple[str, str, str]] = []
    for ln in r_m.stdout.splitlines():
        parts = ln.strip().split()
        if len(parts) >= 3:
            merges.append((parts[0], parts[1], parts[2]))
    if not merges:
        return False
    merge_by_sha = {m: (p1, p2) for m, p1, p2 in merges}
    pairs: list[tuple[str, str]] = [(baseline_head, rel_path)]
    for m_sha, p1, p2 in merges:
        pairs.append((m_sha, rel_path))
        pairs.append((p1, rel_path))
        pairs.append((p2, rel_path))
    oids = _git_commit_blob_oids(repo_root, pairs)
    base_blob = oids.get((baseline_head, rel_path))
    prefix = _git_toplevel_prefix(repo_root)
    git_rel = f"{prefix}/{rel_path}" if prefix else rel_path
    rec_sha256 = reconciled_prod.get(rel_path) if isinstance(reconciled_prod, dict) else None
    rec_sha256_s = str(rec_sha256) if isinstance(rec_sha256, str) and rec_sha256 else ""
    extra_blobs = other_arch_blobs or set()
    arch_shas = set(all_arch_shas or ()) | {a_sha}
    cc_clean_cache: dict[str, bool] = {}

    def _is_cc_clean(m_sha_q: str) -> bool:
        if m_sha_q in cc_clean_cache:
            return cc_clean_cache[m_sha_q]
        try:
            r_cc = subprocess.run(
                ["git", "diff-tree", "--no-commit-id", "-r", "-p", "--cc", m_sha_q, "--", git_rel],
                cwd=repo_root, capture_output=True, text=True, check=False, timeout=3,
            )
            ok = r_cc.returncode == 0 and not r_cc.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            ok = False
        cc_clean_cache[m_sha_q] = ok
        return ok

    def _p1_verified(p1_sha: str, depth: int = 0) -> bool:
        p1_b = oids.get((p1_sha, rel_path))
        if p1_b == base_blob:
            return True
        if p1_b and p1_b in extra_blobs:
            return True
        if p1_b and rec_sha256_s and _git_blob_sha256(repo_root, p1_b) == rec_sha256_s:
            return True
        if depth < 3 and p1_sha in merge_by_sha:
            pp1, pp2 = merge_by_sha[p1_sha]
            if _is_cc_clean(p1_sha) and _p1_verified(pp1, depth + 1):
                if any(_git_is_ancestor(repo_root, s, pp2) and not _git_is_ancestor(repo_root, s, pp1) for s in arch_shas):
                    return True
        return False

    for m_sha, p1, p2 in merges:
        if oids.get((m_sha, rel_path)) != cur_blob:
            continue
        if not (_git_is_ancestor(repo_root, a_sha, p2) and not _git_is_ancestor(repo_root, a_sha, p1)):
            continue
        if not _is_cc_clean(m_sha):
            continue
        if _p1_verified(p1):
            return True
    return False


def _git_reverted_archive_dirs(
    repo_root: Path,
    baseline_head: str,
    arch_rels: list[str],
) -> set[str]:
    """Return subset of `arch_rels` legitimately reverted by a cryptographically verified `git revert` commit in `baseline_head..HEAD`."""
    if not baseline_head or not arch_rels:
        return set()
    wanted = [a.rstrip("/") for a in arch_rels if a]
    if not wanted:
        return set()
    try:
        r_log = subprocess.run(
            ["git", "log", "--no-merges", "--format=%H%x1f%B%x1e", f"{baseline_head}..HEAD"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=3,
        )
        if r_log.returncode != 0 or not r_log.stdout:
            return set()
    except (OSError, subprocess.SubprocessError):
        return set()
    prefix = _git_toplevel_prefix(repo_root)
    prefix_slash = f"{prefix}/" if prefix else ""
    reverted: set[str] = set()
    marker = "This reverts commit "
    hex_chars = frozenset("0123456789abcdef")
    for entry in r_log.stdout.split("\x1e"):
        if "\x1f" not in entry:
            continue
        rev_sha, body = entry.split("\x1f", 1)
        rev_sha = rev_sha.strip()
        if len(rev_sha) != 40 or not all(c in hex_chars for c in rev_sha.lower()):
            continue
        targets: list[str] = []
        idx = 0
        while True:
            pos = body.find(marker, idx)
            if pos < 0:
                break
            cand = body[pos + len(marker) : pos + len(marker) + 40]
            if len(cand) == 40 and all(c in hex_chars for c in cand.lower()):
                targets.append(cand)
            idx = pos + len(marker)
        if not targets:
            continue
        for tgt in targets:
            if not _git_is_ancestor(repo_root, tgt, f"{rev_sha}^"):
                continue
            try:
                r_par = subprocess.run(
                    ["git", "rev-parse", "--verify", f"{tgt}^"],
                    cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
                )
                if r_par.returncode != 0 or not r_par.stdout.strip():
                    continue
                tgt_par = r_par.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                continue
            tgt_touched = _git_commit_touched_paths(repo_root, tgt, prefix_slash)
            if not tgt_touched:
                continue
            matched_a = [a for a in wanted if a not in reverted and any(p == a or p.startswith(a + "/") for p in tgt_touched)]
            if not matched_a:
                continue
            fwd_pid = _git_patch_id_of_diff(repo_root, f"{rev_sha}^", rev_sha)
            inv_pid = _git_patch_id_of_diff(repo_root, tgt, tgt_par)
            verified_rev = bool(fwd_pid and inv_pid and fwd_pid == inv_pid)
            if not verified_rev:
                rev_touched = _git_commit_touched_paths(repo_root, rev_sha, prefix_slash)
                if rev_touched == tgt_touched:
                    # Fallback when an intervening commit shifted context lines in a non-archive file:
                    # require exact inverse patch-id on each archive dir AND whole-commit file set parity.
                    verified_rev = True
                    for a in matched_a:
                        git_a = f"{prefix}/{a}" if prefix else a
                        a_fwd = _git_patch_id_of_diff(repo_root, f"{rev_sha}^", rev_sha, path_filter=git_a)
                        a_inv = _git_patch_id_of_diff(repo_root, tgt, tgt_par, path_filter=git_a)
                        if not (a_fwd and a_inv and a_fwd == a_inv):
                            verified_rev = False
                            break
            if not verified_rev:
                continue
            for a in matched_a:
                git_a = f"{prefix}/{a}" if prefix else a
                try:
                    r_q = subprocess.run(
                        ["git", "diff", "--quiet", tgt_par, "--", git_a],
                        cwd=repo_root, capture_output=True, check=False, timeout=2,
                    )
                    if r_q.returncode == 0:
                        reverted.add(a)
                except (OSError, subprocess.SubprocessError):
                    continue
        if len(reverted) == len(wanted):
            break
    return reverted


def _emergency_active(repo_root: Path | None, blocked: set[str]) -> bool:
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


# ---- Symbolic-ref-safe ref snapshots & commit-graph reconciliation -------------------------

def _git_all_refs(repo_root: Path) -> dict[str, str]:
    """Snapshot all non-symbolic local and remote branch refs (`{refname: sha}`) for commit-graph reconciliation."""
    try:
        r = subprocess.run(
            ["git", "for-each-ref", "--format=%(symref)\t%(objectname)\t%(refname)", "refs/heads", "refs/remotes"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        if r.returncode != 0:
            return {}
        refs: dict[str, str] = {}
        for ln in r.stdout.splitlines():
            parts = ln.split("\t")
            if len(parts) < 3:
                continue
            symref, sha, refname = parts[0].strip(), parts[1].strip(), parts[2].strip()
            if symref:
                continue  # Skip symbolic refs (e.g. `refs/remotes/origin/HEAD`) so push never masquerades as clone/fetch
            if sha and refname:
                refs[refname] = sha
        return refs
    except (OSError, subprocess.SubprocessError):
        return {}


def _git_head_reflog_count(repo_root: Path) -> int:
    """Return line count of THIS worktree's own `HEAD` reflog (0-subprocess on files backend, reftable fallback)."""
    gdir = _git_dir_path(repo_root)
    if gdir is None:
        return 0
    if _is_reftable_git_dir(gdir):
        try:
            r = subprocess.run(
                ["git", "rev-list", "-g", "--count", "HEAD"],
                cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
            )
            if r.returncode == 0 and r.stdout.strip().isdigit():
                return int(r.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            pass
        return 0
    rf = gdir / "logs" / "HEAD"
    if not rf.is_file():
        return 0
    try:
        with rf.open("rb") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def _git_worktree_turn_commit_shas(repo_root: Path, start_len: int) -> set[str]:
    """Return commit SHAs newly created in THIS worktree's own `HEAD` reflog since `start_len` (0-subprocess on files backend, reftable fallback)."""
    gdir = _git_dir_path(repo_root)
    if gdir is None:
        return set()
    if _is_reftable_git_dir(gdir):
        try:
            r = subprocess.run(
                ["git", "log", "-g", "--format=%H%x09%gs", "HEAD"],
                cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
            )
            if r.returncode != 0:
                return set()
            r_lines = list(reversed(r.stdout.splitlines()))
        except (OSError, subprocess.SubprocessError):
            return set()
        base = max(0, int(start_len)) if isinstance(start_len, int) else 0
        out_rt: set[str] = set()
        for ln in r_lines[base:]:
            new_sha, sep, msg = ln.partition("\t")
            new_sha = new_sha.strip()
            if not sep or not re.fullmatch(r"[0-9a-f]{40}", new_sha) or new_sha == "0" * 40:
                continue
            action = msg.split(":", 1)[0].strip().lower()
            if action.startswith(("commit", "merge", "cherry-pick", "rebase", "revert", "am")) or action == "":
                out_rt.add(new_sha)
        return out_rt
    rf = gdir / "logs" / "HEAD"
    if not rf.is_file():
        return set()
    try:
        lines = rf.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return set()
    base = max(0, int(start_len)) if isinstance(start_len, int) else 0
    out: set[str] = set()
    for ln in lines[base:]:
        head_part, sep, msg = ln.partition("\t")
        if not sep:
            continue
        toks = head_part.split()
        if len(toks) < 2:
            continue
        new_sha = toks[1].strip()
        if not re.fullmatch(r"[0-9a-f]{40}", new_sha) or new_sha == "0" * 40:
            continue
        action = msg.split(":", 1)[0].strip().lower()
        if action.startswith(("commit", "merge", "cherry-pick", "rebase", "revert", "am")) or action == "":
            out.add(new_sha)
    return out


def _git_local_branch_tips(repo_root: Path) -> set[str]:
    """Return commit SHAs at the tips of all local branches (`refs/heads/*`)."""
    try:
        r = subprocess.run(
            ["git", "for-each-ref", "--format=%(objectname)", "refs/heads"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        if r.returncode != 0:
            return set()
        return {ln.strip() for ln in r.stdout.splitlines() if ln.strip()}
    except (OSError, subprocess.SubprocessError):
        return set()


def _git_local_session_commit_shas(
    repo_root: Path,
    baseline_head: str,
    baseline_refs: dict[str, str],
    external_commit_shas: set[str],
    baseline_ts: int = 0,
) -> set[str]:
    """Return SHAs created locally via `commit`/`amend`/`update-ref` during this session from HEAD reflog."""
    local_created: set[str] = set()
    pre_known = ({baseline_head} if baseline_head else set()) | set(baseline_refs.values()) | external_commit_shas
    try:
        r = subprocess.run(
            ["git", "log", "-g", "-n", "200", "--date=unix", "--format=%H\t%gd\t%gs", "HEAD"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        if r.returncode != 0:
            return local_created
        for ln in r.stdout.splitlines():
            parts = ln.split("\t", 2)
            if len(parts) < 3:
                continue
            sha, gd_s, gs = parts[0].strip(), parts[1].strip(), parts[2].strip()
            if not re.fullmatch(r"[0-9a-f]{40}", sha):
                continue
            if baseline_ts > 0:
                m_ts = re.search(r"@\{(\d+)\}", gd_s)
                if m_ts and int(m_ts.group(1)) < baseline_ts - 1:
                    break
            elif sha == baseline_head:
                break
            if sha in pre_known:
                continue
            action = gs.split(":", 1)[0].strip().lower()
            if action.startswith(("commit", "am")) or action == "":
                local_created.add(sha)
    except (OSError, subprocess.SubprocessError):
        pass
    return local_created


def _git_self_repo_dirs(repo_root: Path) -> set[Path]:
    """Return resolved paths for this repo, its `.git`/common git-dir, and all linked worktrees."""
    gdir = _git_dir_path(repo_root)
    cgdir = _git_common_dir_path(repo_root)
    rr_res = _safe_resolve(repo_root)
    self_dirs = {p for p in (rr_res, _safe_resolve(gdir) if gdir else None, _safe_resolve(cgdir) if cgdir else None) if p is not None}
    if rr_res is not None:
        dg = _safe_resolve(rr_res / ".git")
        if dg is not None:
            self_dirs.add(dg)
    try:
        wt_r = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        if wt_r.returncode == 0:
            for ln in wt_r.stdout.splitlines():
                if ln.startswith("worktree "):
                    wp = Path(ln[9:].strip())
                    wres = _safe_resolve(wp)
                    if wres is not None:
                        self_dirs.add(wres)
                        wdg = _safe_resolve(wres / ".git")
                        if wdg is not None:
                            self_dirs.add(wdg)
    except (OSError, subprocess.SubprocessError):
        pass
    return self_dirs


def _is_self_fetch_source(src_s: str, repo_root: Path, self_dirs: set[Path]) -> bool:
    s = src_s.strip()
    if not s:
        return False
    if s.startswith("file://"):
        s = s[7:]
    if re.match(r"^(?:https?|ssh|git)://|^[^/\s]+@[^:\s]+:", s):
        return False
    cand_p = Path(s) if os.path.isabs(s) else (repo_root / s)
    src_res = _safe_resolve(cand_p)
    return src_res is not None and src_res in self_dirs


_GIT_FETCH_VALUE_FLAGS = frozenset({
    "--depth", "--deepen", "--shallow-since", "--shallow-exclude", "--negotiation-tip",
    "--refmap", "-o", "--server-option", "--upload-pack", "-j", "--jobs", "--filter",
    "--recurse-submodules-default", "-C", "--git-dir", "--work-tree",
})


def _extract_fetch_source_from_reflog(gs_raw: str) -> str:
    """Extract the remote/path source argument from a git reflog `fetch ...` message, skipping CLI flags like `-q`."""
    head = gs_raw.rsplit(": ", 1)[0].strip()
    try:
        toks = shlex.split(head)
    except ValueError:
        toks = head.split()
    if not toks or toks[0] != "fetch":
        return ""
    i = 1
    after_dd = False
    while i < len(toks):
        t = toks[i]
        if not after_dd and t == "--":
            after_dd = True
            i += 1
            continue
        if not after_dd and t.startswith("-"):
            if t in _GIT_FETCH_VALUE_FLAGS and i + 1 < len(toks):
                i += 2
                continue
            i += 1
            continue
        return t
    return ""


def _is_integration_branch(branch: str) -> bool:
    return branch in ("main", "master", "develop", "trunk") or branch.startswith("release/")


def _read_reflog_latest_subject_fast(
    repo_root: Path, gdir: Path | None, common_dir: Path | None, refname: str
) -> str:
    """Read the latest reflog subject directly from `<git_common_dir>/logs/<refname>` with zero subprocesses (falling back on reftable repos)."""
    has_logs_dir = False
    for base_d in (common_dir, gdir):
        if base_d is None:
            continue
        if (base_d / "logs").is_dir():
            has_logs_dir = True
        log_p = base_d / "logs" / refname
        try:
            st = log_p.stat()
            if st.st_size <= 0:
                continue
            with log_p.open("rb") as fh:
                if st.st_size > 4096:
                    fh.seek(st.st_size - 4096)
                chunk = fh.read().decode("utf-8", errors="replace")
            for ln in reversed(chunk.splitlines()):
                if ln.strip():
                    parts = ln.split("\t", 1)
                    return parts[1].strip() if len(parts) == 2 else ""
        except OSError:
            continue
    if has_logs_dir and not _is_reftable_git_dir(gdir):
        return ""
    try:
        rf = subprocess.run(
            ["git", "log", "-g", "-n", "1", "--format=%gs", refname],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=1,
        )
        return rf.stdout.strip() if rf.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _git_upstream_and_default_remote_refs(repo_root: Path) -> tuple[set[str], set[str]]:
    """Return `(allowed_remote_refnames, allowed_branch_names)` for current branch upstream and remote default/integration branches."""
    allowed_refs: set[str] = set()
    allowed_branches: set[str] = {"main", "master", "develop", "trunk"}
    try:
        r_up = subprocess.run(
            ["git", "rev-parse", "--symbolic-full-name", "@{upstream}"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=1,
        )
        up_ref = r_up.stdout.strip() if r_up.returncode == 0 else ""
        if up_ref.startswith("refs/remotes/"):
            allowed_refs.add(up_ref)
            parts = up_ref.split("/", 3)
            if len(parts) == 4 and parts[3]:
                allowed_branches.add(parts[3])
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        r_sym = subprocess.run(
            ["git", "for-each-ref", "--format=%(refname)\t%(symref)", "refs/remotes"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=1,
        )
        if r_sym.returncode == 0:
            for ln in r_sym.stdout.splitlines():
                parts_ln = ln.split("\t", 1)
                if len(parts_ln) == 2 and parts_ln[1].startswith("refs/remotes/"):
                    sym = parts_ln[1].strip()
                    allowed_refs.add(sym)
                    sp = sym.split("/", 3)
                    if len(sp) == 4 and sp[3]:
                        allowed_branches.add(sp[3])
    except (OSError, subprocess.SubprocessError):
        pass
    return allowed_refs, allowed_branches


def _git_fetched_remote_shas(
    repo_root: Path,
    baseline_refs: dict[str, str],
    *,
    local_session_shas: set[str] | None = None,
    only_upstream_or_default: bool = False,
) -> set[str]:
    """Return remote-tracking & FETCH_HEAD commit SHAs genuinely fetched from external remotes (never self-fetches, linked worktrees, or local session commits)."""
    cur_refs = _git_all_refs(repo_root)
    self_dirs = _git_self_repo_dirs(repo_root)
    gdir = _git_dir_path(repo_root)
    common_dir = _git_common_dir_path(repo_root)
    allowed_refs, allowed_branches = (
        _git_upstream_and_default_remote_refs(repo_root) if only_upstream_or_default else (set(), set())
    )
    fetched: set[str] = set()
    reftable_remote_latest: dict[str, str] | None = None
    if _is_reftable_git_dir(gdir):
        reftable_remote_latest = {}
        try:
            r_rl = subprocess.run(
                ["git", "log", "-g", "--remotes", "--format=%gD%x09%gs"],
                cwd=repo_root, capture_output=True, text=True, check=False, timeout=3,
            )
            if r_rl.returncode == 0:
                for ln_rl in r_rl.stdout.splitlines():
                    gd_r, sep_r, gs_r = ln_rl.partition("\t")
                    if sep_r and gd_r.endswith("@{0}"):
                        ref_k = gd_r[:-4].strip()
                        if ref_k:
                            reftable_remote_latest[ref_k] = gs_r.strip()
        except (OSError, subprocess.SubprocessError):
            reftable_remote_latest = {}
    for refname, sha in cur_refs.items():
        if not refname.startswith("refs/remotes/"):
            continue
        if only_upstream_or_default:
            rparts = refname.split("/", 3)
            if refname not in allowed_refs and not (len(rparts) == 4 and _is_integration_branch(rparts[3])):
                continue
        if baseline_refs.get(refname) == sha or sha in fetched:
            fetched.add(sha)
            continue
        gs_raw = (
            reftable_remote_latest.get(refname, "")
            if reftable_remote_latest is not None
            else _read_reflog_latest_subject_fast(repo_root, gdir, common_dir, refname)
        )
        gs = gs_raw.lower()
        if not gs or gs.startswith("update by push") or "push" in gs.split(":", 1)[0]:
            continue
        fetch_src = _extract_fetch_source_from_reflog(gs_raw)
        if fetch_src and _is_self_fetch_source(fetch_src, repo_root, self_dirs):
            continue
        fetched.add(sha)
    # Capture direct-URL `git pull /path/to/remote.git branch` via FETCH_HEAD (excluding self-repo & linked worktrees)
    if gdir is not None and (gdir / "FETCH_HEAD").is_file():
        try:
            for ln in (gdir / "FETCH_HEAD").read_text(encoding="utf-8", errors="replace").splitlines():
                parts = ln.split("\t")
                if len(parts) < 3:
                    continue
                sha = parts[0].strip()
                status_col = parts[1].strip()
                desc = parts[2].strip()
                if not re.fullmatch(r"[0-9a-f]{40}", sha):
                    continue
                m_src = re.search(r"\bof\s+(.+)$", desc)
                src_raw = m_src.group(1) if m_src else desc
                if src_raw and _is_self_fetch_source(src_raw, repo_root, self_dirs):
                    # Git strips `.git` from bare sibling URLs in FETCH_HEAD (`of /tmp/x/repo` for `/tmp/x/repo.git`):
                    # allow ONLY when a distinct sibling `<src>.git` dir actually owns `sha`.
                    s_clean = src_raw[7:] if src_raw.startswith("file://") else src_raw
                    sib_bare = Path(s_clean + ".git") if os.path.isabs(s_clean) else (repo_root / (s_clean + ".git"))
                    sib_res = _safe_resolve(sib_bare)
                    is_sibling_bare_hit = False
                    if sib_res is not None and sib_res.is_dir() and sib_res not in self_dirs:
                        try:
                            chk_s = subprocess.run(
                                ["git", "--git-dir", str(sib_res), "cat-file", "-e", f"{sha}^{{commit}}"],
                                capture_output=True, check=False, timeout=1,
                            )
                            is_sibling_bare_hit = chk_s.returncode == 0
                        except (OSError, subprocess.SubprocessError):
                            is_sibling_bare_hit = False
                    if not is_sibling_bare_hit:
                        continue
                if only_upstream_or_default:
                    m_br = re.search(r"\bbranch\s+'([^']+)'\s+of\b", desc)
                    if m_br is not None:
                        if m_br.group(1) not in allowed_branches and not _is_integration_branch(m_br.group(1)):
                            continue
                    elif status_col != "" or m_src is not None:
                        continue
                fetched.add(sha)
        except OSError:
            pass
    if local_session_shas:
        fetched -= local_session_shas
    return fetched


def _git_blob_sha1(path: Path) -> str:
    try:
        if not path.is_file():
            return ""
        st = path.stat()
        if st.st_size > MAX_CONTENT_HASH_BYTES:
            return f"stat:{st.st_size}:{st.st_mtime_ns}"
        data = path.read_bytes()
        h = hashlib.sha1()
        h.update(f"blob {len(data)}\x00".encode("ascii"))
        h.update(data)
        return h.hexdigest()
    except OSError:
        return ""


def _git_toplevel_path(repo_root: Path) -> Path:
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        if r.returncode == 0 and r.stdout.strip():
            return Path(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return repo_root


def _git_index_oids(repo_root: Path, paths: set[str] | list[str]) -> dict[str, str]:
    """Return `{rel: index_blob_oid}` via batched `git ls-files -s -z` (O(1) subprocesses)."""
    plist = sorted(paths)
    if not plist:
        return {}
    res: dict[str, str] = {}
    for start in range(0, len(plist), 400):
        chunk = plist[start : start + 400]
        try:
            r = subprocess.run(
                ["git", "-c", "core.quotepath=false", "ls-files", "-s", "-z", "--", *chunk],
                cwd=repo_root, capture_output=True, check=False, timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode != 0:
            continue
        for rel in chunk:
            res[rel] = "__DELETED__"
        for entry in r.stdout.decode("utf-8", errors="replace").split("\x00"):
            if "\t" not in entry:
                continue
            meta_s, p_s = entry.split("\t", 1)
            parts = meta_s.split()
            if len(parts) >= 2:
                norm_p = _strip_dot_slash(posixpath.normpath(unicodedata.normalize("NFC", p_s.replace("\\", "/"))))
                res[norm_p] = parts[1]
    return res


def _git_working_tree_oids(
    repo_root: Path,
    paths: set[str] | list[str],
    *,
    expected_oids: dict[str, str] | None = None,
    max_total_bytes: int = MAX_TOTAL_HASH_BYTES,
) -> dict[str, str]:
    """Return `{rel: git_blob_oid_or_stat_or_DELETED}` via batched `git hash-object --stdin-paths` with a strict total-byte budget."""
    plist = sorted(paths)
    if not plist:
        return {}
    exp_map = expected_oids if isinstance(expected_oids, dict) else {}
    res: dict[str, str] = {}
    regular: list[str] = []
    total_bytes = 0
    for rel in plist:
        p = repo_root / rel
        try:
            if os.path.islink(p):
                tgt = os.readlink(p).encode("utf-8", errors="surrogateescape")
                h = hashlib.sha1()
                h.update(f"blob {len(tgt)}\x00".encode("ascii"))
                h.update(tgt)
                res[rel] = h.hexdigest()
            elif not p.exists():
                res[rel] = "__DELETED__"
            elif p.is_file():
                st = p.stat()
                exp_v = exp_map.get(rel)
                if isinstance(exp_v, str) and exp_v.startswith("stat:"):
                    res[rel] = f"stat:{st.st_size}:{st.st_mtime_ns}"
                elif st.st_size > MAX_CONTENT_HASH_BYTES or (
                    not (isinstance(exp_v, str) and bool(exp_v)) and total_bytes + st.st_size > max_total_bytes
                ):
                    res[rel] = f"stat:{st.st_size}:{st.st_mtime_ns}"
                else:
                    total_bytes += st.st_size
                    if "\n" in rel or "\r" in rel:
                        res[rel] = _git_blob_sha1(p) or "__DELETED__"
                    else:
                        regular.append(rel)
            else:
                res[rel] = "__DELETED__"
        except OSError:
            res[rel] = "__DELETED__"
    if regular:
        prefix = _git_toplevel_prefix(repo_root)
        git_top = _git_toplevel_path(repo_root) if prefix else repo_root
        for start in range(0, len(regular), 2000):
            chunk = regular[start : start + 2000]
            git_paths = [f"{prefix}/{rel}" if prefix else rel for rel in chunk]
            try:
                r = subprocess.run(
                    ["git", "hash-object", "--stdin-paths"],
                    input="\n".join(git_paths) + "\n",
                    cwd=git_top, capture_output=True, text=True, check=False, timeout=5,
                )
                oids = [ln.strip() for ln in r.stdout.splitlines()] if r.returncode == 0 else []
                if len(oids) == len(chunk):
                    for rel, oid in zip(chunk, oids):
                        res[rel] = oid
                    continue
            except (OSError, subprocess.SubprocessError):
                pass
            for rel in chunk:
                res[rel] = _git_blob_sha1(repo_root / rel) or "__DELETED__"
    return res


def _ls_blob_oids(repo_root: Path, treeish: str, paths: list[str], prefix: str) -> dict[str, str]:
    if not paths:
        return {}
    prefix_slash = f"{prefix}/" if prefix else ""
    plist = sorted(paths)
    res: dict[str, str] = {}
    for start in range(0, len(plist), 400):
        chunk = plist[start : start + 400]
        git_paths = [f"{prefix}/{p}" if prefix else p for p in chunk]
        try:
            lr = subprocess.run(
                ["git", "-c", "core.quotepath=false", "ls-tree", "--full-tree", "-z", treeish, "--", *git_paths],
                cwd=repo_root, capture_output=True, check=False, timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if lr.returncode != 0:
            continue
        for entry in lr.stdout.decode("utf-8", errors="replace").split("\x00"):
            if "\t" not in entry:
                continue
            meta_s, p_s = entry.split("\t", 1)
            parts = meta_s.split()
            if len(parts) < 3:
                continue
            norm_p = _strip_dot_slash(posixpath.normpath(unicodedata.normalize("NFC", p_s.replace("\\", "/"))))
            if prefix_slash:
                if not norm_p.startswith(prefix_slash):
                    continue
                norm_p = norm_p[len(prefix_slash):]
            res[norm_p] = parts[2]
    return res


def _filter_valid_commits(repo_root: Path, shas: set[str]) -> list[str]:
    cand = sorted(s for s in shas if re.fullmatch(r"[0-9a-f]{40}", s))
    if not cand:
        return []
    try:
        r = subprocess.run(
            ["git", "cat-file", "--batch-check=%(objecttype) %(objectname)"],
            input="\n".join(cand) + "\n",
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        if r.returncode != 0:
            return []
        return [ln.split()[1] for ln in r.stdout.splitlines() if ln.startswith("commit ") and len(ln.split()) >= 2]
    except (OSError, subprocess.SubprocessError):
        return []


def _run_git_patch_id(repo_root: Path, patch_bytes: bytes) -> bytes:
    """Run `git patch-id --verbatim` with graceful fallback to `--stable` on older git builds."""
    r_pid = subprocess.run(
        ["git", "patch-id", "--verbatim"],
        input=patch_bytes, cwd=repo_root, capture_output=True, check=False, timeout=2,
    )
    if r_pid.returncode != 0:
        r_pid = subprocess.run(
            ["git", "patch-id", "--stable"],
            input=patch_bytes, cwd=repo_root, capture_output=True, check=False, timeout=2,
        )
    return r_pid.stdout if r_pid.returncode == 0 else b""


def _git_patch_ids_for_commits(repo_root: Path, shas: list[str]) -> dict[str, str]:
    """Return `{commit_sha: verbatim_patch_id}` for non-merge commits using a single `git show | git patch-id --verbatim` pass."""
    if not shas:
        return {}
    try:
        r_show = subprocess.run(
            ["git", "show", "--no-merges", "--format=commit %H", "--patch", "--no-color", "--no-ext-diff", *shas],
            cwd=repo_root, capture_output=True, check=False, timeout=3,
        )
        if r_show.returncode != 0 or not r_show.stdout:
            return {}
        pid_out = _run_git_patch_id(repo_root, r_show.stdout)
        if not pid_out:
            return {}
        out: dict[str, str] = {}
        for ln in pid_out.decode("utf-8", errors="replace").splitlines():
            parts = ln.strip().split()
            if len(parts) >= 2 and len(parts[0]) == 40 and len(parts[1]) == 40:
                out[parts[1]] = parts[0]
        return out
    except (OSError, subprocess.SubprocessError):
        return {}


def _git_patch_id_of_diff(
    repo_root: Path, rev_a: str, rev_b: str, *, path_filter: str | None = None
) -> str:
    """Return canonical `git patch-id --verbatim` hash for `git diff rev_a rev_b [-- path]`."""
    cmd = ["git", "diff", "--no-color", "--no-ext-diff", rev_a, rev_b]
    if path_filter:
        cmd.extend(["--", path_filter])
    try:
        r_diff = subprocess.run(cmd, cwd=repo_root, capture_output=True, check=False, timeout=2)
        if r_diff.returncode != 0 or not r_diff.stdout:
            return ""
        pid_out = _run_git_patch_id(repo_root, r_diff.stdout)
        if not pid_out:
            return ""
        parts = pid_out.decode("utf-8", errors="replace").strip().split()
        return parts[0] if parts and len(parts[0]) == 40 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _git_commit_touched_paths(repo_root: Path, sha: str, prefix_slash: str) -> set[str]:
    try:
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false", "diff-tree", "--no-commit-id", "--name-only", "-r", "-m", "--first-parent", "-z", sha],
            cwd=repo_root, capture_output=True, check=False, timeout=2,
        )
        return _parse_git_z_paths(r.stdout, prefix_slash) if r.returncode == 0 else set()
    except (OSError, subprocess.SubprocessError):
        return set()


def _git_paths_changed_between(repo_root: Path, old_head: str, new_head: str) -> set[str] | None:
    """Return repo-relative paths changed between two commit OIDs (pure Git ground truth, no shell parsing)."""
    if not old_head or not new_head:
        return None
    if old_head == new_head:
        return set()
    prefix = _git_toplevel_prefix(repo_root)
    prefix_slash = f"{prefix}/" if prefix else ""
    try:
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false", "diff", "--name-only", "-z", old_head, new_head],
            cwd=repo_root, capture_output=True, check=False, timeout=2,
        )
        return _parse_git_z_paths(r.stdout, prefix_slash) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _git_paths_in_rev_range(repo_root: Path, rev_range: str) -> set[str] | None:
    """Return repo-relative paths touched by commits in `rev_range` (e.g. `cur_head..ref_head`)."""
    if not rev_range:
        return None
    prefix = _git_toplevel_prefix(repo_root)
    prefix_slash = f"{prefix}/" if prefix else ""
    try:
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false", "log", "--format=", "--name-only", "-z", "-m", "--max-count=500", rev_range],
            cwd=repo_root, capture_output=True, check=False, timeout=2,
        )
        return _parse_git_z_paths(r.stdout, prefix_slash) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _git_head_changed_paths(repo_root: Path) -> set[str]:
    """Return repo-relative paths touched by the current `HEAD` commit."""
    prefix = _git_toplevel_prefix(repo_root)
    return _git_commit_touched_paths(repo_root, "HEAD", f"{prefix}/" if prefix else "")


def _merge_and_revert_exempt_paths(
    repo_root: Path,
    session_created_shas: set[str],
    pre_shas: set[str],
    baseline_head: str,
    candidate_paths: set[str],
    prefix: str,
    prefix_slash: str,
) -> set[str]:
    """Exempt files from pre-session history operations using `git patch-id --verbatim` algebra and conflict intersections.

    Covers:
    1. Whole-commit patch-equivalent history rewrites (`git rebase`, `git cherry-pick`, `git pull --rebase`, `git commit --amend`)
    2. Whole-commit `git merge --squash` matching `diff(merge-base(parent, pre_tip), pre_tip)`
    3. Merge commits whose 2nd parent is in `pre_shas` (2nd-parent branch diff)
    4. Cryptographically verified `git revert <pre-session commit>` (matching blob OID OR per-file reverse `patch-id`)
    5. Conflict-resolved rebase commits whose author timestamp + subject match a pre-session commit in `baseline_head`
       (exempting ONLY genuine 2-sided conflict files modified on both sides of the rebase, never unrelated files)
    """
    if not candidate_paths or not session_created_shas:
        return set()
    exempt: set[str] = set()
    try:
        pr = subprocess.run(
            ["git", "rev-list", "--parents", "--no-walk", *sorted(session_created_shas)[:500]],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        merge_pairs: list[tuple[str, str, str]] = []
        single_parents: list[tuple[str, str]] = []
        if pr.returncode == 0:
            for ln in pr.stdout.splitlines():
                parts = ln.strip().split()
                if len(parts) >= 3:
                    merge_pairs.append((parts[0], parts[1], parts[2]))
                elif len(parts) == 2:
                    single_parents.append((parts[0], parts[1]))

        # 1. Whole-commit `git patch-id --verbatim` equivalence against reachable pre-session commits
        single_shas = [c for c, _ in single_parents]
        unmatched_singles: list[tuple[str, str]] = list(single_parents)
        session_pids = _git_patch_ids_for_commits(repo_root, single_shas) if single_shas else {}
        pre_shas_list = sorted(pre_shas)[:500]
        if session_pids and pre_shas_list:
            rl_pre = subprocess.run(
                ["git", "rev-list", "--no-merges", "--max-count=500", *pre_shas_list],
                cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
            )
            pre_commit_shas = [ln.strip() for ln in rl_pre.stdout.splitlines() if ln.strip()] if rl_pre.returncode == 0 else []
            pre_pid_set = set(_git_patch_ids_for_commits(repo_root, pre_commit_shas).values()) if pre_commit_shas else set()
            next_unmatched: list[tuple[str, str]] = []
            for c_sha, p_sha in single_parents:
                pid = session_pids.get(c_sha)
                if pid and pid in pre_pid_set:
                    exempt.update(_git_commit_touched_paths(repo_root, c_sha, prefix_slash) & candidate_paths)
                else:
                    next_unmatched.append((c_sha, p_sha))
            unmatched_singles = next_unmatched

        # 2. Whole-commit `git merge --squash <pre_tip>` patch-id equivalence against `diff(merge-base(parent, tip), tip)`
        rem_cands = candidate_paths - exempt
        if rem_cands and unmatched_singles and pre_shas_list:
            still_unmatched: list[tuple[str, str]] = []
            for c_sha, p_sha in unmatched_singles:
                pid = session_pids.get(c_sha, "")
                matched_sq = False
                if pid:
                    for tip in pre_shas_list[:200]:
                        if tip == p_sha:
                            continue
                        mb_r = subprocess.run(["git", "merge-base", p_sha, tip], cwd=repo_root, capture_output=True, text=True, check=False, timeout=1)
                        if mb_r.returncode != 0 or not mb_r.stdout.strip():
                            continue
                        mb = mb_r.stdout.strip()
                        if mb == tip:
                            continue
                        if _git_patch_id_of_diff(repo_root, mb, tip) == pid:
                            exempt.update(_git_commit_touched_paths(repo_root, c_sha, prefix_slash) & candidate_paths)
                            matched_sq = True
                            break
                if not matched_sq:
                    still_unmatched.append((c_sha, p_sha))
            unmatched_singles = still_unmatched

        # 3. Merge commits merging a pre-session branch (P2 in pre_shas): ONLY genuine bilateral conflict intersection
        #    (clean non-conflict P2 files already matched `matched_ext` by exact blob OID in `_git_committed_files_since`)
        for _m_sha, p1, p2 in merge_pairs:
            if p2 not in pre_shas:
                continue
            mb_r = subprocess.run(["git", "merge-base", p1, p2], cwd=repo_root, capture_output=True, text=True, check=False, timeout=1)
            if mb_r.returncode != 0 or not mb_r.stdout.strip():
                continue
            mb = mb_r.stdout.strip()
            p1_diff = subprocess.run(
                ["git", "-c", "core.quotepath=false", "diff", "--name-only", "-z", mb, p1],
                cwd=repo_root, capture_output=True, check=False, timeout=2,
            )
            p2_diff = subprocess.run(
                ["git", "-c", "core.quotepath=false", "diff", "--name-only", "-z", mb, p2],
                cwd=repo_root, capture_output=True, check=False, timeout=2,
            )
            if p1_diff.returncode == 0 and p2_diff.returncode == 0:
                bilateral = _parse_git_z_paths(p1_diff.stdout, prefix_slash) & _parse_git_z_paths(p2_diff.stdout, prefix_slash)
                exempt.update(bilateral & candidate_paths)

        # 4. Cryptographically verified `git revert <pre-session commit C>`:
        #    file MUST be touched by `C`, AND (HEAD blob OID == `C^` blob OID OR per-file reverse `patch-id` matches `C -> C^`)
        rem_cands = candidate_paths - exempt
        if rem_cands and unmatched_singles:
            head_oids = _ls_blob_oids(repo_root, "HEAD", sorted(rem_cands), prefix)
            base_oids = _ls_blob_oids(repo_root, baseline_head, sorted(rem_cands), prefix)
            for c_sha, p_sha in unmatched_singles[:60]:
                if not rem_cands:
                    break
                msg_r = subprocess.run(["git", "log", "-n", "1", "--format=%B", c_sha], cwd=repo_root, capture_output=True, text=True, check=False, timeout=1)
                if msg_r.returncode != 0:
                    continue
                for rev_target in re.findall(r"This reverts commit ([0-9a-f]{40})[.,]", msg_r.stdout):
                    anc = subprocess.run(["git", "merge-base", "--is-ancestor", rev_target, baseline_head], cwd=repo_root, capture_output=True, check=False, timeout=1)
                    if anc.returncode != 0:
                        continue
                    par_r = subprocess.run(["git", "rev-parse", "--verify", f"{rev_target}^"], cwd=repo_root, capture_output=True, text=True, check=False, timeout=1)
                    if par_r.returncode != 0 or not par_r.stdout.strip():
                        continue
                    par_sha = par_r.stdout.strip()
                    rev_touched = _git_commit_touched_paths(repo_root, rev_target, prefix_slash)
                    if not (rem_cands & rev_touched):
                        continue
                    par_oids = _ls_blob_oids(repo_root, par_sha, sorted(rem_cands & rev_touched), prefix)
                    for p in list(rem_cands):
                        if p not in rev_touched:
                            continue
                        h_oid, p_oid = head_oids.get(p), par_oids.get(p)
                        if (h_oid is not None and p_oid == h_oid) or (h_oid is None and base_oids.get(p) is not None and p_oid is None):
                            exempt.add(p)
                            rem_cands.discard(p)
                            continue
                        git_p = f"{prefix}/{p}" if prefix else p
                        rev_pid = _git_patch_id_of_diff(repo_root, rev_target, par_sha, path_filter=git_p)
                        cur_pid = _git_patch_id_of_diff(repo_root, p_sha, c_sha, path_filter=git_p)
                        if rev_pid and cur_pid and rev_pid == cur_pid:
                            exempt.add(p)
                            rem_cands.discard(p)

        # 5. Conflict-resolved rebase commits: preserved author timestamp + subject matching an ancestor of `baseline_head`
        #    replayed onto a different pre-session tip `onto` -> exempt ONLY genuine 2-sided conflict files (`files(orig) & files(mb..onto)`)
        rem_cands = candidate_paths - exempt
        if rem_cands and unmatched_singles and baseline_head:
            # Verify `baseline_head` is not an ancestor of `HEAD` (history was rebased off `baseline_head`)
            is_anc_base = subprocess.run(
                ["git", "merge-base", "--is-ancestor", baseline_head, "HEAD"],
                cwd=repo_root, capture_output=True, check=False, timeout=1,
            )
            if is_anc_base.returncode != 0:
                base_meta_r = subprocess.run(
                    ["git", "log", "--no-merges", "-n", "40", "--format=%H\t%at\t%s", baseline_head],
                    cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
                )
                base_by_sig: dict[tuple[str, str], str] = {}
                if base_meta_r.returncode == 0:
                    for ln in base_meta_r.stdout.splitlines():
                        pts = ln.split("\t", 2)
                        if len(pts) == 3:
                            base_by_sig[(pts[1], pts[2])] = pts[0]
                # Find the pre-session `onto` tip that IS an ancestor of HEAD (and != baseline_head)
                onto_tips: list[str] = []
                for tip in pre_shas_list[:200]:
                    if tip == baseline_head:
                        continue
                    r_oa = subprocess.run(["git", "merge-base", "--is-ancestor", tip, "HEAD"], cwd=repo_root, capture_output=True, check=False, timeout=1)
                    if r_oa.returncode == 0:
                        onto_tips.append(tip)
                onto_changed: set[str] = set()
                for ot in onto_tips[:20]:
                    mb_r = subprocess.run(["git", "merge-base", baseline_head, ot], cwd=repo_root, capture_output=True, text=True, check=False, timeout=1)
                    if mb_r.returncode == 0 and mb_r.stdout.strip():
                        d_o = subprocess.run(
                            ["git", "-c", "core.quotepath=false", "diff", "--name-only", "-z", mb_r.stdout.strip(), ot],
                            cwd=repo_root, capture_output=True, check=False, timeout=2,
                        )
                        if d_o.returncode == 0:
                            onto_changed.update(_parse_git_z_paths(d_o.stdout, prefix_slash))
                if base_by_sig and onto_changed:
                    for c_sha, _p_sha in unmatched_singles[:60]:
                        cm_r = subprocess.run(["git", "log", "-n", "1", "--format=%at\t%s", c_sha], cwd=repo_root, capture_output=True, text=True, check=False, timeout=1)
                        if cm_r.returncode != 0:
                            continue
                        pts = cm_r.stdout.strip().split("\t", 1)
                        if len(pts) == 2 and (pts[0], pts[1]) in base_by_sig:
                            orig_sha = base_by_sig[(pts[0], pts[1])]
                            orig_files = _git_commit_touched_paths(repo_root, orig_sha, prefix_slash)
                            exempt.update((orig_files & onto_changed) & candidate_paths)
    except (OSError, subprocess.SubprocessError):
        pass
    return exempt


def _git_committed_files_since(
    repo_root: Path,
    baseline_head: str,
    *,
    baseline_refs: dict[str, str] | None = None,
    external_commit_shas: list[str] | set[str] | None = None,
    exempt_sink: set[str] | None = None,
    baseline_ts: int = 0,
    only_remote_exempt: bool = False,
) -> tuple[set[str], set[str]]:
    """Return `(workspace_paths_changed_by_session_commits, session_created_shas)` using Git commit-graph algebra."""
    if not baseline_head:
        return set(), set()
    cur_head = read_git_head_fast(repo_root)
    if cur_head and cur_head == baseline_head:
        return set(), set()
    try:
        prefix = _git_toplevel_prefix(repo_root)
        prefix_slash = f"{prefix}/" if prefix else ""

        if isinstance(baseline_refs, dict):
            ext_shas = {str(s) for s in (external_commit_shas or ()) if isinstance(s, str) and s}
            local_created = _git_local_session_commit_shas(
                repo_root, baseline_head, baseline_refs, ext_shas, baseline_ts=baseline_ts
            )
            fetched_shas = _git_fetched_remote_shas(
                repo_root, baseline_refs, local_session_shas=local_created, only_upstream_or_default=only_remote_exempt
            )
            pre_pool = (
                ({baseline_head} | fetched_shas | ext_shas)
                if only_remote_exempt
                else ({baseline_head} | set(baseline_refs.values()) | fetched_shas | ext_shas)
            )
            pre_shas_list = _filter_valid_commits(repo_root, pre_pool)
            if not pre_shas_list:
                return set(), set()
            pre_shas_set = set(pre_shas_list)
            rl = subprocess.run(
                ["git", "rev-list", "HEAD", "--not", *pre_shas_list],
                cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
            )
            if rl.returncode != 0:
                return set(), set()
            session_created_shas = {ln.strip() for ln in rl.stdout.splitlines() if ln.strip()}
            if not session_created_shas:
                return set(), set()

            r_log = subprocess.run(
                [
                    "git", "-c", "core.quotepath=false", "log", "--format=", "--name-only", "-z", "-m",
                    *([] if only_remote_exempt else ["--first-parent"]),
                    "HEAD", "--not", *pre_shas_list,
                ],
                cwd=repo_root, capture_output=True, check=False, timeout=2,
            )
            r_net = subprocess.run(
                ["git", "-c", "core.quotepath=false", "diff", "--name-only", "-z", baseline_head, "HEAD"],
                cwd=repo_root, capture_output=True, check=False, timeout=2,
            )
            if r_log.returncode != 0 or r_net.returncode != 0:
                return set(), session_created_shas
            out = _parse_git_z_paths(r_log.stdout, prefix_slash) & _parse_git_z_paths(r_net.stdout, prefix_slash)
            if not out:
                return set(), session_created_shas

            if only_remote_exempt:
                raw_ext_tips = [
                    s for s in _filter_valid_commits(repo_root, fetched_shas | ext_shas)
                    if s != baseline_head and s not in session_created_shas
                ]
                if raw_ext_tips:
                    head_oids = _ls_blob_oids(repo_root, "HEAD", sorted(out), prefix)
                    base_oids = _ls_blob_oids(repo_root, baseline_head, sorted(out), prefix)
                    matched_ext: set[str] = set()
                    rem = set(out)
                    for tip in raw_ext_tips:
                        if not rem:
                            break
                        r_anc = subprocess.run(
                            ["git", "merge-base", "--is-ancestor", tip, "HEAD"],
                            cwd=repo_root, capture_output=True, check=False, timeout=2,
                        )
                        if r_anc.returncode != 0:
                            continue
                        r_mb = subprocess.run(
                            ["git", "merge-base", tip, baseline_head],
                            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
                        )
                        mb = r_mb.stdout.strip() if r_mb.returncode == 0 else ""
                        verif_side_changed = _git_paths_changed_between(repo_root, mb, baseline_head) if mb else None
                        tip_cands = [p for p in sorted(rem) if verif_side_changed is not None and p not in verif_side_changed]
                        if not tip_cands:
                            continue
                        tip_oids = _ls_blob_oids(repo_root, tip, tip_cands, prefix)
                        for p in tip_cands:
                            h_oid, t_oid = head_oids.get(p), tip_oids.get(p)
                            if h_oid is not None:
                                if t_oid == h_oid:
                                    matched_ext.add(p)
                                    rem.discard(p)
                            elif base_oids.get(p) is not None and t_oid is None:
                                matched_ext.add(p)
                                rem.discard(p)
                    if exempt_sink is not None:
                        exempt_sink.update(matched_ext)
                    out -= matched_ext
                return out, session_created_shas

            # Subtract files whose HEAD blob state matches any pre-session / fetched / human-committed ref
            ext_tips = [s for s in pre_shas_list if s != baseline_head and s not in session_created_shas]
            if ext_tips:
                head_oids = _ls_blob_oids(repo_root, "HEAD", sorted(out), prefix)
                base_oids = _ls_blob_oids(repo_root, baseline_head, sorted(out), prefix)
                matched_ext = set()
                rem = set(out)
                for tip in ext_tips[:100]:
                    if not rem:
                        break
                    tip_oids = _ls_blob_oids(repo_root, tip, sorted(rem), prefix)
                    for p in list(rem):
                        h_oid, t_oid = head_oids.get(p), tip_oids.get(p)
                        if h_oid is not None:
                            if t_oid == h_oid:
                                matched_ext.add(p)
                                rem.discard(p)
                        elif base_oids.get(p) is not None and t_oid is None:
                            matched_ext.add(p)
                            rem.discard(p)
                if exempt_sink is not None:
                    exempt_sink.update(matched_ext)
                out -= matched_ext

            # Also exempt conflict-resolved merge files of pre-session branches & cryptographically verified reverts
            if out:
                mr_exempt = _merge_and_revert_exempt_paths(
                    repo_root, session_created_shas, pre_shas_set, baseline_head, out, prefix, prefix_slash
                )
                if exempt_sink is not None:
                    exempt_sink.update(mr_exempt)
                out -= mr_exempt
            return out, session_created_shas

        # Legacy receipt fallback (receipts written before `baseline_refs` snapshot existed)
        anc = subprocess.run(["git", "merge-base", "--is-ancestor", baseline_head, "HEAD"], cwd=repo_root, capture_output=True, check=False, timeout=2)
        if anc.returncode != 0:
            return set(), set()
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false", "log", "--format=", "--name-only", "-z", f"{baseline_head}..HEAD", "--not", "--remotes"],
            cwd=repo_root, capture_output=True, check=False, timeout=2,
        )
        return (_parse_git_z_paths(r.stdout, prefix_slash) if r.returncode == 0 else set()), set()
    except (OSError, subprocess.SubprocessError):
        return set(), set()


def _match_baseline_or_human_oids(
    repo_root: Path,
    cands: list[str],
    c_set: set[str],
    cur_dirty_set: set[str],
    bw: dict[str, str],
    bi: dict[str, str],
    prefix: str,
) -> set[str]:
    """Unified Git-native verifier for pre-session & inter-turn human edits (handles OIDs, partial staging, LFS/clean filters, CRLF, and `stat:` budgets)."""
    if not cands:
        return set()
    cur_wt_oids = _git_working_tree_oids(repo_root, cands, expected_oids=bw)
    comm_cands = [rel for rel in cands if rel in c_set]
    head_oids = _ls_blob_oids(repo_root, "HEAD", comm_cands, prefix) if comm_cands else {}
    exempt: set[str] = set()
    for rel in cands:
        wt_oid = cur_wt_oids.get(rel, "__DELETED__")
        bw_v = bw.get(rel)
        if rel in c_set:
            head_oid = head_oids.get(rel, "__DELETED__")
            if isinstance(bw_v, str) and bw_v.startswith("stat:"):
                # Git-native check: untouched on disk AND Git reports clean vs HEAD (handles LFS/clean filters/CRLF) or index OID matched
                wt_ok = wt_oid == bw_v
                head_ok = (rel not in cur_dirty_set) or (rel in bi and head_oid == bi[rel])
            else:
                head_ok = (rel in bw and head_oid == bw_v) or (rel in bi and head_oid == bi[rel])
                wt_ok = (rel in bw and wt_oid == bw_v) or (wt_oid == head_oid)
            if head_ok and wt_ok:
                exempt.add(rel)
        elif rel in bw and wt_oid == bw_v:
            exempt.add(rel)
    return exempt


def _filter_external_working_tree_files(
    repo_root: Path,
    newly_dirty: set[str],
    srec: dict,
    session_created_shas: set[str],
    *,
    committed_since: set[str] | None = None,
    cur_dirty: set[str] | None = None,
) -> set[str]:
    """Exclude dirty/committed files matching verbatim pre-session dirty edits, stashes, active merges, or inter-turn human edits."""
    if not newly_dirty:
        return newly_dirty
    prefix = _git_toplevel_prefix(repo_root)
    c_set = committed_since or set()
    cur_dirty_set = cur_dirty if cur_dirty is not None else (_git_dirty_files(repo_root) or set())
    # 0. Verbatim pre-session dirty edits (unified OID + Git-native clean-vs-HEAD check for budgeted `stat:` files)
    base_wt_oids = srec.get("baseline_wt_oids")
    base_idx_oids = srec.get("baseline_index_oids")
    base_dirty_h = srec.get("baseline_dirty_hashes")
    if (isinstance(base_wt_oids, dict) and base_wt_oids) or (isinstance(base_idx_oids, dict) and base_idx_oids):
        bw = base_wt_oids if isinstance(base_wt_oids, dict) else {}
        bi = base_idx_oids if isinstance(base_idx_oids, dict) else {}
        cands = [rel for rel in newly_dirty if rel in bw or rel in bi]
        exempt0 = _match_baseline_or_human_oids(repo_root, cands, c_set, cur_dirty_set, bw, bi, prefix)
        if exempt0:
            newly_dirty = newly_dirty - exempt0
            if not newly_dirty:
                return newly_dirty
    elif isinstance(base_dirty_h, dict) and base_dirty_h:
        # Legacy receipt fallback without `baseline_wt_oids`
        kept0: set[str] = set()
        for rel in newly_dirty:
            expected_h = base_dirty_h.get(rel)
            if expected_h and (_file_sha256(repo_root / rel) or "__DELETED__") == expected_h and rel not in c_set:
                continue
            kept0.add(rel)
        newly_dirty = kept0
        if not newly_dirty:
            return newly_dirty
    # 1. Inter-turn external human edits recorded between Stop and next turn start
    ext_human = srec.get("external_human_hashes")
    ext_human_oids = srec.get("external_human_oids")
    if (isinstance(ext_human_oids, dict) and ext_human_oids) or (isinstance(ext_human, dict) and ext_human):
        eh_o = ext_human_oids if isinstance(ext_human_oids, dict) else {}
        eh_h = ext_human if isinstance(ext_human, dict) else {}
        cands_o = [rel for rel in newly_dirty if rel in eh_o]
        exempt1 = _match_baseline_or_human_oids(repo_root, cands_o, c_set, cur_dirty_set, eh_o, {}, prefix)
        for rel in newly_dirty - exempt1:
            if rel in eh_h and rel not in eh_o and rel not in c_set and (_file_sha256(repo_root / rel) or "__DELETED__") == eh_h[rel]:
                exempt1.add(rel)
        if exempt1:
            newly_dirty = newly_dirty - exempt1
            if not newly_dirty:
                return newly_dirty

    baseline_head = str(srec.get("baseline_head") or "").strip()
    excluded = session_created_shas | ({baseline_head} if baseline_head else set())
    ext_treeishes: list[str] = []
    raw_stashes = srec.get("baseline_stash_oids")
    if isinstance(raw_stashes, list):
        for st_oid in raw_stashes[:5]:
            if isinstance(st_oid, str) and st_oid and st_oid not in excluded:
                ext_treeishes.append(st_oid)
    gdir = _git_dir_path(repo_root)
    if gdir is not None:
        for ref_name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REBASE_HEAD", "REVERT_HEAD"):
            rp = gdir / ref_name
            if rp.is_file():
                try:
                    sha = rp.read_text(encoding="utf-8", errors="replace").strip().splitlines()[0].strip()
                    if sha and sha not in excluded:
                        ext_treeishes.append(sha)
                except (OSError, IndexError):
                    pass
        if (gdir / "SQUASH_MSG").is_file():
            b_refs = srec.get("baseline_refs")
            if isinstance(b_refs, dict):
                ext_treeishes.extend(s for s in b_refs.values() if isinstance(s, str) and s not in excluded)
    if not ext_treeishes:
        return newly_dirty
    wt_oids = {p: _git_blob_sha1(repo_root / p) for p in newly_dirty}
    wt_oids = {p: oid for p, oid in wt_oids.items() if oid}
    if not wt_oids:
        return newly_dirty
    rem = set(wt_oids.keys())
    matched: set[str] = set()
    for treeish in list(dict.fromkeys(ext_treeishes))[:25]:
        if not rem:
            break
        tip_oids = _ls_blob_oids(repo_root, treeish, sorted(rem), prefix)
        for p in list(rem):
            if tip_oids.get(p) == wt_oids[p]:
                matched.add(p)
                rem.discard(p)
    if _git_in_progress_op(repo_root) in ("merge", "rebase", "cherry-pick", "revert", "squash"):
        matched.update(_git_unmerged_files(repo_root))
    return newly_dirty - matched


def _absorb_inter_turn_human_edits(
    srec: dict,
    repo_root: Path,
    *,
    cur_turn_fp: str = "",
    prev_turn_write_paths: set[str] | None = None,
    prev_turn_had_exec: bool = False,
    prev_turn_had_write_or_commit: bool = False,
    precomputed_wt_oids: dict[str, str] | None = None,
) -> bool:
    """Absorb commits and working-tree edits made externally between turns without laundering agent writes.

    Never absorbs:
    - Any file hash or commit HEAD previously flagged by Stop (`stop_blocked_hashes` / `stop_blocked_head`);
    - Any dirty file or commit following an interrupted turn that ran an allowed non-read-only shell command
      (`prev_turn_had_exec=True`) — those unverified changes are instead pinned in `stop_blocked_*` so later
      read-only turns cannot launder them either.
    """
    changed = False
    stop_completed = bool(srec.get("stop_completed"))
    prev_fp = str(srec.get("last_turn_fp") or "")
    last_stop_fp = str(srec.get("last_stop_turn_fp") or "")
    if stop_completed and cur_turn_fp and last_stop_fp and cur_turn_fp == last_stop_fp:
        return False
    interrupted_new_turn = bool(not stop_completed and cur_turn_fp and prev_fp and cur_turn_fp != prev_fp)
    blocked_hashes = dict(srec.get("stop_blocked_hashes") or {}) if isinstance(srec.get("stop_blocked_hashes"), dict) else {}
    blocked_head = str(srec.get("stop_blocked_head") or "")
    had_opaque_exec = bool(prev_turn_had_exec or prev_turn_had_write_or_commit)
    base_wt_hint = srec.get("baseline_wt_oids") if isinstance(srec.get("baseline_wt_oids"), dict) else None
    cur_dirty_cache: dict[str, str] | None = dict(precomputed_wt_oids) if precomputed_wt_oids is not None else None

    def _get_cur_dirty(exp_hint: dict[str, str] | None = None) -> dict[str, str]:
        nonlocal cur_dirty_cache
        if cur_dirty_cache is None:
            cur_dirty_cache = _git_dirty_hashes(repo_root, expected_oids=exp_hint or base_wt_hint)
        return cur_dirty_cache

    if stop_completed:
        last_head = str(srec.get("last_stop_head") or "")
        cur_head = read_git_head_fast(repo_root)
        if cur_head and last_head and cur_head != last_head and cur_head != blocked_head:
            ext_commits = list(srec.get("external_commit_shas") or [])
            if cur_head not in ext_commits:
                ext_commits.append(cur_head)
                srec["external_commit_shas"] = ext_commits
                changed = True
        last_dirty = srec.get("last_stop_dirty_hashes")
        if isinstance(last_dirty, dict):
            cur_dirty = _get_cur_dirty(last_dirty)
            ext_oids = dict(srec.get("external_human_oids") or {})
            for rel, digest in cur_dirty.items():
                if last_dirty.get(rel) != digest and blocked_hashes.get(rel) != digest:
                    ext_oids[rel] = digest
            if ext_oids != (srec.get("external_human_oids") or {}):
                srec["external_human_oids"] = ext_oids
                changed = True
        srec["stop_completed"] = False
        changed = True
    elif interrupted_new_turn:
        cur_head = read_git_head_fast(repo_root)
        last_head = str(srec.get("last_turn_head") or srec.get("baseline_head") or "")
        last_dirty = srec.get("last_turn_dirty_hashes") if isinstance(srec.get("last_turn_dirty_hashes"), dict) else {}
        cur_dirty = _get_cur_dirty(last_dirty)
        attributed = prev_turn_write_paths or set()
        if had_opaque_exec:
            # Pin unverified changes from the interrupted exec turn so later read-only turns cannot absorb them
            new_blocked = dict(blocked_hashes)
            for rel, digest in cur_dirty.items():
                if last_dirty.get(rel) != digest:
                    new_blocked[rel] = digest
            if new_blocked != blocked_hashes:
                srec["stop_blocked_hashes"] = new_blocked
                changed = True
            if cur_head and last_head and cur_head != last_head and cur_head != blocked_head:
                srec["stop_blocked_head"] = cur_head
                changed = True
        else:
            if cur_head and last_head and cur_head != last_head and cur_head != blocked_head:
                ext_commits = list(srec.get("external_commit_shas") or [])
                if cur_head not in ext_commits:
                    ext_commits.append(cur_head)
                    srec["external_commit_shas"] = ext_commits
                    changed = True
            ext_oids = dict(srec.get("external_human_oids") or {})
            for rel, digest in cur_dirty.items():
                if rel not in attributed and last_dirty.get(rel) != digest and blocked_hashes.get(rel) != digest:
                    ext_oids[rel] = digest
            if ext_oids != (srec.get("external_human_oids") or {}):
                srec["external_human_oids"] = ext_oids
                changed = True

    if cur_turn_fp and cur_turn_fp != prev_fp:
        srec["last_turn_fp"] = cur_turn_fp
        srec["last_turn_head"] = read_git_head_fast(repo_root)
        srec["last_turn_dirty_hashes"] = _get_cur_dirty(base_wt_hint)
        changed = True
    elif cur_turn_fp and "last_turn_head" not in srec:
        srec["last_turn_head"] = read_git_head_fast(repo_root)
        srec["last_turn_dirty_hashes"] = _get_cur_dirty(base_wt_hint)
        changed = True
    return changed

