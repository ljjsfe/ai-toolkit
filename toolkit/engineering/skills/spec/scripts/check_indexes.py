#!/usr/bin/env python3
"""Audit or deterministically synchronize Markdown collection index.md files.

Managed collection locations:
  - Living specs: `openspec/specs/` and `specs/` (nested `<capability>/spec.md`, skipping `changes/`)
  - Flat documentation collections: `docs/adr/`, `docs/architecture-principles/`,
    `docs/technology-principles/`, `docs/rfcs/`
  - Bounded-context ADR folders: `src/*/docs/adr/`

CLI:
  check_indexes.py [--root DIR] [--collection REL ...] [--sync [--force]]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import sys
from pathlib import Path, PurePosixPath
from typing import NamedTuple

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

INDEX_FILENAME = "index.md"
FORBIDDEN_README = "README.md"
BLOCK_BEGIN = "<!-- check-indexes:start -->"
BLOCK_END = "<!-- check-indexes:end -->"
MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
URI_SCHEMES = ("http://", "https://", "mailto:")

SPEC_ROOTS = ("openspec/specs", "specs")
DOC_COLLECTIONS = (
    ("ADR", "docs/adr"),
    ("AP", "docs/architecture-principles"),
    ("TP", "docs/technology-principles"),
    ("RFC", "docs/rfcs"),
)


class IndexSpec(NamedTuple):
    kind: str
    rel_dir: PurePosixPath
    nested_spec: bool = False

    @property
    def index_rel(self) -> PurePosixPath:
        return self.rel_dir / INDEX_FILENAME


def discover_collections(root: Path) -> list[IndexSpec]:
    specs: list[IndexSpec] = [IndexSpec("Spec", PurePosixPath(d), nested_spec=True) for d in SPEC_ROOTS]
    specs.extend(IndexSpec(kind, PurePosixPath(rel), nested_spec=False) for kind, rel in DOC_COLLECTIONS)
    for adr_dir in sorted(root.glob("src/*/docs/adr")):
        if adr_dir.is_dir():
            rel = PurePosixPath(adr_dir.relative_to(root).as_posix())
            specs.append(IndexSpec("ADR", rel, nested_spec=False))
    return specs


def _matches_record(rel: PurePosixPath, nested_spec: bool) -> bool:
    if any(part.startswith(".") for part in rel.parts):
        return False
    if nested_spec:
        return rel.name == "spec.md" and "changes" not in rel.parts
    return len(rel.parts) == 1 and rel.suffix == ".md" and rel.name not in (INDEX_FILENAME, FORBIDDEN_README)


def _scan_records(root: Path, spec: IndexSpec) -> list[PurePosixPath]:
    folder = root / spec.rel_dir
    if not folder.is_dir():
        return []
    hits: list[PurePosixPath] = []
    for item in folder.rglob("*.md"):
        if not item.is_file():
            continue
        rel = PurePosixPath(item.relative_to(folder).as_posix())
        if _matches_record(rel, spec.nested_spec):
            hits.append(rel)
    return sorted(hits, key=lambda p: p.as_posix())


def _resolve_relative_link(href: str) -> PurePosixPath | None:
    tokens = href.strip().split()
    if not tokens:
        return None
    dest = tokens[0].strip("<>").split("#", 1)[0]
    if not dest or dest.startswith("/") or dest.startswith(URI_SCHEMES):
        return None
    cleaned = posixpath.normpath(dest)
    if cleaned in ("", ".") or cleaned.startswith(".."):
        return None
    return PurePosixPath(cleaned)


def _read_linked_records(index_file: Path, nested_spec: bool) -> set[PurePosixPath]:
    text = index_file.read_text(encoding="utf-8")
    linked: set[PurePosixPath] = set()
    for raw_href in MD_LINK_RE.findall(text):
        rel = _resolve_relative_link(raw_href)
        if rel is not None and _matches_record(rel, nested_spec):
            linked.add(rel)
    return linked


def _first_heading(path: Path, default: str) -> str:
    try:
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return default
    start = 0
    if raw_lines and raw_lines[0].strip() == "---":
        for idx in range(1, len(raw_lines)):
            if raw_lines[idx].strip() == "---":
                start = idx + 1
                break
    for line in raw_lines[start:]:
        stripped = line.strip()
        if stripped.startswith("# "):
            title = re.sub(r"\s+#+\s*$", "", stripped[2:]).strip()
            return title or default
    return default


def _build_table(root: Path, spec: IndexSpec, records: list[PurePosixPath]) -> str:
    folder = root / spec.rel_dir
    rows: list[str] = []
    if spec.nested_spec:
        rows.extend(["| Capability | Spec |", "|---|---|"])
        for rel in records:
            cap = rel.parent.as_posix()
            title = _first_heading(folder / rel, cap).replace("|", "\\|")
            rows.append(f"| {title} | [{cap}]({rel.as_posix()}) |")
    else:
        rows.extend(["| Record | File |", "|---|---|"])
        for rel in records:
            title = _first_heading(folder / rel, rel.stem).replace("|", "\\|")
            rows.append(f"| {title} | [{rel.stem}]({rel.as_posix()}) |")
    return "\n".join(rows) + "\n"


def _build_full_index(root: Path, spec: IndexSpec, records: list[PurePosixPath]) -> str:
    title = "# Specs Index" if spec.nested_spec else f"# {spec.kind} Index"
    table = _build_table(root, spec, records)
    return f"{title}\n\n{BLOCK_BEGIN}\n{table}{BLOCK_END}\n"


def _is_plain_generated_table(text: str, root: Path, spec: IndexSpec) -> bool:
    non_empty = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(non_empty) < 3:
        return False
    expected_heading = "# Specs Index" if spec.nested_spec else f"# {spec.kind} Index"
    if non_empty[0] != expected_heading:
        return False
    expected_hdr = "| Capability | Spec |" if spec.nested_spec else "| Record | File |"
    if non_empty[1] != expected_hdr or non_empty[2] != "|---|---|":
        return False
    folder = root / spec.rel_dir
    for ln in non_empty[3:]:
        if not (ln.startswith("|") and ln.endswith("|")):
            return False
        cols = [c.strip() for c in ln.strip("|").split("|")]
        if len(cols) != 2:
            return False
        m = MD_LINK_RE.search(cols[1])
        if not m:
            return False
        rel = _resolve_relative_link(m.group(1))
        if rel is not None and (folder / rel).is_file():
            default = rel.parent.as_posix() if spec.nested_spec else rel.stem
            expected_title = _first_heading(folder / rel, default).replace("|", "\\|")
            if cols[0] != expected_title:
                return False
    return True


def _audit_one(root: Path, spec: IndexSpec) -> list[str]:
    issues: list[str] = []
    folder = root / spec.rel_dir
    if folder.is_dir() and (folder / FORBIDDEN_README).is_file():
        issues.append(f"{spec.rel_dir / FORBIDDEN_README} must be {spec.index_rel}; rename the file")
    records = set(_scan_records(root, spec))
    index_file = root / spec.index_rel
    if not index_file.is_file():
        if records:
            issues.append(f"{spec.kind} records exist under {spec.rel_dir} but {spec.index_rel} is missing")
        return issues
    linked = _read_linked_records(index_file, spec.nested_spec)
    for missing in sorted(records - linked, key=lambda p: p.as_posix()):
        issues.append(f"{spec.index_rel} has no entry for {missing}")
    for stale in sorted(linked - records, key=lambda p: p.as_posix()):
        issues.append(f"{spec.index_rel} lists {stale}, but that {spec.kind} file is missing")
    return issues


def index_problems(root: Path, only_dirs: set[str] | None = None) -> list[str]:
    issues: list[str] = []
    for spec in discover_collections(root):
        if only_dirs and spec.rel_dir.as_posix() not in only_dirs:
            continue
        issues.extend(_audit_one(root, spec))
    return issues


def sync_indexes(
    root: Path, only_dirs: set[str] | None = None, force: bool = False
) -> tuple[list[Path], list[Path]]:
    """Regenerate managed index.md tables in A-Z order while protecting custom handwritten indexes."""
    updated: list[Path] = []
    protected: list[Path] = []
    for spec in discover_collections(root):
        if only_dirs and spec.rel_dir.as_posix() not in only_dirs:
            continue
        records = _scan_records(root, spec)
        index_file = root / spec.index_rel
        if not records and not index_file.is_file():
            continue
        index_file.parent.mkdir(parents=True, exist_ok=True)
        if not index_file.is_file():
            index_file.write_text(_build_full_index(root, spec, records), encoding="utf-8")
            updated.append(index_file)
            continue

        current = index_file.read_text(encoding="utf-8")
        has_valid_markers = (
            BLOCK_BEGIN in current
            and BLOCK_END in current
            and current.index(BLOCK_END) > current.index(BLOCK_BEGIN) + len(BLOCK_BEGIN)
        )
        if has_valid_markers:
            start_pos = current.index(BLOCK_BEGIN) + len(BLOCK_BEGIN)
            end_pos = current.index(BLOCK_END, start_pos)
            candidate = current[:start_pos] + "\n" + _build_table(root, spec, records) + current[end_pos:]
        elif force:
            candidate = _build_full_index(root, spec, records)
        elif not _audit_one(root, spec):
            # Already complete and accurate: leave custom prose/columns untouched.
            continue
        elif _is_plain_generated_table(current, root, spec):
            candidate = _build_full_index(root, spec, records)
        else:
            protected.append(index_file)
            continue

        if candidate != current:
            index_file.write_text(candidate, encoding="utf-8")
            updated.append(index_file)
    return updated, protected


def _git_worktree_and_common_dir(probe_path: Path) -> tuple[Path | None, Path | None]:
    cur = probe_path
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    if cur.is_file():
        cur = cur.parent
    cur = cur.resolve()
    while True:
        dot_git = cur / ".git"
        if dot_git.is_dir():
            return cur, dot_git
        if dot_git.is_file():
            try:
                raw = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                raw = ""
            if raw.startswith("gitdir:"):
                gd_raw = raw.split(":", 1)[1].strip()
                gd = Path(gd_raw)
                if not gd.is_absolute():
                    gd = (cur / gd).resolve()
                cd_f = gd / "commondir"
                if cd_f.is_file():
                    try:
                        cd_raw = cd_f.read_text(encoding="utf-8", errors="replace").strip()
                        if cd_raw:
                            cd = Path(cd_raw)
                            if not cd.is_absolute():
                                cd = (gd / cd).resolve()
                            if cd.is_dir():
                                return cur, cd
                    except OSError:
                        pass
                if gd.is_dir():
                    return cur, gd
        if cur == cur.parent:
            return None, None
        cur = cur.parent


def _receipts_dir_and_key(index_file: Path) -> tuple[Path, str]:
    wt_root, cdir = _git_worktree_and_common_dir(index_file.parent)
    res = index_file.resolve()
    if cdir is not None and wt_root is not None:
        try:
            key = res.relative_to(wt_root.resolve()).as_posix()
        except ValueError:
            key = str(res)
        return cdir / "spec-merge-receipts", key
    env_dir = os.environ.get("TOOLKIT_SPEC_RECEIPTS_DIR", "").strip()
    rdir = Path(env_dir) if env_dir else Path(f"/tmp/toolkit-spec-merge-{os.getuid()}")
    return rdir, str(res)


def _record_index_receipts(root: Path, only_dirs: set[str] | None = None) -> None:
    grouped: dict[Path, dict[str, object]] = {}
    for spec in discover_collections(root):
        if not spec.nested_spec:
            continue
        if only_dirs and spec.rel_dir.as_posix() not in only_dirs:
            continue
        folder = root / spec.rel_dir
        index_file = root / spec.index_rel
        if not index_file.is_file():
            continue
        try:
            idx_sha = hashlib.sha256(index_file.read_bytes()).hexdigest()
            rows = [
                (rel.as_posix(), hashlib.sha256((folder / rel).read_bytes()).hexdigest())
                for rel in _scan_records(root, spec)
            ]
            sp_dig = hashlib.sha256("".join(f"{r}:{h}\n" for r, h in rows).encode("utf-8")).hexdigest()
            rdir, idx_key = _receipts_dir_and_key(index_file)
            rec_path = rdir / "_index_receipts.json"
            grouped.setdefault(rec_path, {})[f"{idx_key}:{idx_sha}:{sp_dig}"] = True
        except OSError:
            continue
    for rec_path, updates in grouped.items():
        try:
            rec_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            print(f"check_indexes: warning: could not write receipt {rec_path}: {exc}", file=sys.stderr)
            continue
        lock_fd: int | None = None
        try:
            if fcntl is not None:
                lock_fd = os.open(str(rec_path.with_suffix(".lock")), os.O_CREAT | os.O_RDWR, 0o600)
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
            cur: dict[str, object] = {}
            if rec_path.is_file():
                try:
                    loaded = json.loads(rec_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        cur = loaded
                except (OSError, json.JSONDecodeError):
                    cur = {}
            cur.update(updates)
            tmp = rec_path.with_name(f".{rec_path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, rec_path)
        except OSError as exc:
            print(f"check_indexes: warning: could not write receipt {rec_path}: {exc}", file=sys.stderr)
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit or sync collection index.md files.")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="repository root (default: cwd)")
    parser.add_argument("--sync", action="store_true", help="regenerate managed index.md tables sorted A-Z")
    parser.add_argument("--collection", action="append", default=[], help="restrict to collection dir(s), e.g. specs or docs/adr")
    parser.add_argument("--force", action="store_true", help="overwrite custom non-marked index.md files during --sync")
    opts = parser.parse_args(argv)
    only_dirs = {PurePosixPath(c).as_posix().strip("/") for c in opts.collection} if opts.collection else None
    if opts.sync:
        written, skipped = sync_indexes(opts.root, only_dirs=only_dirs, force=opts.force)
        for p in written:
            print(f"synced {p}")
        for p in skipped:
            print(
                f"skipped custom index {p} (add {BLOCK_BEGIN}...{BLOCK_END} markers or pass --force)",
                file=sys.stderr,
            )
    problems = index_problems(opts.root, only_dirs=only_dirs)
    for item in problems:
        print(item, file=sys.stderr)
    if not problems:
        _record_index_receipts(opts.root, only_dirs=only_dirs)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
