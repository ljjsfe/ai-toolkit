#!/usr/bin/env python3
"""Zero-dependency validator and merger for `spec` change packages (no CLI needed).

Usage:
  spec_check.py init [--dir specs|openspec] [--root <dir>]    # initialize managed specs/changes layout
  spec_check.py validate <changes/slug> [--require-signoff] [--repo-root <dir>]
  spec_check.py merge <changes/slug> --specs <specs-root>    # plan every capability; print the plan
  spec_check.py merge <changes/slug> --specs <specs-root> --write [--retire <capability> ...]
  spec_check.py audit <specs-root | spec.md ...>             # living specs: structure, no changelog
  spec_check.py overlap <changes-root> [--no-worktrees]      # detect active change & worktree collisions
  spec_check.py drift <changes/slug> [--specs <dir>] [--git-base <ref>] [--repo-root <dir>]
  spec_check.py status [--root <dir>] [--no-worktrees] [--json]  # concise repo status for HUDs/CI

`merge` is all-or-nothing: every capability is planned in memory first and nothing is written
unless all of them apply cleanly. Operation order is RENAMED, REMOVED, MODIFIED, ADDED. A merge
aborts when a target is missing, a rename target exists, a header matches only after ignoring case
or spacing, a MODIFIED block lacks a scenario the living spec has, or a REMOVED would retire a
capability not named with --retire.

To drop one scenario from a requirement, list it inside the MODIFIED block as
`<!-- removed scenario: <exact scenario name> — <reason> -->`. The merge then allows that scenario
to be missing and leaves the marker out of the living spec. It aborts if the marker has no reason,
names a scenario the living requirement lacks, or names one the block still contains.

`validate` also checks tasks.md (every task a checkbox; a list item that opens with a task ID
such as `- 1.2 ...` but has no checkbox is an error; a numbered task ID sits in its own `## N.`
group, and every task ID appears once in the file) and fails a `## Purpose` that opens with TBD or TODO; `audit`
applies the same Purpose rule to living specs. These are errors by toolkit policy (OpenSpec
reports them as warnings).
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
from functools import lru_cache
import hashlib
import json
import os
import posixpath
import re
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

DELTA_HEADER_RE = re.compile(r"^##\s+(ADDED|MODIFIED|REMOVED|RENAMED)\s+Requirements\s*$", re.I)
REQ_RE = re.compile(r"^###\s+Requirement:\s*(.+?)(?:\s+#+)?\s*$")
SCENARIO_RE = re.compile(r"^####\s+Scenario:\s*(.+?)(?:\s+#+)?\s*$")
REMOVED_REASON_RE = re.compile(r"\*\*Reason\*\*\s*:\s*\S", re.I)
FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})")
BULLET_SCENARIO_RE = re.compile(r"^\s*[-*]\s+(\*\*)?Scenario\b", re.I)
RENAME_RE = re.compile(r"^\s*[-*]\s*(FROM|TO):\s*`?\s*(?:###\s+Requirement:\s*)?(.+?)\s*`?\s*$", re.I)
REQ_ID_RE = re.compile(r"\[REQ-[A-Z0-9-]+\]")
DEC_ID_RE = re.compile(r"\[DEC-[A-Z0-9-]+\]")
_FP_PATH_CHARS = r"\w./@()+\[\]$*-"
_FP_TAG_WRAP = r"(?:\*{1,2}|_{1,2}|`)?"
FILE_OP_PREFIX_RE = re.compile(
    rf"{_FP_TAG_WRAP}\[(Create|Modify|Delete)\]{_FP_TAG_WRAP}\s*(?::|—|–|-|\|)?\s*(?:`([^`\n]+)`|([{_FP_PATH_CHARS}]+))",
    re.I,
)
FILE_OP_SUFFIX_RE = re.compile(
    rf"(?:`([^`\n]+)`\s*(?::|—|–|-|\|)?\s*|([{_FP_PATH_CHARS}]+)(?:\s+(?:(?::|—|–|-|\|)\s*)?|\s*(?::|—|–|-|\|)\s*)){_FP_TAG_WRAP}\[(Create|Modify|Delete)\]{_FP_TAG_WRAP}",
    re.I,
)
_TABLE_OP_CELL_RE = re.compile(rf"^{_FP_TAG_WRAP}\[?(Create|Modify|Delete)\]?{_FP_TAG_WRAP}$", re.I)
_MD_LINK_RE = re.compile(r"\[([^\]\n]+)\]\(([^)\s\n]+)\)")
_FILE_OP_CONT_RE = re.compile(
    rf"^\s*(?:,|&|\band\b)\s*(?:`([^`\n]+)`|([{_FP_PATH_CHARS}]+))",
    re.I,
)
_EXTENSIONLESS_FILES = frozenset({
    "dockerfile", "makefile", "gemfile", "rakefile", "procfile",
    "justfile", "brewfile", "vagrantfile", "caddyfile", "containerfile",
    "license", "readme", "changelog",
})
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
EPHEMERAL_CACHE_DIRS = frozenset({
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".tox", ".nox", ".cache", "htmlcov", ".nyc_output",
    ".venv", "venv", "node_modules",
    ".next", ".nuxt", ".svelte-kit", ".parcel-cache", ".turbo", ".eggs",
})
ROOT_BUILD_ARTIFACT_DIRS = frozenset({"dist", "build", "out", "target", "coverage"})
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
    r"^(?:results|test[-_]?results|pytest[-_]?out|test[-_]?out|out|output|stdout|stderr|benchmark|profile)[^/]*\.txt$",
    re.I,
)
TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:test_[^/]+|[^/]+_test\.[^/]+|[^/]+\.(?:test|spec)\.[^/]+|[A-Za-z0-9_]+(?:Test|Tests|IT|Spec)\.[^/]+)$",
)
STRUCTURAL_BOUNDARY_RE = re.compile(
    r"(?:^|/)migrations/|\.sql$|(?:^|/)schema\.[^/]+$|\.tf(?:\.json|vars)?$|(?:^|/)Dockerfile[^/]*$|(?:^|/)\.github/workflows/",
    re.I,
)
STRUCTURAL_BOUNDARY_WILDCARD_RE = re.compile(
    r"(?:^|/)migrations(?:/|$)|\.sql$|(?:^|/)schema(?:\.[^/]+|\*)$|\.tf(?:\.json|vars)?$|(?:^|/)Dockerfile[^/]*$|(?:^|/)\.github/workflows(?:/|$)",
    re.I,
)
LIVING_SPEC_PATH_RE = re.compile(
    r"^(?:openspec/)?specs/(?!changes(?:/|$)).+/spec\.md$"
)
UNCHECKED_BOX_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[[^xX\]]\]\s*(.*)$")
CHECKED_BOX_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[[xX]\]\s*(.*)$")
ESCALATE_RE = re.compile(r"\bESCALATE\b")
VALID_PHASES = ("draft", "parked", "planning", "approved", "implementing", "verified")
NORMATIVE_RE = re.compile(r"\b(SHALL|MUST)\b")
# Changelog wording only; a bare date can be legitimate scenario data, so it is not flagged.
CHANGELOG_RE = re.compile(r"\b(added|changed|removed|updated|introduced|deprecated) (in|on|by) (v?\d|pr\b|#|change\b)"
                          r"|\bsince v\d|\bPR #\d+", re.I)
MIN_WHY, MAX_WHY, MAX_REQ_CHARS, MAX_DELTAS = 50, 1000, 500, 10
MAX_DELTAS_HARD = 24
MAX_CAPABILITIES_SOFT = 3
MAX_CAPABILITIES_HARD = 4
MAX_AGE_DAYS_SOFT = 7
MAX_AGE_DAYS_HARD = 14
# A task is a list item carrying a checkbox: `- [ ]`, `* [x]`, `1. [ ]`, `+ [~]`.
TASK_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[\s*[^\]\s]?\s*\]\s*(.*)$")
LIST_ITEM_RE = re.compile(r"^\s{0,3}(?:[-*+]|\d{1,9}[.)])\s+\S")
GROUP_HEADING_RE = re.compile(r"^ {0,3}##(?!#)\s*(?:(\d+)\.(?:\s|$))?")
TASK_ID_RE = re.compile(r"^(\d+(?:\.\d+)+[A-Za-z]*)(?=\s|$)")
LIST_ITEM_BODY_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s+(.*)$")
# Inside a MODIFIED block: `<!-- removed scenario: <name> — <reason> -->` (em/en dash or --).
REMOVED_SCENARIO_RE = re.compile(r"^\s*<!--\s*removed scenario:\s*(.+?)\s+(?:—|–|--)\s+(\S.*?)\s*-->\s*$", re.I)
REMOVED_SCENARIO_ANY_RE = re.compile(r"<!--\s*removed scenario\b", re.I)
# A Purpose nobody wrote: TBD/TODO opening it. In capitals it is the marker whatever follows;
# in any other case only when punctuation or the line end follows, so Spanish "Todo el..." passes.
PLACEHOLDER_SHOUTED_RE = re.compile(r"^(?:TBD|TODO)(?![^\W_]|_)")
PLACEHOLDER_PUNCT_RE = re.compile(r"^(?:tbd|todo)(?![^\W_]|_)(?=[ \t]*(?:$|[:\-–—.,;()\[\]{}]))", re.I)


def norm(name: str) -> str:
    return re.sub(r"\s+", " ", name).strip().casefold()


# --- parsing --------------------------------------------------------------------------------

def _strip_closing_hashes(title: str) -> str:
    return re.sub(r"\s+#+\s*$", "", title).strip()


def strip_fences(lines: list[str]) -> list[str]:
    """Blank out fenced code (respecting fence length) and HTML comments (except removal markers)."""
    out: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    in_comment = False
    for ln in lines:
        if fence_char is not None:
            m_close = re.match(rf"^\s*{re.escape(fence_char)}{{{fence_len},}}\s*$", ln)
            if m_close:
                fence_char = None
                fence_len = 0
            out.append("")
            continue
        m_open = FENCE_OPEN_RE.match(ln)
        if m_open:
            tok = m_open.group(1)
            fence_char, fence_len = tok[0], len(tok)
            out.append("")
            continue
        if in_comment:
            if "-->" in ln:
                in_comment = False
            out.append("")
            continue
        unquoted_ln = re.sub(r"`[^`]*`", "", ln)
        if "<!--" in unquoted_ln and not REMOVED_SCENARIO_ANY_RE.search(ln):
            before, _, after = ln.partition("<!--")
            if "-->" in after:
                _, _, tail = after.partition("-->")
                out.append(before + tail)
            else:
                in_comment = True
                out.append(before)
            continue
        out.append(ln)
    return out


@dataclass
class Block:
    name: str
    lines: list[str]          # the whole block, header included, trailing blank lines trimmed
    line_no: int

    @property
    def scenarios(self) -> list[str]:
        return [m.group(1) for ln in strip_fences(self.lines) if (m := SCENARIO_RE.match(ln))]

    @property
    def removed_scenarios(self) -> list[str]:
        """Scenario names this block drops on purpose, from well-formed removal markers."""
        return [m.group(1) for ln in self.lines if (m := REMOVED_SCENARIO_RE.match(ln))]

    def without_markers(self) -> list[str]:
        """Block lines with removal markers (and the blank line each leaves behind) taken out."""
        out: list[str] = []
        skip_blank = False
        for ln in self.lines:
            if REMOVED_SCENARIO_ANY_RE.search(ln):
                skip_blank = not out or not out[-1].strip()
                continue
            if skip_blank and not ln.strip():
                skip_blank = False
                continue
            skip_blank = False
            out.append(ln)
        return out

    @property
    def statement(self) -> str:
        body = []
        for ln in self.without_markers()[1:]:
            if SCENARIO_RE.match(ln):
                break
            body.append(ln)
        return " ".join(x.strip() for x in body if x.strip())

    def canonical_body(self) -> list[str]:
        """Normalized body lines (without removal markers or blank-line differences) including scenario bodies."""
        return [re.sub(r"\s+", " ", ln.strip()) for ln in self.without_markers()[1:] if ln.strip()]


@dataclass
class Doc:
    path: Path
    preamble: list[str] = field(default_factory=list)                 # lines before the first ## section
    sections: list[tuple[str, list[str], int]] = field(default_factory=list)  # (heading, lines, line_no)

    def section(self, title: str) -> list[str] | None:
        for h, body, _ in self.sections:
            if h.lower() == title.lower():
                return body
        return None


def parse_doc_text(raw_text: str, path: Path) -> Doc:
    raw = raw_text.splitlines()
    offset = 0
    if raw and raw[0].strip() == "---" and "---" in [ln.strip() for ln in raw[1:]]:
        end_fm = [ln.strip() for ln in raw[1:]].index("---") + 1
        offset = end_fm + 1
        raw = raw[offset:]
    lines = strip_fences(raw)
    doc = Doc(path)
    cur: list[str] | None = None
    for i, (ln, orig) in enumerate(zip(lines, raw), offset + 1):
        if ln.startswith("## "):
            cur = []
            doc.sections.append((_strip_closing_hashes(ln[3:]), cur, i))
        elif cur is None:
            if ln.startswith("# "):
                doc.preamble.append("# " + _strip_closing_hashes(ln[2:]))
            else:
                doc.preamble.append(orig)
        else:
            cur.append(orig)
    return doc


def parse_doc(path: Path) -> Doc:
    return parse_doc_text(path.read_text(encoding="utf-8"), path)


def parse_blocks(body: list[str], first_line: int) -> tuple[list[Block], list[tuple[int, str]]]:
    """Split a section body into requirement blocks; also return stray non-blank lines before the first."""
    blocks: list[Block] = []
    stray: list[tuple[int, str]] = []
    fenced_view = strip_fences(body)
    cur: Block | None = None
    for i, (ln, orig) in enumerate(zip(fenced_view, body)):
        m = REQ_RE.match(ln)
        if m:
            cur = Block(m.group(1), [orig], first_line + i + 1)
            blocks.append(cur)
        elif cur is not None:
            cur.lines.append(orig)
        elif orig.strip():
            stray.append((first_line + i + 1, orig))
    for b in blocks:
        while b.lines and not b.lines[-1].strip():
            b.lines.pop()
    return blocks, stray


def parse_renames(body: list[str]) -> tuple[list[tuple[str, str]], list[str]]:
    pairs, errors, pending = [], [], None
    for ln in body:
        m = RENAME_RE.match(ln)
        if not m:
            continue
        side, name = m.group(1).upper(), m.group(2).strip()
        if side == "FROM":
            if pending is not None:
                errors.append(f'RENAMED FROM "{pending}" has no matching TO line')
            pending = name
        else:
            if pending is None:
                errors.append(f'RENAMED TO "{name}" has no matching FROM line')
            else:
                pairs.append((pending, name))
                pending = None
    if pending is not None:
        errors.append(f'RENAMED FROM "{pending}" has no matching TO line')
    return pairs, errors


@dataclass
class Delta:
    capability: str
    path: Path
    purpose: list[str] | None
    added: list[Block] = field(default_factory=list)
    modified: list[Block] = field(default_factory=list)
    removed: list[Block] = field(default_factory=list)
    renamed: list[tuple[str, str]] = field(default_factory=list)


def parse_delta_text(text: str, path: Path, capability: str, errors: list[str], warnings: list[str]) -> Delta:
    doc = parse_doc_text(text, path)
    delta = Delta(capability, path, doc.section("Purpose"))
    rel = f"specs/{capability}/spec.md"
    seen_delta = False
    for heading, body, line_no in doc.sections:
        m = DELTA_HEADER_RE.match("## " + heading)
        if not m:
            if heading.lower() != "purpose":
                blocks, _ = parse_blocks(body, line_no)
                for b in blocks:
                    errors.append(f'{rel}:{b.line_no}: requirement "{b.name}" sits under "## {heading}", '
                                  "which is not a delta section, so a merge would ignore it")
            continue
        seen_delta = True
        kind = m.group(1).upper()
        if kind == "RENAMED":
            pairs, errs = parse_renames(body)
            delta.renamed.extend(pairs)
            errors.extend(f"{rel}: {e}" for e in errs)
            continue
        blocks, stray = parse_blocks(body, line_no)
        for ln_no, stray_txt in stray:
            warnings.append(f"{rel}:{ln_no}: text before the first requirement in {kind} is not merged: {stray_txt.strip()[:60]!r}")
        getattr(delta, kind.lower()).extend(blocks)
    if not seen_delta:
        errors.append(f"{rel}: no delta sections (## ADDED/MODIFIED/REMOVED/RENAMED Requirements)")
    return delta


def parse_delta(path: Path, capability: str, errors: list[str], warnings: list[str]) -> Delta:
    return parse_delta_text(path.read_text(encoding="utf-8"), path, capability, errors, warnings)


# --- validate -------------------------------------------------------------------------------

def find_deltas(change: Path, errors: list[str]) -> list[tuple[str, Path]]:
    root = change / "specs"
    out = []
    if not root.is_dir():
        return out
    for f in sorted(root.rglob("*.md")):
        rel = f.relative_to(root)
        if f.name != "spec.md" or len(rel.parts) < 2:
            errors.append(f"specs/{rel}: a delta must be specs/<capability-path>/spec.md; this file is ignored")
            continue
        out.append(("/".join(rel.parts[:-1]), f))
    return out


def purpose_is_placeholder(purpose: list[str]) -> bool:
    """True when a `## Purpose` opens with a TBD/TODO marker rather than written prose."""
    prose = "\n".join(strip_fences(purpose)).strip()
    return bool(PLACEHOLDER_SHOUTED_RE.match(prose) or PLACEHOLDER_PUNCT_RE.match(prose))


def check_tasks(path: Path, label: str = "tasks.md") -> list[str]:
    """tasks.md must hold checkboxes, and numbered task IDs must sit in their own `## N.` group once."""
    errors: list[str] = []
    raw = path.read_text(encoding="utf-8").splitlines()
    lines = strip_fences(raw)
    in_comment = False
    visible: list[tuple[int, str]] = []
    for i, ln in enumerate(lines, 1):
        if in_comment:
            in_comment = "-->" not in ln
            continue
        if ln.lstrip().startswith("<!--"):
            in_comment = "-->" not in ln[ln.index("<!--") + 4:]
            continue
        visible.append((i, ln))
    tasks = [(i, m.group(1)) for i, ln in visible if (m := TASK_RE.match(ln))]
    if not tasks:
        first = next((i for i, ln in visible if LIST_ITEM_RE.match(ln)), None)
        where = f"{label}:{first}" if first else label
        errors.append(f"{where}: no task is a checkbox, so progress counts 0 tasks and nothing reads as "
                      'unfinished; write each task as "- [ ] 1.1 <behaviour delivered>"')
        return errors
    task_lines = dict(tasks)
    for i, ln in visible:
        if i in task_lines or not (m := LIST_ITEM_BODY_RE.match(ln)):
            continue
        if (tid := TASK_ID_RE.match(m.group(1))):
            errors.append(f'{label}:{i}: task "{tid.group(1)}" is a list item without a checkbox, so progress '
                          f'never counts it; write "- [ ] {tid.group(1)} ..."')
    group: str | None = None
    seen: dict[str, int] = {}
    for i, ln in visible:
        if (g := GROUP_HEADING_RE.match(ln)) and ln.lstrip().startswith("##"):
            group = g.group(1)
            continue
        if i not in task_lines:
            continue
        m = TASK_ID_RE.match(task_lines[i])
        if not m:
            continue
        tid = m.group(1)
        lead = tid.split(".")[0].lstrip("0") or "0"
        if group is not None and lead != (group.lstrip("0") or "0"):
            errors.append(f'{label}:{i}: task "{tid}" sits under group {group} but its number points to '
                          f"group {tid.split('.')[0]}; move or renumber it")
        if tid in seen:
            errors.append(f'{label}:{i}: task ID "{tid}" is duplicated (first on line {seen[tid]})')
        else:
            seen[tid] = i
    return errors


def parse_simple_yaml_text(raw_text: str) -> dict[str, object]:
    """Parse flat key: value YAML (stdlib only, exact-case keys) for .openspec.yaml / openspec/config.yaml."""
    data: dict[str, object] = {}
    for raw in raw_text.splitlines():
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


def _parse_simple_yaml(path: Path) -> dict[str, object]:
    """Parse flat key: value YAML (stdlib only) for .openspec.yaml / openspec/config.yaml."""
    return parse_simple_yaml_text(path.read_text(encoding="utf-8", errors="replace"))


def _task_files(change: Path) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    tasks_md = change / "tasks.md"
    if tasks_md.is_file():
        out.append(("tasks.md", tasks_md))
    tickets_dir = change / "ai-hero" / "tickets"
    if tickets_dir.is_dir():
        for p in sorted(tickets_dir.glob("*.md")):
            out.append((f"ai-hero/tickets/{p.name}", p))
    return out


def _norm_repo_rel(raw: str) -> str:
    s = unicodedata.normalize("NFC", raw.replace("\\", "/"))
    norm_p = posixpath.normpath(s)
    while norm_p.startswith("./"):
        norm_p = norm_p[2:]
    return norm_p


def is_structural_boundary(rel_path: str) -> bool:
    return bool(STRUCTURAL_BOUNDARY_RE.search(_norm_repo_rel(rel_path)))


def is_structural_boundary_pattern(pattern: str) -> bool:
    norm_p = _norm_repo_rel(pattern)
    if STRUCTURAL_BOUNDARY_RE.search(norm_p) or STRUCTURAL_BOUNDARY_WILDCARD_RE.search(norm_p):
        return True
    segs = [s for s in norm_p.split("/") if s]
    for seg in segs[:-1]:
        if seg not in ("*", "**") and "migration" in seg.lower():
            return True
    if segs:
        last = segs[-1]
        low = last.lower()
        if last not in ("*", "**"):
            if (
                re.search(r"\.sql(?:\*|$)", low)
                or re.search(r"\.tf(?:\.json|vars)?(?:\*|$)", low)
                or "dockerfile" in low
                or re.match(r"^schema(?:[.*].*|\*.*)$", low)
            ):
                return True
    return False


def _git_index_sig(repo_root: Path) -> int:
    try:
        cur = repo_root.resolve()
        while True:
            ge = cur / ".git"
            if ge.is_dir():
                st = (ge / "index").stat()
                return st.st_mtime_ns ^ (st.st_size << 1)
            if ge.is_file():
                txt = ge.read_text(encoding="utf-8", errors="replace").strip()
                if txt.startswith("gitdir:"):
                    gd = Path(txt.split(":", 1)[1].strip())
                    gd = gd if gd.is_absolute() else (cur / gd)
                    st = (gd / "index").stat()
                    return st.st_mtime_ns ^ (st.st_size << 1)
                return 0
            if cur.parent == cur:
                return 0
            cur = cur.parent
    except OSError:
        return 0


@lru_cache(maxsize=16)
def _git_tracked_files_cached(rr_str: str, idx_sig: int) -> frozenset[str] | None:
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


def _is_git_tracked_rel(repo_root: Path | None, norm_p: str) -> bool:
    if repo_root is None or not norm_p:
        return False
    try:
        rr = repo_root.resolve()
    except OSError:
        rr = repo_root
    tracked = _git_tracked_files_cached(str(rr), _git_index_sig(rr))
    if tracked is not None:
        return _norm_repo_rel(norm_p) in tracked
    out = _git_output(repo_root, ["ls-files", "--", norm_p])
    return bool(out and out.strip())


def is_ephemeral_artifact(rel_path: str, repo_root: Path | None = None) -> bool:
    """True for cache/coverage/test-report/OS artifacts that must never count as production source or UNASKED drift.

    Ambiguous build/output names (`dist`, `build`, `out`, `target`, `coverage`) only match at repo/package root
    (never inside `src/build/...`) and never match structural boundaries or git-tracked source files.
    """
    norm_p = _norm_repo_rel(rel_path)
    if is_structural_boundary(norm_p):
        return False
    parts = [p for p in norm_p.split("/") if p]
    if any(p in EPHEMERAL_CACHE_DIRS or p.endswith(".egg-info") for p in parts):
        return True
    is_root_build = bool(
        (parts and parts[0] in ROOT_BUILD_ARTIFACT_DIRS)
        or (len(parts) >= 3 and parts[0] in ("packages", "apps", "services", "modules", "libs") and parts[2] in ROOT_BUILD_ARTIFACT_DIRS)
    )
    if is_root_build and not _is_git_tracked_rel(repo_root, norm_p):
        return True
    base = posixpath.basename(norm_p)
    if EPHEMERAL_ARTIFACT_BASENAME_RE.match(base):
        return True
    low = norm_p.lower()
    if low.endswith((".pyc", ".pyo")):
        return True
    is_bin_art = low.endswith(UNTRACKED_ARTIFACT_SUFFIXES)
    is_rep_art = bool(UNTRACKED_REPORT_BASENAME_RE.match(base)) and not any(p.lower() in _SOURCE_TREE_DIRS for p in parts[:-1])
    is_media_art = low.endswith(_UNTRACKED_MEDIA_TEST_SUFFIXES) and not any(p.lower() in _NON_TEST_ASSET_DIRS for p in parts[:-1])
    if (is_bin_art or is_rep_art or is_media_art) and not _is_git_tracked_rel(repo_root, norm_p):
        return True
    return False


def _is_test_dir_path(low: str) -> bool:
    if TEST_DIR_SEG_RE.search(low):
        return True
    parts = [p for p in low.split("/")[:-1] if p]
    if "fixtures" in parts:
        idx = parts.index("fixtures")
        return not any(p in _SOURCE_TREE_DIRS for p in parts[:idx])
    return False


def is_production_source(rel_path: str, allow_companion_configs: bool = True, repo_root: Path | None = None) -> bool:
    norm_p = _norm_repo_rel(rel_path)
    if norm_p.startswith(("/tmp/", "/private/tmp/")):
        return False
    low = norm_p.lower()
    if low.startswith(NON_PROD_PREFIXES) or f"{low}/".startswith(NON_PROD_PREFIXES):
        parts0 = low.split("/", 1)[0]
        if parts0 not in ROOT_BUILD_ARTIFACT_DIRS or not _is_git_tracked_rel(repo_root, norm_p):
            return False
    if is_ephemeral_artifact(norm_p, repo_root=repo_root):
        return False
    if _is_test_dir_path(low) or _is_test_dir_path(f"{low}/") or low.endswith(SNAPSHOT_SUFFIXES):
        return False
    if low.endswith(DOC_SUFFIXES) or low.endswith(BACKUP_SUFFIXES):
        return False
    base = posixpath.basename(norm_p)
    if CAPTURE_TXT_BASENAME_RE.match(base):
        return False
    if allow_companion_configs and (low.endswith(".lock") or base.lower() in COMPANION_CONFIG_BASENAMES):
        return False
    return not TEST_FILE_RE.search(norm_p)


def is_file_plan_glob(pattern: str) -> bool:
    return "*" in pattern


def validate_file_plan_pattern(pattern: str) -> str | None:
    """Validate controlled File Plan granularity: exact paths or depth >= 2 narrow globs (never on structural boundaries)."""
    norm_p = _norm_repo_rel(pattern)
    if not is_file_plan_glob(norm_p):
        return None
    if is_structural_boundary_pattern(norm_p):
        return (
            "structural boundary files (migrations/, *.sql, schema.*, *.tf, Dockerfile*, "
            ".github/workflows/*) forbid wildcards; declare exact paths"
        )
    segs = [s for s in norm_p.split("/") if s]
    static_depth = 0
    for seg in segs:
        if "*" in seg:
            break
        static_depth += 1
    if static_depth < 2:
        return (
            "broad wildcard forbidden; narrow globs require at least 2 static path segments "
            "(e.g. `src/orders/*.py` or `pkg/sub/**`)"
        )
    return None


@lru_cache(maxsize=256)
def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    segs = pattern.split("/")
    parts: list[str] = ["^"]
    for i, seg in enumerate(segs):
        if seg == "**":
            if i == len(segs) - 1:
                parts.append(".+" if i > 0 else ".*")
            else:
                parts.append("(?:.+/)?")
        else:
            parts.append("[^/]*".join(re.escape(p) for p in seg.split("*")))
            if i < len(segs) - 1:
                parts.append("/")
    parts.append("$")
    return re.compile("".join(parts))


def file_plan_matches(rel_path: str, declared: set[str] | list[str] | tuple[str, ...]) -> bool:
    """True when `rel_path` matches an exact File Plan path or valid narrow glob (wildcards never match structural boundaries)."""
    norm_p = _norm_repo_rel(rel_path)
    norm_declared = {_norm_repo_rel(d) for d in declared if d}
    if norm_p in norm_declared:
        return True
    if is_structural_boundary(norm_p):
        return False
    for pat in norm_declared:
        if is_file_plan_glob(pat) and validate_file_plan_pattern(pat) is None and _glob_to_regex(pat).match(norm_p):
            return True
    return False


def _seg_overlap(a: str, b: str) -> bool:
    """Exact DFA intersection check for two single-segment `*` wildcard patterns."""
    la, lb = len(a), len(b)
    memo: dict[tuple[int, int], bool] = {}

    def dfs(i: int, j: int) -> bool:
        if (i, j) in memo:
            return memo[(i, j)]
        if i == la and j == lb:
            res = True
        else:
            res = False
            if i < la and a[i] == "*":
                if dfs(i + 1, j) or (j < lb and b[j] != "*" and dfs(i, j + 1)):
                    res = True
            if not res and j < lb and b[j] == "*":
                if dfs(i, j + 1) or (i < la and a[i] != "*" and dfs(i + 1, j)):
                    res = True
            if not res and i < la and j < lb and a[i] != "*" and b[j] != "*" and a[i] == b[j]:
                res = dfs(i + 1, j + 1)
        memo[(i, j)] = res
        return res

    return dfs(0, 0)


def _expand_glob_segs(pattern: str) -> list[str]:
    segs = [s for s in _norm_repo_rel(pattern).split("/") if s]
    if segs and segs[-1] == "**":
        segs = segs[:-1] + ["**", "*"]
    return segs


def file_plan_patterns_overlap(p1: str, p2: str) -> bool:
    """Bidirectional collision check between exact paths and/or narrow globs."""
    n1, n2 = _norm_repo_rel(p1), _norm_repo_rel(p2)
    g1, g2 = is_file_plan_glob(n1), is_file_plan_glob(n2)
    if not g1 and not g2:
        return n1 == n2
    # Wildcards never match structural boundary files at runtime, so a glob and an exact structural path do not collide.
    if g1 and not g2 and is_structural_boundary(n2):
        return False
    if g2 and not g1 and is_structural_boundary(n1):
        return False
    s1, s2 = _expand_glob_segs(n1), _expand_glob_segs(n2)
    l1, l2 = len(s1), len(s2)
    memo: dict[tuple[int, int], bool] = {}

    def dfs(i: int, j: int) -> bool:
        if (i, j) in memo:
            return memo[(i, j)]
        if i == l1 and j == l2:
            res = True
        else:
            res = False
            if i < l1 and s1[i] == "**":
                if dfs(i + 1, j) or (j < l2 and s2[j] != "**" and dfs(i, j + 1)):
                    res = True
            if not res and j < l2 and s2[j] == "**":
                if dfs(i, j + 1) or (i < l1 and s1[i] != "**" and dfs(i + 1, j)):
                    res = True
            if not res and i < l1 and j < l2 and s1[i] != "**" and s2[j] != "**" and _seg_overlap(s1[i], s2[j]):
                res = dfs(i + 1, j + 1)
        memo[(i, j)] = res
        return res

    return dfs(0, 0)


def _unwrap_md_links(line: str) -> str:
    """Replace Markdown file links `[label](src/foo.py)` with backticked target paths."""
    def _rep(m: re.Match[str]) -> str:
        lbl = m.group(1).strip()
        tgt = m.group(2).strip()
        if lbl.lower() in ("create", "modify", "delete"):
            return m.group(0)
        if tgt.startswith(("http://", "https://", "mailto:", "#")):
            return m.group(0)
        return f"`{tgt}`"
    return _MD_LINK_RE.sub(_rep, line)


def _clean_file_plan_path(raw: str, quoted: bool = False) -> str | None:
    s = unicodedata.normalize("NFC", raw.strip().strip("`'\"").rstrip(",;:").replace("\\", "/"))
    while s.endswith(")") and s.count(")") > s.count("("):
        s = s[:-1]
    while s.endswith("]") and s.count("]") > s.count("["):
        s = s[:-1]
    if not quoted:
        if len(s) > 4 and s.startswith("**") and s.endswith("**") and not s.startswith("**/") and not s.endswith("/**"):
            s = s[2:-2]
        elif len(s) > 2 and s.startswith("*") and s.endswith("*") and "*" not in s[1:-1]:
            s = s[1:-1]
        elif len(s) > 2 and s.endswith("**") and not s.endswith("/**") and not set(s) <= {"*"}:
            s = s[:-2]
    s = s.rstrip(".")
    if not s or s.startswith(("http://", "https://")) or re.fullmatch(r"\d+(?:\.\d+)+[A-Za-z]*", s):
        return None
    norm_p = posixpath.normpath(s)
    while norm_p.startswith("./"):
        norm_p = norm_p[2:]
    if not norm_p or norm_p == "." or norm_p.startswith(".."):
        return None
    if "*" not in norm_p and "/" not in norm_p and "." not in norm_p and norm_p.lower() not in _EXTENSIONLESS_FILES:
        return None
    return norm_p


def _extract_cell_path(cell: str) -> tuple[bool, str] | None:
    """Extract (is_quoted, normalized_path) from a Markdown table cell, rejecting multi-word prose."""
    cell_u = _unwrap_md_links(cell)
    m_bt = re.search(r"`([^`\n]+)`", cell_u)
    if m_bt:
        cleaned = _clean_file_plan_path(m_bt.group(1), quoted=True)
        if cleaned:
            return True, cleaned
        return None
    toks = cell_u.strip().split()
    if len(toks) == 1:
        cleaned = _clean_file_plan_path(toks[0], quoted=False)
        if cleaned:
            return False, cleaned
    return None


def _extract_file_ops(change: Path) -> list[tuple[str, str, str]]:
    """Return (source_label, op_lower, posix_rel_path) for [Create|Modify|Delete] annotations."""
    candidates: list[tuple[str, Path]] = []
    for name in ("proposal.md", "design.md"):
        p = change / name
        if p.is_file():
            candidates.append((name, p))
    candidates.extend(_task_files(change))
    found: list[tuple[str, str, str]] = []
    for label, p in candidates:
        for ln in strip_fences(p.read_text(encoding="utf-8", errors="replace").splitlines()):
            stripped_ln = ln.strip()
            if stripped_ln.startswith("|") and "|" in stripped_ln[1:]:
                cells = [c.strip() for c in stripped_ln.strip("|").split("|")]
                for ci, cell in enumerate(cells):
                    m_op = _TABLE_OP_CELL_RE.match(cell)
                    if not m_op:
                        continue
                    op = m_op.group(1).lower()
                    adj: list[tuple[bool, str]] = []
                    if ci > 0:
                        cand = _extract_cell_path(cells[ci - 1])
                        if cand:
                            adj.append(cand)
                    if ci + 1 < len(cells):
                        cand = _extract_cell_path(cells[ci + 1])
                        if cand:
                            adj.append(cand)
                    if adj:
                        chosen = next((p_val for is_q, p_val in adj if is_q), adj[0][1])
                        found.append((label, op, chosen))
                continue
            scan_ln = _unwrap_md_links(
                re.sub(
                    r"^\s*(?:[-*+]|\d{1,9}[.)])\s+(?:\[.\]\s+(?:\d+(?:\.\d+)+[A-Za-z]*\s+)?)?",
                    "",
                    ln,
                )
            )
            prefix_hits: list[tuple[tuple[int, int], bool, str, list[str]]] = []
            for m in FILE_OP_PREFIX_RE.finditer(scan_ln):
                quoted = m.group(2) is not None
                raw_p = m.group(2) if quoted else m.group(3)
                norm_p = _clean_file_plan_path(raw_p, quoted=quoted)
                if norm_p:
                    paths = [norm_p]
                    end_pos = m.end()
                    while True:
                        mc = _FILE_OP_CONT_RE.match(scan_ln[end_pos:])
                        if not mc:
                            break
                        c_quoted = mc.group(1) is not None
                        c_raw = mc.group(1) if c_quoted else mc.group(2)
                        c_norm = _clean_file_plan_path(c_raw, quoted=c_quoted)
                        if not c_norm:
                            break
                        paths.append(c_norm)
                        end_pos += mc.end()
                    prefix_hits.append(((m.start(), end_pos), quoted, m.group(1).lower(), paths))
            suffix_hits: list[tuple[tuple[int, int], bool, str, str]] = []
            for m in FILE_OP_SUFFIX_RE.finditer(scan_ln):
                quoted = m.group(1) is not None
                raw_p = m.group(1) if quoted else m.group(2)
                norm_p = _clean_file_plan_path(raw_p, quoted=quoted)
                if norm_p:
                    suffix_hits.append((m.span(), quoted, m.group(3).lower(), norm_p))
            accepted_spans: list[tuple[int, int]] = []
            for s_span, s_quoted, s_op, s_path in suffix_hits:
                overlapping_p = [p for p in prefix_hits if not (s_span[1] <= p[0][0] or s_span[0] >= p[0][1])]
                if s_quoted and overlapping_p and all(not p[1] for p in overlapping_p):
                    found.append((label, s_op, s_path))
                    accepted_spans.append(s_span)
            for p_span, _p_quoted, p_op, p_paths in prefix_hits:
                if any(not (p_span[1] <= a[0] or p_span[0] >= a[1]) for a in accepted_spans):
                    continue
                for p_path in p_paths:
                    found.append((label, p_op, p_path))
                accepted_spans.append(p_span)
            for s_span, _s_quoted, s_op, s_path in suffix_hits:
                if any(not (s_span[1] <= a[0] or s_span[0] >= a[1]) for a in accepted_spans):
                    continue
                found.append((label, s_op, s_path))
                accepted_spans.append(s_span)
    return found


def parse_change_meta(change: Path) -> dict[str, object]:
    """Read `.openspec.yaml` for a change package (returns empty dict if absent)."""
    meta_path = change / ".openspec.yaml"
    if not meta_path.is_file():
        return {}
    try:
        return _parse_simple_yaml(meta_path)
    except OSError:
        return {}


def _parse_created_date(raw: object) -> date | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip().strip("'\"")
    if len(s) < 10:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def is_legacy_stock_openspec(change: Path, repo_root: Path | None = None) -> bool:
    """True for a pre-existing stock OpenSpec change under `openspec/changes/` lacking toolkit [DEC-NN]/[REQ-ID]."""
    resolved = change.resolve()
    if repo_root is not None:
        try:
            rel = resolved.relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            return False
        if not rel.startswith("openspec/changes/"):
            return False
    else:
        if not (resolved.parent.name == "changes" and resolved.parent.parent.name == "openspec"):
            return False
    prop = change / "proposal.md"
    if not prop.is_file():
        return False
    try:
        txt = prop.read_text(encoding="utf-8", errors="replace")
        if re.search(r"^##\s+Decisions needing sign-off\b", txt, re.I | re.M) or DEC_ID_RE.search(txt):
            return False
    except OSError:
        return False
    specs_dir = change / "specs"
    if specs_dir.is_dir():
        for sp in specs_dir.rglob("spec.md"):
            try:
                if REQ_ID_RE.search(sp.read_text(encoding="utf-8", errors="replace")):
                    return False
            except OSError:
                continue
    return True


def is_grandfathered_change(
    change: Path,
    repo_root: Path | None = None,
    meta_written_by_agent: bool = False,
) -> bool:
    """Clean grandfathering (no magic dates): legacy stock OpenSpec OR human-marked `legacy_unscoped: true`."""
    if is_legacy_stock_openspec(change, repo_root):
        return True
    if meta_written_by_agent:
        return False
    return parse_change_meta(change).get("legacy_unscoped") is True


def _count_change_tasks(change: Path) -> tuple[int, int]:
    done = 0
    total = 0
    for _, tf in _task_files(change):
        for ln in strip_fences(tf.read_text(encoding="utf-8", errors="replace").splitlines()):
            if CHECKED_BOX_RE.match(ln):
                done += 1
                total += 1
            elif UNCHECKED_BOX_RE.match(ln):
                total += 1
    return done, total


def _git_show_head_file(path: Path, ref: str = "HEAD") -> str | None:
    """Read `path` from git `ref` (returns None if outside git or path not in `ref`)."""
    probe = path.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if not probe.exists():
        return None
    top_out = _git_output(probe, ["rev-parse", "--show-toplevel"])
    if not top_out or not top_out.strip():
        return None
    top = Path(top_out.strip()).resolve()
    try:
        git_rel = path.resolve().relative_to(top).as_posix()
    except (ValueError, OSError, RuntimeError):
        return None
    return _git_output(top, ["show", f"{ref}:{git_rel}"])


def _git_baseline_capacity(change: Path, baseline_ref: str = "HEAD") -> dict[str, object] | None:
    """Read historical capacity high-water mark (reqs, caps, req_ids, cap_names) for `change` at `baseline_ref`."""
    probe = change if change.exists() else change.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if not probe.exists():
        return None
    top_out = _git_output(probe, ["rev-parse", "--show-toplevel"])
    if not top_out or not top_out.strip():
        return None
    top = Path(top_out.strip()).resolve()
    try:
        rel_change = change.resolve().relative_to(top).as_posix()
    except (ValueError, OSError, RuntimeError):
        return None
    tree_out = _git_output(top, ["ls-tree", "-r", "--name-only", baseline_ref, "--", rel_change])
    if tree_out is None:
        return None
    entries = [ln.strip() for ln in tree_out.splitlines() if ln.strip()]
    if not entries:
        return {"in_baseline": False, "reqs": 0, "caps": 0, "req_ids": set(), "cap_names": set()}
    specs_prefix = f"{rel_change}/specs/"
    spec_paths = [
        p for p in entries
        if p.startswith(specs_prefix) and p.endswith("/spec.md") and len(p[len(specs_prefix):].split("/")) >= 2
    ]
    reqs = 0
    req_ids: set[str] = set()
    cap_names: set[str] = set()
    if spec_paths:
        batch_in = ("\n".join(f"{baseline_ref}:{p}" for p in spec_paths) + "\n").encode("utf-8")
        try:
            proc = subprocess.run(
                ["git", "cat-file", "--batch"],
                cwd=top, input=batch_in, capture_output=True, check=False, timeout=5,
            )
            if proc.returncode == 0:
                buf = proc.stdout
                pos = 0
                for sp in spec_paths:
                    nl = buf.find(b"\n", pos)
                    if nl == -1:
                        break
                    hdr = buf[pos:nl].decode("utf-8", errors="replace").split()
                    pos = nl + 1
                    if len(hdr) < 3 or hdr[1] != "blob":
                        continue
                    size = int(hdr[2])
                    blob = buf[pos : pos + size].decode("utf-8", errors="replace")
                    pos += size + 1
                    cap = sp[len(specs_prefix) : -len("/spec.md")]
                    cap_names.add(cap)
                    d = parse_delta_text(blob, Path(sp), cap, [], [])
                    reqs += len(d.added) + len(d.modified) + len(d.removed) + len(d.renamed)
                    for b in d.added + d.modified + d.removed:
                        req_ids.update(REQ_ID_RE.findall(b.name))
                    for _, to in d.renamed:
                        req_ids.update(REQ_ID_RE.findall(to))
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return {
        "in_baseline": True,
        "reqs": reqs,
        "caps": len(cap_names),
        "req_ids": req_ids,
        "cap_names": cap_names,
    }


def file_plan_status(
    change: Path,
    repo_root: Path | None = None,
    cap_status: dict[str, object] | None = None,
) -> str:
    """Three-state File Plan status: `enforced` | `degraded_single_file` | `disabled_legacy`."""
    if _extract_file_ops(change):
        return "enforced"
    cap = cap_status if cap_status is not None else change_capacity_status(change)
    if is_grandfathered_change(change, repo_root) or bool(cap.get("hist_over")):
        return "disabled_legacy"
    return "degraded_single_file"


def change_capacity_status(
    change: Path,
    today: date | None = None,
    baseline_ref: str | None = "HEAD",
) -> dict[str, object]:
    """Compute requirement/capability/file counts, age_days, git HWM baseline, drain-only/ratchet status, and split_hint."""
    meta = parse_change_meta(change)
    legacy_unscoped = meta.get("legacy_unscoped") is True

    max_deltas_limit = MAX_DELTAS_HARD
    max_deltas_invalid: str | None = None
    raw_max = meta.get("max_deltas")
    if raw_max is not None and raw_max != "":
        if isinstance(raw_max, bool):
            max_deltas_invalid = str(raw_max)
        else:
            try:
                parsed_max = int(str(raw_max).strip())
                if parsed_max >= 1:
                    max_deltas_limit = parsed_max
                else:
                    max_deltas_invalid = str(raw_max)
            except ValueError:
                max_deltas_invalid = str(raw_max)

    base = _git_baseline_capacity(change, baseline_ref) if baseline_ref else None
    base_in = bool(base and base.get("in_baseline"))
    base_reqs = int(base["reqs"]) if base_in else 0
    base_caps = int(base["caps"]) if base_in else 0
    base_req_ids: set[str] = set(base["req_ids"]) if base_in else set()
    base_cap_names: set[str] = set(base["cap_names"]) if base_in else set()

    created_invalid: str | None = None
    age_days: int | None = None
    raw_created = meta.get("created")
    ref_today = today if today is not None else datetime.now(timezone.utc).date()
    if raw_created is not None and raw_created != "":
        cdate = _parse_created_date(raw_created)
        if cdate is None:
            created_invalid = str(raw_created)
        else:
            age_days = max(0, (ref_today - cdate).days)
    elif base_in:
        # Fallback to git first-added date ONLY when this active change path exists in baseline_ref (no `--follow` across archive/).
        git_added = _git_output(change, ["log", "--diff-filter=A", "--format=%cs", "-1", "--", "proposal.md"])
        if not (git_added and git_added.strip()):
            git_added = _git_output(change, ["log", "--diff-filter=A", "--format=%cs", "-1", "--", "."])
        if git_added and git_added.strip():
            gdate = _parse_created_date(git_added.strip().splitlines()[-1])
            if gdate is not None:
                age_days = max(0, (ref_today - gdate).days)

    deltas = find_deltas(change, [])
    caps = len(deltas)
    reqs = 0
    cur_req_ids: set[str] = set()
    cur_cap_names: set[str] = set()
    for cap, path in deltas:
        cur_cap_names.add(cap)
        d = parse_delta(path, cap, [], [])
        reqs += len(d.added) + len(d.modified) + len(d.removed) + len(d.renamed)
        for b in d.added + d.modified + d.removed:
            cur_req_ids.update(REQ_ID_RE.findall(b.name))
        for _, to in d.renamed:
            cur_req_ids.update(REQ_ID_RE.findall(to))
    declared_files = len({p for _, _, p in _extract_file_ops(change)})

    over_reqs_soft = reqs > MAX_DELTAS
    over_reqs_hard = reqs > max_deltas_limit
    over_caps_soft = caps > MAX_CAPABILITIES_SOFT
    over_caps_hard = caps > MAX_CAPABILITIES_HARD
    over_age_soft = age_days is not None and age_days > MAX_AGE_DAYS_SOFT
    over_age_hard = age_days is not None and age_days > MAX_AGE_DAYS_HARD

    hist_over_reqs = base_in and base_reqs > max_deltas_limit
    hist_over_caps = base_in and base_caps > MAX_CAPABILITIES_HARD
    hist_over = hist_over_reqs or hist_over_caps

    ratchet_exceeded_reasons: list[str] = []
    if base_in and (hist_over or over_age_hard or (legacy_unscoped and (over_reqs_hard or over_caps_hard))):
        if hist_over_reqs and reqs > base_reqs:
            ratchet_exceeded_reasons.append(f"reqs={reqs} exceeds historical baseline {base_reqs}")
        if hist_over_caps and caps > base_caps:
            ratchet_exceeded_reasons.append(f"caps={caps} exceeds historical baseline {base_caps}")
        new_ids = sorted(cur_req_ids - base_req_ids) if base_req_ids else []
        if new_ids and (hist_over or over_age_hard):
            ratchet_exceeded_reasons.append(f"new requirement ID(s) {', '.join(new_ids[:5])} added under [DRAIN-ONLY]")
        new_caps = sorted(cur_cap_names - base_cap_names) if base_cap_names else []
        if new_caps and (hist_over or over_age_hard):
            ratchet_exceeded_reasons.append(f"new capability(ies) {', '.join(new_caps[:5])} added under [DRAIN-ONLY]")

    drain_only = (
        over_age_hard or hist_over or (legacy_unscoped and (over_reqs_hard or over_caps_hard))
    ) and not ratchet_exceeded_reasons
    ratchet_locked = over_reqs_hard or over_caps_hard or over_age_hard or hist_over

    reasons: list[str] = []
    if over_reqs_hard:
        reasons.append(f"reqs={reqs}>{max_deltas_limit}")
    elif over_reqs_soft:
        reasons.append(f"reqs={reqs}>{MAX_DELTAS}")
    if over_caps_hard:
        reasons.append(f"caps={caps}>{MAX_CAPABILITIES_HARD}")
    elif over_caps_soft:
        reasons.append(f"caps={caps}>{MAX_CAPABILITIES_SOFT}")
    if over_age_hard:
        reasons.append(f"age={age_days}d>{MAX_AGE_DAYS_HARD}d")
    elif over_age_soft:
        reasons.append(f"age={age_days}d>{MAX_AGE_DAYS_SOFT}d")

    split_hint: str | None = None
    if reasons:
        prefix = "[DRAIN-ONLY] " if drain_only else ""
        split_hint = f"{prefix}consider splitting/draining: " + ", ".join(reasons)

    return {
        "reqs": reqs,
        "caps": caps,
        "declared_files": declared_files,
        "age_days": age_days,
        "legacy_unscoped": legacy_unscoped,
        "max_deltas_limit": max_deltas_limit,
        "max_deltas_invalid": max_deltas_invalid,
        "created_invalid": created_invalid,
        "over_reqs_soft": over_reqs_soft,
        "over_reqs_hard": over_reqs_hard,
        "over_caps_soft": over_caps_soft,
        "over_caps_hard": over_caps_hard,
        "over_age_soft": over_age_soft,
        "over_age_hard": over_age_hard,
        "base_in": base_in,
        "base_reqs": base_reqs,
        "base_caps": base_caps,
        "base_req_ids": sorted(base_req_ids),
        "base_cap_names": sorted(base_cap_names),
        "cur_req_ids": sorted(cur_req_ids),
        "cur_cap_names": sorted(cur_cap_names),
        "hist_over": hist_over,
        "hist_over_reqs": hist_over_reqs,
        "hist_over_caps": hist_over_caps,
        "ratchet_exceeded_reasons": ratchet_exceeded_reasons,
        "drain_only": drain_only,
        "ratchet_locked": ratchet_locked,
        "split_hint": split_hint,
    }


def _unchecked_signoff_items(proposal: Path) -> list[str]:
    if not proposal.is_file():
        return []
    doc = parse_doc(proposal)
    sec = doc.section("Decisions needing sign-off")
    if sec is None:
        return []
    items: list[str] = []
    for ln in strip_fences(sec):
        m = UNCHECKED_BOX_RE.match(ln)
        if m:
            items.append(m.group(1).strip())
            continue
        if CHECKED_BOX_RE.match(ln):
            continue
        m_list = LIST_ITEM_BODY_RE.match(ln)
        if m_list:
            body = m_list.group(1).strip()
            if body and not re.match(r"^(?:none|n/a|no open decisions?)\b", body, re.I):
                items.append(f"non-checkbox decision item (must use `- [ ]` / `- [x]`): {body}")
    return items


def check_requirement(b: Block, label: str, rel: str, errors: list[str], warnings: list[str],
                      need_id: bool, id_is_error: bool = False) -> None:
    where = f"{rel}:{b.line_no}"
    clean_lines = strip_fences(b.lines)
    if not NORMATIVE_RE.search(b.statement):
        errors.append(f'{where}: {label} "{b.name}" has no SHALL or MUST in its statement')
    if len(b.statement) > MAX_REQ_CHARS:
        warnings.append(f'{where}: {label} "{b.name}" statement is over {MAX_REQ_CHARS} chars; move detail into scenarios')
    if any(BULLET_SCENARIO_RE.match(ln) for ln in clean_lines):
        errors.append(f'{where}: {label} "{b.name}" writes a scenario as a bullet; use "#### Scenario: <name>"')
    if not b.scenarios:
        errors.append(f'{where}: {label} "{b.name}" needs at least one "#### Scenario:" block')
    text = "\n".join(clean_lines)
    for sc in re.split(r"^####\s+Scenario:", text, flags=re.M)[1:]:
        name = _strip_closing_hashes(sc.splitlines()[0].strip())
        if not re.search(r"\bWHEN\b", sc) or not re.search(r"\bTHEN\b", sc):
            errors.append(f'{where}: scenario "{name}" under "{b.name}" needs both WHEN and THEN')
    for ln in b.lines:
        if REMOVED_SCENARIO_ANY_RE.search(ln) and not REMOVED_SCENARIO_RE.match(ln):
            errors.append(f'{where}: removal marker under "{b.name}" must read '
                          f'"<!-- removed scenario: <name> — <reason> -->" with a reason: {ln.strip()[:80]!r}')
    if need_id and not REQ_ID_RE.search(b.name):
        target = errors if id_is_error else warnings
        target.append(f'{where}: {label} "{b.name}" has no stable [REQ-...] ID')


def _strip_req_id(name: str) -> str:
    return re.sub(r"\s+", " ", REQ_ID_RE.sub("", name)).strip()


def _parse_living_blocks_from_text(raw_text: str, path: Path) -> list[Block]:
    doc = parse_doc_text(raw_text, path)
    body = doc.section("Requirements") or []
    blocks, _ = parse_blocks(body, 0)
    return blocks


def _living_blocks(living_path: Path | None) -> list[Block]:
    if living_path is None or not living_path.is_file():
        return []
    return _parse_living_blocks_from_text(living_path.read_text(encoding="utf-8"), living_path)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _existing_ancestor(path: Path) -> Path:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return probe


@lru_cache(maxsize=64)
def _git_worktree_and_common_dir(dir_str: str) -> tuple[Path | None, Path | None]:
    """Walk up from `dir_str` with 0 git subprocesses to locate `(worktree_root, git_common_dir)`."""
    cur = Path(dir_str)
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


def _canonical_receipt_key(path: Path) -> str:
    """Worktree-root-relative POSIX path when inside Git (portable across linked worktrees), else resolved abs path."""
    probe = _existing_ancestor(path.parent if not path.exists() else path)
    probe_dir = probe if probe.is_dir() else probe.parent
    wt_root, _ = _git_worktree_and_common_dir(str(probe_dir.resolve()))
    res = path.resolve()
    if wt_root is not None:
        try:
            return res.relative_to(wt_root.resolve()).as_posix()
        except ValueError:
            pass
    return str(res)


_TMP_RECEIPTS_PRUNED: set[str] = set()


def _prune_old_tmp_receipts(rdir: Path, max_age_sec: int = 7 * 86400) -> None:
    key = str(rdir)
    if key in _TMP_RECEIPTS_PRUNED or not rdir.is_dir():
        return
    _TMP_RECEIPTS_PRUNED.add(key)
    cutoff = time.time() - max_age_sec
    try:
        for fp in rdir.iterdir():
            if not fp.is_file() or fp.name.startswith("_") or fp.suffix not in (".json", ".tmp"):
                continue
            try:
                if fp.stat().st_mtime < cutoff:
                    fp.unlink(missing_ok=True)
            except OSError:
                pass
        for idx_name in ("_audit_receipts.json", "_index_receipts.json", "_archive_receipts.json"):
            jp = rdir / idx_name
            if not jp.is_file():
                continue
            try:
                loaded = json.loads(jp.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict):
                    continue
                cleaned: dict[str, object] = {}
                changed = False
                for k, v in loaded.items():
                    if isinstance(k, str) and k.startswith("/"):
                        raw_p = k.split(":", 1)[0]
                        if not Path(raw_p).exists():
                            changed = True
                            continue
                    cleaned[k] = v
                if changed:
                    _atomic_write_json(jp, cleaned)
            except (OSError, json.JSONDecodeError):
                pass
    except OSError:
        pass


def _merge_receipts_dir(probe_path: Path) -> Path:
    probe = _existing_ancestor(probe_path)
    probe_dir = probe if probe.is_dir() else probe.parent
    if probe_dir.exists():
        _, cdir = _git_worktree_and_common_dir(str(probe_dir.resolve()))
        if cdir is not None:
            return cdir / "spec-merge-receipts"
    env_dir = os.environ.get("TOOLKIT_SPEC_RECEIPTS_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    rdir = Path(f"/tmp/toolkit-spec-merge-{os.getuid()}")
    _prune_old_tmp_receipts(rdir)
    return rdir


def _merge_receipt_path(change: Path, living_path: Path) -> Path:
    """Locate private merge receipt keyed by worktree-relative POSIX path (portable across linked worktrees)."""
    ch_key = _canonical_receipt_key(change)
    liv_key = _canonical_receipt_key(living_path)
    key = hashlib.sha256(f"{ch_key}|{liv_key}".encode("utf-8")).hexdigest()[:24]
    return _merge_receipts_dir(living_path.parent) / f"{key}.json"


def _legacy_merge_receipt_path(change: Path, living_path: Path) -> Path:
    ch_res = str(change.resolve())
    liv_res = str(living_path.resolve())
    key = hashlib.sha256(f"{ch_res}|{liv_res}".encode("utf-8")).hexdigest()[:24]
    return _merge_receipts_dir(living_path.parent) / f"{key}.json"


def _archive_dir_names_for_change(change: Path) -> list[str]:
    arch = change.parent / "archive"
    if not arch.is_dir():
        return []
    try:
        return sorted(d.name for d in arch.iterdir() if d.is_dir())
    except OSError:
        return []


def _is_stale_slug_receipt(change: Path, data: dict[str, object]) -> bool:
    """True when `data` belongs to an older archived incarnation of the same slug."""
    same_worktree_dir = str(data.get("change_dir") or "") == str(change.resolve())
    saved_ino = data.get("change_dir_ino")
    if same_worktree_dir and isinstance(saved_ino, int):
        try:
            cur_ino = change.stat().st_ino
            if cur_ino != saved_ino:
                return True
        except OSError:
            pass
    saved_arch = data.get("archive_snapshot")
    if isinstance(saved_arch, list):
        slug = change.name
        old_set = {str(x) for x in saved_arch}
        for name in _archive_dir_names_for_change(change):
            if name not in old_set and (name == slug or name.endswith(f"-{slug}")):
                return True
    return False


def _list_change_receipts(change: Path, specs_root: Path | None = None) -> list[tuple[Path, dict[str, object]]]:
    """Return all active merge receipts belonging to `change` (worktree-portable; skips archived same-slug receipts)."""
    ch_res = str(change.resolve())
    ch_rel = _canonical_receipt_key(change)
    probe = specs_root if specs_root is not None else change
    rdir = _merge_receipts_dir(probe)
    if not rdir.is_dir():
        return []
    out: list[tuple[Path, dict[str, object]]] = []
    try:
        for fp in sorted(rdir.glob("*.json")):
            if fp.name.startswith("_"):
                continue
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            if str(data.get("change_rel") or "") == ch_rel or str(data.get("change_dir") or "") == ch_res:
                if _is_stale_slug_receipt(change, data):
                    continue
                out.append((fp, data))
    except OSError:
        return []
    return out


def _atomic_write_json(path: Path, data: object) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as exc:
        print(f"spec_check: warning: could not write receipt {path}: {exc}", file=sys.stderr)


def _locked_update_json_dict(path: Path, updates: dict[str, object]) -> None:
    """Atomically merge `updates` into JSON dict `path` under an exclusive `fcntl.flock` sidecar lock."""
    if not updates:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        print(f"spec_check: warning: could not write receipt {path}: {exc}", file=sys.stderr)
        return
    lock_path = path.with_suffix(".lock")
    lock_fd: int | None = None
    try:
        if fcntl is not None:
            lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        cur: dict[str, object] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cur = loaded
            except (OSError, json.JSONDecodeError):
                cur = {}
        cur.update(updates)
        _atomic_write_json(path, cur)
    except OSError as exc:
        print(f"spec_check: warning: could not write receipt {path}: {exc}", file=sys.stderr)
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


_RECEIPT_SNAP_CACHE: dict[str, tuple[tuple[int, int, int, int], dict[str, object]]] = {}


def _stat_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return -1


def _load_receipts_snapshot(rdir: Path) -> dict[str, object]:
    """Build or reuse an O(1) cached snapshot of merge, audit, index, and archive receipts in `rdir`."""
    empty: dict[str, object] = {
        "merges_by_living": {},
        "change_props": set(),
        "change_dirs": set(),
        "audit_map": {},
        "index_map": {},
        "archive_map": {},
        "max_written_ns": 0,
    }
    if not rdir.is_dir():
        return empty
    audit_p = rdir / "_audit_receipts.json"
    index_p = rdir / "_index_receipts.json"
    arch_p = rdir / "_archive_receipts.json"
    sig = (_stat_mtime_ns(rdir), _stat_mtime_ns(audit_p), _stat_mtime_ns(index_p), _stat_mtime_ns(arch_p))
    cache_key = str(rdir)
    cached = _RECEIPT_SNAP_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        return cached[1]

    merges_by_living: dict[str, list[tuple[tuple[int, int], str, str, str, str]]] = {}
    change_props: set[tuple[str, str]] = set()
    change_dirs: set[str] = set()
    max_written_ns = 0

    try:
        for fp in rdir.iterdir():
            if not fp.is_file() or fp.suffix != ".json" or fp.name.startswith("_"):
                continue
            try:
                mtime_ns = fp.stat().st_mtime_ns
                data = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            w_ns = data.get("written_at_ns")
            w_int = int(w_ns) if isinstance(w_ns, int) else 0
            if w_int > max_written_ns:
                max_written_ns = w_int
            order = (w_int, mtime_ns)
            m_sha = str(data.get("merged_sha256") or "")
            wt_str = str(data.get("worktree_root") or "")
            b_head = str(data.get("branch_head") or "")
            b_name = str(data.get("branch_name") or "")
            if m_sha:
                seen_lk: set[str] = set()
                for lk in (str(data.get("living_rel") or ""), str(data.get("living_path") or "")):
                    if not lk or lk in seen_lk:
                        continue
                    seen_lk.add(lk)
                    merges_by_living.setdefault(lk, []).append((order, m_sha, wt_str, b_head, b_name))
            prop_sha = str(data.get("proposal_sha256") or "")
            for ck in (str(data.get("change_rel") or ""), str(data.get("change_dir") or "")):
                if not ck:
                    continue
                change_dirs.add(ck)
                if prop_sha:
                    change_props.add((ck, prop_sha))
    except OSError:
        pass

    def _read_dict(p: Path) -> dict[str, object]:
        if not p.is_file():
            return {}
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            return obj if isinstance(obj, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    snap: dict[str, object] = {
        "merges_by_living": merges_by_living,
        "change_props": change_props,
        "change_dirs": change_dirs,
        "audit_map": _read_dict(audit_p),
        "index_map": _read_dict(index_p),
        "archive_map": _read_dict(arch_p),
        "max_written_ns": max_written_ns,
    }
    if len(_RECEIPT_SNAP_CACHE) >= 16:
        _RECEIPT_SNAP_CACHE.clear()
    _RECEIPT_SNAP_CACHE[cache_key] = (sig, snap)
    return snap


def _living_sha_in_head_history(wt_root: Path, living_rel: str, target_shas: set[str]) -> bool:
    """True if any recent commit in `wt_root`'s `HEAD` history has `living_rel` matching a SHA-256 in `target_shas`."""
    if not target_shas or not living_rel:
        return False
    log_out = _git_output(wt_root, ["log", "-n", "25", "--format=%H", "--", living_rel])
    if not log_out or not log_out.strip():
        return False
    commits = [ln.strip() for ln in log_out.splitlines() if ln.strip()]
    if not commits:
        return False
    stdin_data = "".join(f"{c}:{living_rel}\n" for c in commits).encode("utf-8")
    try:
        r = subprocess.run(
            ["git", "cat-file", "--batch"],
            cwd=wt_root, input=stdin_data, capture_output=True, check=False, timeout=3,
        )
        if r.returncode != 0:
            return False
        buf = r.stdout
        pos = 0
        n_buf = len(buf)
        while pos < n_buf:
            nl = buf.find(b"\n", pos)
            if nl < 0:
                break
            hdr = buf[pos:nl].decode("utf-8", errors="replace").split()
            pos = nl + 1
            if len(hdr) >= 3 and hdr[1] == "blob":
                try:
                    sz = int(hdr[2])
                except ValueError:
                    break
                blob = buf[pos : pos + sz]
                pos += sz + 1
                if hashlib.sha256(blob).hexdigest() in target_shas:
                    return True
    except (OSError, subprocess.SubprocessError):
        return False
    return False


def is_verified_merged_living_spec(living_path: Path, cur_sha256: str) -> bool:
    """True when `cur_sha256` matches a merge receipt for `living_path` not superseded in THIS worktree or `HEAD` history."""
    if not cur_sha256 or cur_sha256 == "__DELETED__":
        return False
    rdir = _merge_receipts_dir(living_path.parent)
    snap = _load_receipts_snapshot(rdir)
    merges_by_living = snap["merges_by_living"]
    if not isinstance(merges_by_living, dict) or not merges_by_living:
        return False
    rel_key = _canonical_receipt_key(living_path)
    abs_key = str(living_path.resolve())
    recs: list[tuple[tuple[int, int], str, str, str, str]] = []
    seen_rec: set[tuple[tuple[int, int], str, str, str, str]] = set()
    for k in (rel_key, abs_key):
        for item in merges_by_living.get(k) or ():
            if item not in seen_rec:
                seen_rec.add(item)
                recs.append(item)
    if not recs:
        return False
    match_orders = [ord_i for ord_i, sha_i, _, _, _ in recs if sha_i == cur_sha256]
    if not match_orders:
        return False
    best_match = max(match_orders)
    newer = [(ord_i, sha_i, wt_i, hd_i, br_i) for ord_i, sha_i, wt_i, hd_i, br_i in recs if ord_i > best_match and sha_i != cur_sha256]
    if not newer:
        return True
    probe = _existing_ancestor(living_path.parent if not living_path.exists() else living_path)
    probe_dir = probe if probe.is_dir() else probe.parent
    wt_root, _ = _git_worktree_and_common_dir(str(probe_dir.resolve()))
    if wt_root is None:
        return False
    cur_wt_str = str(wt_root.resolve())
    cur_head = (_git_output(wt_root, ["rev-parse", "HEAD"]) or "").strip()
    cur_branch = (_git_output(wt_root, ["symbolic-ref", "--short", "HEAD"]) or "").strip()
    foreign_newer_shas: set[str] = set()
    for _, sha_n, wt_n, hd_n, br_n in newer:
        # Uncommitted or same-HEAD newer merge in THIS exact worktree & branch immediately supersedes older SHAs:
        if wt_n and wt_n == cur_wt_str and br_n == cur_branch and (not hd_n or (cur_head and hd_n == cur_head)):
            return False
        foreign_newer_shas.add(sha_n)
    if foreign_newer_shas and _living_sha_in_head_history(wt_root, rel_key, foreign_newer_shas):
        return False
    return True


def has_merge_receipt_for_change(orig_change_dir: Path, proposal_sha256: str = "") -> bool:
    """True when `spec_check.py merge --write` recorded a merge receipt for `orig_change_dir` (worktree-portable)."""
    rdir = _merge_receipts_dir(orig_change_dir.parent)
    snap = _load_receipts_snapshot(rdir)
    rel_key = _canonical_receipt_key(orig_change_dir)
    abs_key = str(orig_change_dir.resolve())
    if proposal_sha256:
        cprops = snap["change_props"]
        return isinstance(cprops, set) and ((rel_key, proposal_sha256) in cprops or (abs_key, proposal_sha256) in cprops)
    cdirs = snap["change_dirs"]
    return isinstance(cdirs, set) and (rel_key in cdirs or abs_key in cdirs)


def _record_audit_receipts(files: list[Path]) -> None:
    """Persist content-addressed SHA-256 audit facts (`rel_key:sha256 -> True`) so parallel worktrees never clobber each other."""
    grouped: dict[Path, dict[str, object]] = {}
    for fp in files:
        if not fp.is_file():
            continue
        try:
            h = hashlib.sha256(fp.read_bytes()).hexdigest()
            rec_path = _merge_receipts_dir(fp.parent) / "_audit_receipts.json"
            rel_k = _canonical_receipt_key(fp)
            grouped.setdefault(rec_path, {})[f"{rel_k}:{h}"] = True
        except OSError:
            continue
    for rec_path, updates in grouped.items():
        _locked_update_json_dict(rec_path, updates)
        _RECEIPT_SNAP_CACHE.pop(str(rec_path.parent), None)


def has_audit_receipts_store(probe_path: Path) -> bool:
    """True when `_audit_receipts.json` exists for the repo containing `probe_path`."""
    return (_merge_receipts_dir(probe_path) / "_audit_receipts.json").is_file()


def is_verified_audited_living_spec(living_path: Path, cur_sha256: str) -> bool:
    """True when `living_path` at exact SHA `cur_sha256` previously passed `spec_check.py audit` (worktree-safe content-addressed)."""
    if not cur_sha256 or cur_sha256 == "__DELETED__":
        return False
    rdir = _merge_receipts_dir(living_path.parent)
    snap = _load_receipts_snapshot(rdir)
    audit_map = snap["audit_map"]
    if not isinstance(audit_map, dict) or not audit_map:
        return False
    rel_key = _canonical_receipt_key(living_path)
    abs_key = str(living_path.resolve())
    return (
        audit_map.get(f"{rel_key}:{cur_sha256}") is True
        or audit_map.get(f"{abs_key}:{cur_sha256}") is True
        or audit_map.get(rel_key) == cur_sha256
        or audit_map.get(abs_key) == cur_sha256
    )


def record_archive_receipt(
    orig_change_dir: Path,
    proposal_sha256: str,
    file_hashes: dict[str, str] | None = None,
    head_sha: str = "",
) -> None:
    """Record a repo-shared archive receipt (worktree-portable & subagent-visible, under `fcntl.flock`)."""
    if not proposal_sha256:
        return
    rdir = _merge_receipts_dir(orig_change_dir.parent)
    rec_path = rdir / "_archive_receipts.json"
    rel_key = _canonical_receipt_key(orig_change_dir)
    entry: dict[str, object] = {
        "change_rel": rel_key,
        "proposal_sha256": proposal_sha256,
        "file_hashes": dict(file_hashes or {}),
        "head_sha": str(head_sha or ""),
        "written_at_ns": time.time_ns(),
    }
    _locked_update_json_dict(rec_path, {f"{rel_key}:{proposal_sha256}": entry})
    _RECEIPT_SNAP_CACHE.pop(str(rdir), None)


def get_archive_receipt(orig_change_dir: Path, proposal_sha256: str) -> dict[str, object] | None:
    """Return the repo-shared archive receipt for `(orig_change_dir, proposal_sha256)` if present."""
    if not proposal_sha256:
        return None
    rdir = _merge_receipts_dir(orig_change_dir.parent)
    snap = _load_receipts_snapshot(rdir)
    arch_map = snap["archive_map"]
    if not isinstance(arch_map, dict) or not arch_map:
        return None
    rel_key = _canonical_receipt_key(orig_change_dir)
    abs_key = str(orig_change_dir.resolve())
    for k in (f"{rel_key}:{proposal_sha256}", f"{abs_key}:{proposal_sha256}"):
        val = arch_map.get(k)
        if isinstance(val, dict):
            return val
    return None


def _living_specs_digest(specs_dir: Path) -> str:
    rows: list[tuple[str, str]] = []
    if specs_dir.is_dir():
        for item in sorted(specs_dir.rglob("spec.md")):
            if not item.is_file():
                continue
            try:
                rel_parts = item.relative_to(specs_dir).parts
            except ValueError:
                continue
            if "changes" in rel_parts or any(part.startswith(".") for part in rel_parts):
                continue
            try:
                rows.append(("/".join(rel_parts), hashlib.sha256(item.read_bytes()).hexdigest()))
            except OSError:
                return ""
    rows.sort(key=lambda pair: pair[0])
    return hashlib.sha256("".join(f"{r}:{h}\n" for r, h in rows).encode("utf-8")).hexdigest()


def has_index_receipts_store(repo_root: Path) -> bool:
    """True when `_index_receipts.json` exists for `repo_root`."""
    return (_merge_receipts_dir(repo_root) / "_index_receipts.json").is_file()


_CHECK_INDEXES_MOD: list[object] = []


def spec_index_is_clean(repo_root: Path) -> bool:
    """Live in-process verification of `specs/index.md` & `openspec/specs/index.md` (fallback for read-only `.git` sandboxes like Codex)."""
    if not _CHECK_INDEXES_MOD:
        ci_path = Path(__file__).resolve().with_name("check_indexes.py")
        loaded = None
        if ci_path.is_file():
            try:
                import importlib.util
                spec = importlib.util.spec_from_file_location("_toolkit_check_indexes", ci_path)
                if spec and spec.loader:
                    mod_ci = importlib.util.module_from_spec(spec)
                    sys.modules["_toolkit_check_indexes"] = mod_ci
                    spec.loader.exec_module(mod_ci)
                    loaded = mod_ci
            except Exception:
                loaded = None
        _CHECK_INDEXES_MOD.append(loaded)
    mod_ci = _CHECK_INDEXES_MOD[0]
    if mod_ci is None or not hasattr(mod_ci, "index_problems"):
        return False
    try:
        return len(mod_ci.index_problems(repo_root, only_dirs={"specs", "openspec/specs"})) == 0
    except Exception:
        return False


def is_verified_spec_index(repo_root: Path) -> bool:
    """True when every existing `specs/index.md` or `openspec/specs/index.md` matches a content-addressed `check_indexes.py` fact."""
    checked_any = False
    for d_rel in ("openspec/specs", "specs"):
        folder = repo_root / d_rel
        index_file = folder / "index.md"
        if not index_file.is_file():
            continue
        checked_any = True
        rdir = _merge_receipts_dir(folder)
        snap = _load_receipts_snapshot(rdir)
        index_map = snap["index_map"]
        if not isinstance(index_map, dict) or not index_map:
            return False
        rel_key = _canonical_receipt_key(index_file)
        abs_key = str(index_file.resolve())
        try:
            idx_sha = hashlib.sha256(index_file.read_bytes()).hexdigest()
            sp_dig = _living_specs_digest(folder)
        except OSError:
            return False
        if not sp_dig:
            return False
        if index_map.get(f"{rel_key}:{idx_sha}:{sp_dig}") is True or index_map.get(f"{abs_key}:{idx_sha}:{sp_dig}") is True:
            continue
        entry = index_map.get(rel_key) or index_map.get(abs_key)
        if isinstance(entry, dict) and entry.get("index_sha256") == idx_sha and entry.get("specs_digest") == sp_dig:
            continue
        return False
    return checked_any


def change_deltas_merged(
    change: Path,
    specs_root: Path | None = None,
    repo_root: Path | None = None,
) -> list[str]:
    """Return capability names whose delta spec is NOT yet reflected in the living spec (for pre-archive verification)."""
    meta = parse_change_meta(change)
    if meta.get("skip_specs") is True:
        return []
    deltas = find_deltas(change, [])
    if not deltas:
        return []
    unmerged: list[str] = []
    for cap, path in deltas:
        d = parse_delta(path, cap, [], [])
        if not (d.added or d.modified or d.removed or d.renamed):
            continue
        living = (specs_root / cap / "spec.md") if specs_root is not None else _find_living_spec_for_change(change, cap, repo_root)
        if living is None or not living.is_file():
            # Capability could have been cleanly retired if delta only had REMOVED; otherwise unmerged
            if d.added or d.modified or d.renamed:
                unmerged.append(cap)
            continue
        living_blocks = _living_blocks(living)
        if not _delta_already_merged(d, living_blocks):
            unmerged.append(cap)
    return unmerged


def _read_merge_receipt(change: Path, living_path: Path) -> dict[str, object] | None:
    p = _merge_receipt_path(change, living_path)
    if not p.is_file():
        p = _legacy_merge_receipt_path(change, living_path)
        if not p.is_file():
            return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        if _is_stale_slug_receipt(change, data):
            return None
        return data
    except (OSError, json.JSONDecodeError):
        return None


def _write_merge_receipt(change: Path, living_path: Path, data: dict[str, object]) -> None:
    p = _merge_receipt_path(change, living_path)
    rdir = p.parent
    prev_max = int(_load_receipts_snapshot(rdir).get("max_written_ns") or 0)
    payload = dict(data)
    payload["written_at_ns"] = max(time.time_ns(), prev_max + 1)
    payload.setdefault("change_rel", _canonical_receipt_key(change))
    payload.setdefault("living_rel", _canonical_receipt_key(living_path))
    probe = _existing_ancestor(living_path.parent if not living_path.exists() else living_path)
    probe_dir = probe if probe.is_dir() else probe.parent
    wt_root, _ = _git_worktree_and_common_dir(str(probe_dir.resolve()))
    if wt_root is not None:
        payload["worktree_root"] = str(wt_root.resolve())
        payload["branch_head"] = (_git_output(wt_root, ["rev-parse", "HEAD"]) or "").strip()
        payload["branch_name"] = (_git_output(wt_root, ["symbolic-ref", "--short", "HEAD"]) or "").strip()
    _atomic_write_json(p, payload)
    _RECEIPT_SNAP_CACHE.pop(str(rdir), None)


def _delete_merge_receipt(change: Path, living_path: Path) -> None:
    for p in (_merge_receipt_path(change, living_path), _legacy_merge_receipt_path(change, living_path)):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
    _RECEIPT_SNAP_CACHE.pop(str(_merge_receipt_path(change, living_path).parent), None)


def _receipt_matches_known_base(
    cur_text: str, receipt: dict[str, object], living_path: Path | None = None
) -> bool:
    """True when `cur_text` equals any pre-merge baseline SHA recorded in `receipt`."""
    _ = living_path
    cur_sha = _sha256_text(cur_text)
    known = receipt.get("known_base_shas")
    if isinstance(known, list) and cur_sha in known:
        return True
    r_orig_exists = bool(receipt.get("base_exists"))
    r_orig_text = receipt.get("base_text") if isinstance(receipt.get("base_text"), str) else None
    if r_orig_exists and r_orig_text is not None and cur_sha == _sha256_text(r_orig_text):
        return True
    r_first_exists = bool(receipt.get("orig_base_exists"))
    r_first_text = receipt.get("orig_base_text") if isinstance(receipt.get("orig_base_text"), str) else None
    if r_first_exists and r_first_text is not None and cur_sha == _sha256_text(r_first_text):
        return True
    return False


def _reconstruct_base_from_receipt(
    living_path: Path, cur_text: str, receipt: dict[str, object]
) -> tuple[bool, bool, str | None, list[str]]:
    """Verify whether `cur_text` can safely rewind using `receipt` WITHOUT clobbering any human edits.

    Returns (can_resync, base_exists, base_text_or_None, orphaned_req_names_unused).
    - Exact match against current or prior merge output SHA of THIS change: safe rewind to true pre-change base.
    - Non-exact match: ONLY safe if human did NOT modify any requirement touched by the prior merge;
      in that case reconstruct a hybrid base from `cur_text` (preserving human's `## Purpose` and
      human's unrelated added/edited requirements!) by reverting ONLY the prior merge's own blocks.
    """
    cur_sha = _sha256_text(cur_text)
    merged_sha = str(receipt.get("merged_sha256") or "")
    base_exists = bool(receipt.get("base_exists"))
    base_text = receipt.get("base_text") if isinstance(receipt.get("base_text"), str) else None
    if merged_sha and cur_sha == merged_sha:
        return True, base_exists, base_text, []
    known_merged = receipt.get("known_merged_shas")
    if isinstance(known_merged, list) and cur_sha in known_merged:
        orig_ex = bool(receipt.get("orig_base_exists", base_exists))
        orig_txt = receipt.get("orig_base_text") if isinstance(receipt.get("orig_base_text"), str) else (base_text if orig_ex else None)
        return True, orig_ex, orig_txt, []

    merged_text = receipt.get("merged_text")
    if not isinstance(merged_text, str):
        return False, True, cur_text, []

    cur_blocks = _parse_living_blocks_from_text(cur_text, living_path)
    merged_blocks = _parse_living_blocks_from_text(merged_text, living_path)
    base_blocks = _parse_living_blocks_from_text(base_text, living_path) if (base_exists and base_text is not None) else []

    added_names = [str(x) for x in (receipt.get("added_names") or [])]
    modified_names = [str(x) for x in (receipt.get("modified_names") or [])]
    renamed_pairs = [(str(p[0]), str(p[1])) for p in (receipt.get("renamed_pairs") or []) if isinstance(p, list) and len(p) == 2]
    removed_names = [str(x) for x in (receipt.get("removed_names") or [])]
    touched_after_norms = {norm(x) for x in added_names + modified_names} | {norm(to) for _, to in renamed_pairs}

    cur_by_norm = {norm(b.name): b for b in cur_blocks}
    merged_by_norm = {norm(b.name): b for b in merged_blocks}
    base_by_norm = {norm(b.name): b for b in base_blocks}

    # Abort if a human modified or deleted ANY requirement block that our prior merge wrote!
    for tn in touched_after_norms:
        mb = merged_by_norm.get(tn)
        cb = cur_by_norm.get(tn)
        if mb is None or cb is None or cb.canonical_body() != mb.canonical_body():
            return False, True, cur_text, []

    # Abort if a human re-added a requirement that our prior merge removed
    for rn in removed_names:
        if norm(rn) in cur_by_norm:
            return False, True, cur_text, []

    # Reconstruct hybrid base on top of `cur_text` (preserving human's ## Purpose and human's extra requirements!)
    rename_to_from = {norm(to): frm for frm, to in renamed_pairs}
    added_norms = {norm(x) for x in added_names}
    modified_norms = {norm(x) for x in modified_names}

    rebuilt: list[Block] = []
    for cb in cur_blocks:
        cn = norm(cb.name)
        if cn in added_norms:
            continue
        if cn in rename_to_from:
            orig_name = rename_to_from[cn]
            ob = base_by_norm.get(norm(orig_name))
            if ob is not None:
                rebuilt.append(ob)
            continue
        if cn in modified_norms:
            ob = base_by_norm.get(cn)
            if ob is not None:
                rebuilt.append(ob)
            continue
        rebuilt.append(cb)
    for rn in removed_names:
        ob = base_by_norm.get(norm(rn))
        if ob is not None:
            rebuilt.append(ob)

    if not rebuilt and not base_exists:
        cur_doc = parse_doc_text(cur_text, living_path)
        merged_doc = parse_doc_text(merged_text, living_path)
        if _trim(cur_doc.section("Purpose") or []) == _trim(merged_doc.section("Purpose") or []):
            return True, False, None, []
        # Human edited ## Purpose on a newly created capability: preserve cur_text's Purpose!
        try:
            hybrid_empty = _replace_requirements_blocks(cur_text, [])
            return True, True, hybrid_empty, []
        except MergeError:
            return False, True, cur_text, []
    try:
        hybrid_text = _replace_requirements_blocks(cur_text, rebuilt)
    except MergeError:
        return False, True, cur_text, []
    return True, True, hybrid_text, []


def _receipt_orphaned_added(d: Delta, living_blocks: list[Block], receipt: dict[str, object]) -> list[str]:
    """Return requirement names previously ADDED by this change's merge that were removed from delta but remain in living spec."""
    added_before = [str(x) for x in (receipt.get("added_names") or [])]
    if not added_before:
        return []
    cur_living_norms = {norm(b.name) for b in living_blocks}
    cur_delta_norms = {norm(b.name) for b in d.added + d.modified} | {norm(to) for _, to in d.renamed}
    cur_delta_ids = {rid for b in d.added + d.modified for rid in REQ_ID_RE.findall(b.name)} | {
        rid for _, to in d.renamed for rid in REQ_ID_RE.findall(to)
    }
    orphans: list[str] = []
    for name in added_before:
        nn = norm(name)
        if nn not in cur_living_norms:
            continue
        n_ids = REQ_ID_RE.findall(name)
        if nn in cur_delta_norms or any(rid in cur_delta_ids for rid in n_ids):
            continue
        orphans.append(name)
    return orphans


def _delta_already_merged(d: Delta, living_blocks: list[Block]) -> bool:
    """True when every operation in `d` is already identically reflected in `living_blocks` (incl. scenario bodies)."""
    if not (d.added or d.modified or d.removed or d.renamed):
        return False
    by_name = {norm(b.name): b for b in living_blocks}
    for frm, to in d.renamed:
        if norm(frm) in by_name or norm(to) not in by_name:
            return False
    for rem in d.removed:
        if norm(rem.name) in by_name:
            return False
    for b in d.added:
        lb = by_name.get(norm(b.name))
        if lb is None or lb.canonical_body() != b.canonical_body():
            return False
    for b in d.modified:
        lb = by_name.get(norm(b.name))
        if lb is None or lb.canonical_body() != b.canonical_body():
            return False
    return True


def validate_change(change: Path, require_signoff: bool = False,
                    repo_root: Path | None = None,
                    today: date | None = None,
                    allow_resync: bool = False,
                    baseline_ref: str | None = "HEAD") -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    proposal = change / "proposal.md"
    deltas = find_deltas(change, errors)

    # Optional .openspec.yaml (and parent openspec/config.yaml)
    meta = parse_change_meta(change)
    phase = str(meta.get("phase") or "").lower()
    raw_phase = meta.get("phase")
    if raw_phase is not None and raw_phase != "" and raw_phase not in VALID_PHASES:
        errors.append(f".openspec.yaml: invalid phase {raw_phase!r}; expected one of {', '.join(VALID_PHASES)}")
    config_path = change.parent.parent / "config.yaml"
    if config_path.is_file():
        _parse_simple_yaml(config_path)
    skip_specs = meta.get("skip_specs") is True
    cap_status = change_capacity_status(change, today=today, baseline_ref=baseline_ref)
    if cap_status["max_deltas_invalid"] is not None:
        errors.append(f".openspec.yaml: invalid max_deltas {cap_status['max_deltas_invalid']!r}; expected a positive integer")
    if cap_status["created_invalid"] is not None:
        warnings.append(f".openspec.yaml: invalid created date {cap_status['created_invalid']!r}; expected YYYY-MM-DD")

    proposal_dec_ids: set[str] = set()
    if not proposal.exists():
        errors.append("proposal.md is missing")
        no_delta_ok = skip_specs
    else:
        doc = parse_doc(proposal)
        text = proposal.read_text(encoding="utf-8")
        proposal_dec_ids = set(DEC_ID_RE.findall("\n".join(strip_fences(text.splitlines()))))
        why = doc.section("Why")
        if why is None:
            errors.append("proposal.md: missing ## Why")
        else:
            n = len(" ".join(x.strip() for x in why if x.strip()))
            if n < MIN_WHY:
                if cap_status.get("drain_only"):
                    warnings.append(f"proposal.md: ## Why is {n} chars (warning only in [DRAIN-ONLY] mode)")
                else:
                    errors.append(f"proposal.md: ## Why is {n} chars; state the problem and trigger in at least {MIN_WHY}")
            elif n > MAX_WHY:
                warnings.append(f"proposal.md: ## Why is {n} chars; keep it under {MAX_WHY}")
        what = doc.section("What changes")
        if what is None or not any(x.strip() for x in what):
            errors.append("proposal.md: ## What changes is missing or empty")
        if doc.section("Decisions needing sign-off") is None:
            errors.append("proposal.md: missing ## Decisions needing sign-off (write `None` if there are none)")
        if doc.section("Non-goals") is None:
            warnings.append("proposal.md: no ## Non-goals section")
        if require_signoff:
            for item in _unchecked_signoff_items(proposal):
                errors.append(f"proposal.md: decision awaiting sign-off: {item}")
        no_delta_ok = skip_specs or ("No spec delta: observable behaviour unchanged" in text)
        if no_delta_ok and deltas:
            errors.append("proposal.md/.openspec.yaml declares no spec delta, but delta files exist under specs/")

    task_files = _task_files(change)
    if not task_files:
        errors.append("tasks.md is missing")
    else:
        for label, tf in task_files:
            errors.extend(check_tasks(tf, label=label))
    if not deltas and not no_delta_ok:
        errors.append("no delta specs under specs/ and proposal.md does not say "
                      "'No spec delta: observable behaviour unchanged'")

    total = 0
    seen_req_ids: dict[str, str] = {}
    delta_req_ids: set[str] = set()
    renamed_from_ids: set[str] = set()
    for cap, path in deltas:
        rel = f"specs/{cap}/spec.md"
        d = parse_delta(path, cap, errors, warnings)
        total += len(d.added) + len(d.modified) + len(d.removed) + len(d.renamed)
        for kind in ("added", "modified", "removed"):
            names = [norm(b.name) for b in getattr(d, kind)]
            for n in {x for x in names if names.count(x) > 1}:
                errors.append(f'{rel}: duplicate requirement in {kind.upper()}: "{n}"')
        living_path = _find_living_spec_for_change(change, cap, repo_root)
        living_blocks = _living_blocks(living_path)
        legacy_idless = {norm(b.name) for b in living_blocks if not REQ_ID_RE.search(b.name)}
        for b in d.added:
            check_requirement(b, "ADDED", rel, errors, warnings, need_id=True, id_is_error=True)
        for b in d.modified:
            is_legacy = norm(b.name) in legacy_idless
            check_requirement(b, "MODIFIED", rel, errors, warnings, need_id=True, id_is_error=not is_legacy)
        for b in d.removed:
            if not REMOVED_REASON_RE.search("\n".join(b.lines)):
                errors.append(f'{rel}:{b.line_no}: REMOVED "{b.name}" must include "**Reason**: <why>"')
            delta_req_ids.update(REQ_ID_RE.findall(b.name))
        for frm, to in d.renamed:
            renamed_from_ids.update(REQ_ID_RE.findall(frm))
            delta_req_ids.update(REQ_ID_RE.findall(to))
        for kind_lbl, blist in (("ADDED", d.added), ("MODIFIED", d.modified)):
            for b in blist:
                for rid in REQ_ID_RE.findall(b.name):
                    delta_req_ids.add(rid)
                    loc = f'{rel}:{b.line_no} ({kind_lbl} "{b.name}")'
                    if rid in seen_req_ids:
                        errors.append(f"{rel}:{b.line_no}: duplicate {rid} across delta (also at {seen_req_ids[rid]})")
                    else:
                        seen_req_ids[rid] = loc
        sets = {k: {norm(b.name) for b in getattr(d, k)} for k in ("added", "modified", "removed")}
        for a, b_ in (("added", "modified"), ("modified", "removed"), ("added", "removed")):
            for n in sets[a] & sets[b_]:
                errors.append(f'{rel}: "{n}" is in both {a.upper()} and {b_.upper()}')
        froms = [norm(f) for f, _ in d.renamed]
        tos = [norm(t) for _, t in d.renamed]
        for n in {x for x in froms if froms.count(x) > 1}:
            errors.append(f'{rel}: duplicate FROM in RENAMED: "{n}"')
        for n in {x for x in tos if tos.count(x) > 1}:
            errors.append(f'{rel}: duplicate TO in RENAMED: "{n}"')
        for f in froms:
            if f in sets["modified"]:
                errors.append(f'{rel}: MODIFIED uses the old name "{f}"; after a RENAMED use the TO header')
        for t in tos:
            if t in sets["added"]:
                errors.append(f'{rel}: RENAMED TO "{t}" collides with an ADDED requirement')

        # H4: early living-spec collision & Purpose warning before archive/merge time (receipt-verified for safe resync)
        if living_path is not None and living_path.is_file():
            receipt = _read_merge_receipt(change, living_path)
            orphans = _receipt_orphaned_added(d, living_blocks, receipt) if receipt is not None else []
            if orphans:
                for oname in orphans:
                    msg_o = (
                        f'{rel}: living spec still retains requirement "{oname}" previously merged from this change '
                        "but now removed from delta; rerun `spec_check.py merge --write` to resync before archiving"
                    )
                    if allow_resync:
                        warnings.append(msg_o)
                    else:
                        errors.append(msg_o)
            if not orphans and _delta_already_merged(d, living_blocks):
                warnings.append(
                    f"{rel}: delta is already merged into living spec; archive changes/{change.name}/ to changes/archive/"
                )
            else:
                check_blocks = living_blocks
                pending_resync = False
                resync_base_exists = True
                if receipt is not None:
                    cur_txt = living_path.read_text(encoding="utf-8", errors="replace")
                    if _receipt_matches_known_base(cur_txt, receipt, living_path):
                        receipt = None
                    else:
                        can_resync, base_ex, base_txt, _ = _reconstruct_base_from_receipt(living_path, cur_txt, receipt)
                        if can_resync:
                            check_blocks = _parse_living_blocks_from_text(base_txt, living_path) if (base_ex and base_txt is not None) else []
                            pending_resync = True
                            resync_base_exists = base_ex
                        else:
                            errors.append(
                                f'{rel}: living spec "{living_path}" has human edits to requirements previously merged from this change; '
                                "reconcile those edits into the delta spec before re-running merge --write"
                            )
                            continue
                removed_or_renamed = sets["removed"] | set(froms)
                surviving_living = [lb for lb in check_blocks if norm(lb.name) not in removed_or_renamed]
                for b in d.added:
                    b_norm = norm(b.name)
                    b_title = norm(_strip_req_id(b.name))
                    b_ids = REQ_ID_RE.findall(b.name)
                    for lb in surviving_living:
                        lb_norm = norm(lb.name)
                        lb_title = norm(_strip_req_id(lb.name))
                        if b_norm == lb_norm or (b_title and lb_title and b_title == lb_title):
                            errors.append(
                                f'{rel}:{b.line_no}: ADDED "{b.name}" already exists in living spec '
                                f'(as "{lb.name}"); use MODIFIED instead'
                            )
                        lb_ids = REQ_ID_RE.findall(lb.name)
                        for rid in b_ids:
                            if rid in lb_ids:
                                errors.append(
                                    f'{rel}:{b.line_no}: ADDED "{b.name}" collides with existing {rid} '
                                    f'in living spec ("{lb.name}")'
                                )
                if pending_resync and not orphans:
                    warnings.append(
                        f"{rel}: living spec is out of sync with prior merge of this delta; "
                        "rerun `spec_check.py merge --write` to resync before archiving"
                    )
                if d.purpose is not None and not (pending_resync and not resync_base_exists):
                    warnings.append(f"{rel}: ## Purpose belongs only in a delta that creates a new capability")
        elif d.purpose is not None and (d.modified or d.removed or d.renamed):
            warnings.append(f"{rel}: ## Purpose belongs only in a delta that creates a new capability")
        if d.purpose is not None and purpose_is_placeholder(d.purpose):
            errors.append(f"{rel}: ## Purpose is a TBD/TODO placeholder; say what the capability is for "
                          "before it is merged into a living spec")

    # Bidirectional [REQ-ID] & [DEC-NN] traceability across task files
    if task_files:
        task_req_ids: set[str] = set()
        task_dec_ids: set[str] = set()
        for _, tf in task_files:
            visible_text = "\n".join(strip_fences(tf.read_text(encoding="utf-8").splitlines()))
            task_req_ids.update(REQ_ID_RE.findall(visible_text))
            task_dec_ids.update(DEC_ID_RE.findall(visible_text))
        for rid in sorted(delta_req_ids - task_req_ids):
            errors.append(f"tasks.md: delta requirement {rid} is not claimed by any slice/task")
        for rid in sorted(task_req_ids - (delta_req_ids | renamed_from_ids)):
            errors.append(f"tasks.md: references unknown requirement {rid} not present in delta specs")
        for did in sorted(task_dec_ids - proposal_dec_ids):
            errors.append(f"tasks.md: references unknown decision {did} not present in proposal.md")

    # Detect capability delta files removed AFTER a prior merge --write (orphaned living spec)
    cur_delta_caps = {cap for cap, _ in deltas}
    for _rpath, rdata in _list_change_receipts(change):
        rcap = str(rdata.get("capability") or "")
        rliv_s = str(rdata.get("living_path") or "")
        if not rcap or rcap in cur_delta_caps or not rliv_s:
            continue
        rliv = Path(rliv_s)
        if not rliv.is_file():
            continue
        base_ex = bool(rdata.get("base_exists"))
        base_txt = rdata.get("base_text") if isinstance(rdata.get("base_text"), str) else None
        cur_liv_txt = rliv.read_text(encoding="utf-8", errors="replace")
        if base_ex and base_txt is not None and cur_liv_txt == base_txt:
            continue
        msg_oc = (
            f'living spec "{rliv.name}" (capability "{rcap}") was previously merged from this change '
            "but its delta spec has since been removed; rerun `spec_check.py merge --write` to roll it back before archiving"
        )
        if allow_resync:
            warnings.append(msg_oc)
        else:
            errors.append(msg_oc)

    # Controlled File Plan validation (always) + explicit [NO-FILE-PLAN] warning + H3 repo_root existence check
    file_ops = _extract_file_ops(change)
    fp_mode = file_plan_status(change, repo_root=repo_root, cap_status=cap_status)
    if fp_mode == "degraded_single_file":
        warnings.append(
            "[NO-FILE-PLAN] scope check degraded to 1 non-structural production file; "
            "declare `## File Plan` (`- [Create|Modify|Delete] <path>`) in `design.md` or `tasks.md` before multi-file edits"
        )
    elif fp_mode == "disabled_legacy":
        warnings.append(
            "[NO-FILE-PLAN] file-scope whitelist NOT active for historical/drain-only change "
            "(only structural boundaries remain guarded)"
        )
    tasks_done, _ = _count_change_tasks(change)
    pre_impl_existence = tasks_done == 0 and phase not in ("implementing", "verified")
    for label, op, rel_path in file_ops:
        pat_err = validate_file_plan_pattern(rel_path)
        if pat_err:
            errors.append(f"{label}: invalid File Plan pattern `{rel_path}` ({pat_err})")
            continue
        if repo_root is not None and not is_file_plan_glob(rel_path):
            target = repo_root / rel_path
            if op == "create" and pre_impl_existence and target.exists():
                errors.append(f"{label}: [Create] {rel_path} already exists in repo")
            elif op == "delete" and pre_impl_existence and not target.exists():
                errors.append(f"{label}: [Delete] {rel_path} does not exist in repo")
            elif op == "modify" and not target.exists():
                errors.append(f"{label}: [Modify] {rel_path} does not exist in repo")

    # [DEC-03] Per-change scope & age soft warnings / hard limits / Git HWM [DRAIN-ONLY]
    legacy_unscoped = bool(cap_status["legacy_unscoped"])
    hist_over_reqs = bool(cap_status["hist_over_reqs"])
    hist_over_caps = bool(cap_status["hist_over_caps"])
    base_reqs = int(cap_status["base_reqs"])
    base_caps = int(cap_status["base_caps"])
    ratchet_exceeded = list(cap_status["ratchet_exceeded_reasons"])
    max_deltas_limit = int(cap_status["max_deltas_limit"])
    caps_count = len(deltas)
    age_days = cap_status["age_days"]

    for r_err in ratchet_exceeded:
        errors.append(f"[DRAIN-ONLY] ratchet exceeded: {r_err}; split new scope into a new change package")

    if total > max_deltas_limit:
        if legacy_unscoped or (hist_over_reqs and not ratchet_exceeded):
            base_note = f" (historical baseline={base_reqs})" if hist_over_reqs else ""
            warnings.append(
                f"[DRAIN-ONLY] {total} requirement deltas exceed limit {max_deltas_limit}{base_note}; "
                "finish existing tasks and archive without adding new requirements"
            )
        elif not ratchet_exceeded:
            errors.append(
                f"{total} requirement deltas in one change exceed hard limit of {max_deltas_limit}; "
                "split into smaller changes (or have a human set `max_deltas:` in .openspec.yaml)"
            )
    elif total > MAX_DELTAS:
        warnings.append(f"{total} requirement deltas in one change; consider splitting it (over {MAX_DELTAS})")

    if caps_count > MAX_CAPABILITIES_HARD:
        if legacy_unscoped or (hist_over_caps and not ratchet_exceeded):
            base_note = f" (historical baseline={base_caps})" if hist_over_caps else ""
            warnings.append(
                f"[DRAIN-ONLY] {caps_count} capabilities exceed limit {MAX_CAPABILITIES_HARD}{base_note}; "
                "finish existing tasks and archive without adding new capabilities"
            )
        elif not ratchet_exceeded:
            errors.append(
                f"{caps_count} capabilities in one change exceed hard limit of {MAX_CAPABILITIES_HARD}; "
                "split into focused capability changes (or have a human mark `legacy_unscoped: true` for pre-existing packages)"
            )
    elif caps_count > MAX_CAPABILITIES_SOFT:
        warnings.append(f"{caps_count} capabilities in one change; consider splitting it (over {MAX_CAPABILITIES_SOFT})")

    if isinstance(age_days, int):
        if age_days > MAX_AGE_DAYS_HARD:
            warnings.append(
                f"[DRAIN-ONLY] change has been open {age_days} days (over {MAX_AGE_DAYS_HARD}d); "
                "freeze scope and finish/archive without adding new capabilities or requirements"
            )
        elif age_days > MAX_AGE_DAYS_SOFT:
            warnings.append(f"change has been open {age_days} days (over {MAX_AGE_DAYS_SOFT}d); consider finishing and archiving")

    # Freezing a change (`phase: verified`) requires zero ESCALATE markers and zero uncovered [REQ-ID]s
    if phase == "verified" and not allow_resync:
        v_drift, _ = drift_report(change, repo_root=repo_root, git_base=None, auto_git=False)
        for df in v_drift:
            if df.startswith(("ESCALATE", "UNCOVERED_REQ:")):
                errors.append(f"phase=verified requires clean drift before freezing: {df}")

    return errors, warnings


def _find_living_spec_for_change(change: Path, cap: str, repo_root: Path | None = None) -> Path | None:
    """Locate an existing living spec matching capability `cap` relative to a change folder."""
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.extend([
            repo_root / "openspec" / "specs" / cap / "spec.md",
            repo_root / "specs" / cap / "spec.md",
        ])
    resolved = change.resolve()
    # changes/<slug> or changes/archive/<slug> under openspec/changes/, specs/changes/, or <repo>/changes/
    changes_dir = resolved.parent.parent if resolved.parent.name == "archive" else resolved.parent
    parent_root = changes_dir.parent
    candidates.extend([
        parent_root / "specs" / cap / "spec.md",
        parent_root / "openspec" / "specs" / cap / "spec.md",
        parent_root / cap / "spec.md",
    ])
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


class MergeError(Exception):
    pass


def _replace_requirements_blocks(existing_text: str, blocks: list[Block]) -> str:
    """Replace only the `### Requirement:` blocks in `## Requirements`, preserving frontmatter, preamble, and intros."""
    lines = existing_text.splitlines()
    req_hdr_idx = next((i for i, ln in enumerate(lines) if re.match(r"^##\s+Requirements\s*$", ln, re.I)), None)
    if req_hdr_idx is None:
        raise MergeError("living spec has no ## Requirements section")
    # Find where ## Requirements ends (next top-level ## heading or EOF)
    req_end_idx = len(lines)
    for i in range(req_hdr_idx + 1, len(lines)):
        if re.match(r"^##\s+", lines[i]):
            req_end_idx = i
            break
    # Preserve any intro text inside ## Requirements before the first ### Requirement:
    first_block_idx = req_end_idx
    for i in range(req_hdr_idx + 1, req_end_idx):
        if REQ_RE.match(lines[i]):
            first_block_idx = i
            break
    head = lines[:first_block_idx]
    while head and not head[-1].strip():
        head.pop()
    tail = lines[req_end_idx:]
    rendered: list[str] = list(head) + [""]
    for b in blocks:
        rendered += b.lines + [""]
    if tail:
        rendered += tail
    return "\n".join(rendered).rstrip() + "\n"


def render_living(title: str, purpose: list[str], blocks: list[Block]) -> str:
    out = [f"# {title}", "", "## Purpose", ""]
    out += [ln for ln in _trim(purpose)]
    out += ["", "## Requirements", ""]
    for b in blocks:
        out += b.lines + [""]
    return "\n".join(out).rstrip() + "\n"


def _trim(lines: list[str]) -> list[str]:
    lines = list(lines)
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def _find(blocks: list[Block], name: str, cap: str, op: str) -> int:
    for i, b in enumerate(blocks):
        if b.name.strip() == name.strip():
            return i
    for b in blocks:
        if norm(b.name) == norm(name):
            raise MergeError(f'{cap}: {op} "{name}" not found, but "{b.name}" exists; fix the header to match it exactly')
    raise MergeError(f'{cap}: {op} target "{name}" not found in the living spec')


def _plan_capability_with_base(
    delta: Delta, living_path: Path, retire: set[str], change: Path | None = None
) -> tuple[str | None, bool, str | None]:
    """Plan capability merge; returns (new_text_or_None, base_exists, base_text).

    Only rewinds via an explicit merge receipt whose merged output still matches the living spec
    (never clobbers uncommitted human edits to Purpose or requirements!).
    """
    cap = delta.capability
    base_exists = living_path.exists()
    base_text: str | None = living_path.read_text(encoding="utf-8") if base_exists else None
    receipt: dict[str, object] | None = None
    if change is not None and base_exists and base_text is not None:
        receipt = _read_merge_receipt(change, living_path)
        if receipt is not None:
            # Living spec reverted back to any recorded pre-merge base (`git restore` / `stash`) -> clean first merge
            if _receipt_matches_known_base(base_text, receipt, living_path):
                receipt = None
            else:
                can_resync, r_base_exists, r_base_text, _ = _reconstruct_base_from_receipt(living_path, base_text, receipt)
                if not can_resync:
                    raise MergeError(
                        f'{cap}: living spec "{living_path}" has human edits to requirements previously merged from this change; '
                        "reconcile those edits into the delta spec before re-running merge --write"
                    )
                base_exists = r_base_exists
                base_text = r_base_text

    if base_exists and base_text is not None:
        doc = parse_doc_text(base_text, living_path)
        title = next((ln[2:].strip() for ln in doc.preamble if ln.startswith("# ")), cap)
        purpose = doc.section("Purpose") or []
        req_body = doc.section("Requirements")
        if req_body is None:
            raise MergeError(f"{cap}: living spec has no ## Requirements section")
        line_no = next(n for h, _, n in doc.sections if h.lower() == "requirements")
        blocks, _ = parse_blocks(req_body, line_no)
    else:
        if delta.modified or delta.removed or delta.renamed:
            raise MergeError(f"{cap}: no living spec exists, so only ADDED (with ## Purpose) is valid")
        if not delta.purpose or not any(x.strip() for x in delta.purpose):
            raise MergeError(f"{cap}: a new capability needs ## Purpose in its delta")
        title = next((ln[2:].replace("(Delta)", "").strip() for ln in parse_doc(delta.path).preamble
                      if ln.startswith("# ")), cap)
        purpose, blocks = delta.purpose, []

    orig_by_norm = {norm(b.name): b for b in blocks}
    blocks = list(blocks)
    for frm, to in delta.renamed:
        i = _find(blocks, frm, cap, "RENAMED")
        for b in blocks:
            if norm(b.name) == norm(to):
                raise MergeError(f'{cap}: RENAMED target "{to}" already exists' +
                                 ("" if b.name.strip() == to.strip() else f' (as "{b.name}", differing only in case or spacing)'))
        old = blocks[i]
        blocks[i] = Block(to, [f"### Requirement: {to}"] + old.lines[1:], old.line_no)
    for rem in delta.removed:
        blocks.pop(_find(blocks, rem.name, cap, "REMOVED"))
    for mod in delta.modified:
        i = _find(blocks, mod.name, cap, "MODIFIED")
        living_names = {norm(s) for s in blocks[i].scenarios}
        kept_names = {norm(x) for x in mod.scenarios}
        dropped = {norm(x) for x in mod.removed_scenarios}
        for name in mod.removed_scenarios:
            if norm(name) not in living_names:
                raise MergeError(f'{cap}: MODIFIED "{mod.name}" marks scenario "{name}" removed, but the living '
                                 "requirement has no such scenario; fix the name")
            if norm(name) in kept_names:
                raise MergeError(f'{cap}: MODIFIED "{mod.name}" marks scenario "{name}" removed but still contains it')
        missing = [s for s in blocks[i].scenarios if norm(s) not in kept_names | dropped]
        if missing:
            raise MergeError(f'{cap}: MODIFIED "{mod.name}" drops scenario(s) the living spec has: '
                             + ", ".join(f'"{s}"' for s in missing)
                             + '; copy the full block (law 4) or mark each intended removal with '
                             '"<!-- removed scenario: <name> — <reason> -->"')
        blocks[i] = Block(blocks[i].name, mod.without_markers(), blocks[i].line_no)

    # On first merge (no receipt), refuse to silently clobber uncommitted local edits to targeted blocks
    if receipt is None and base_exists and base_text is not None and (delta.modified or delta.removed or delta.renamed):
        head_text = _git_show_head_file(living_path)
        if head_text is not None and head_text != base_text:
            head_by_norm = {norm(b.name): b for b in _parse_living_blocks_from_text(head_text, living_path)}
            targeted = [m.name for m in delta.modified] + [r.name for r in delta.removed] + [f for f, _ in delta.renamed]
            for tname in targeted:
                tn = norm(tname)
                cb = orig_by_norm.get(tn)
                hb = head_by_norm.get(tn)
                if cb is not None and (hb is None or cb.canonical_body() != hb.canonical_body()):
                    raise MergeError(
                        f'{cap}: living spec has uncommitted local edits to "{cb.name}" vs git HEAD; '
                        "reconcile or commit those edits before merging so they are not overwritten"
                    )
    for add in delta.added:
        for b in blocks:
            if norm(b.name) == norm(add.name):
                raise MergeError(f'{cap}: ADDED "{add.name}" already exists' +
                                 ("" if b.name.strip() == add.name.strip() else f' as "{b.name}"; use MODIFIED with that exact header'))
        ids = REQ_ID_RE.findall(add.name)
        for b in blocks:
            if ids and ids[0] in b.name:
                raise MergeError(f'{cap}: ADDED "{add.name}" reuses ID {ids[0]} already on "{b.name}"')
        blocks.append(add)

    if not blocks:
        if cap not in retire:
            raise MergeError(f"{cap}: these deltas remove every requirement; rerun with --retire {cap} "
                             "after confirming the capability should be deleted")
        return None, base_exists, base_text
    if base_exists and base_text is not None:
        return _replace_requirements_blocks(base_text, blocks), base_exists, base_text
    return render_living(title, purpose, blocks), base_exists, base_text


def plan_capability(delta: Delta, living_path: Path, retire: set[str], change: Path | None = None) -> str | None:
    """Return the new living-spec text, or None when the capability is retired."""
    text, _, _ = _plan_capability_with_base(delta, living_path, retire, change=change)
    return text


def _approved_sibling_declared_files(change: Path, managed_root: Path | None) -> set[str]:
    """Return union of declared File Plan paths across all approved active sibling changes in `managed_root`."""
    if managed_root is None:
        return set()
    ch_res = change.resolve()
    out: set[str] = set()
    for cr in (managed_root / "openspec" / "changes", managed_root / "specs" / "changes", managed_root / "changes"):
        if not cr.is_dir():
            continue
        for d in sorted(cr.iterdir()):
            if not d.is_dir() or d.name == "archive" or d.name.startswith("."):
                continue
            if d.resolve() == ch_res:
                continue
            prop = d / "proposal.md"
            if not prop.is_file() or _unchecked_signoff_items(prop):
                continue
            out.update(p for _, _, p in _extract_file_ops(d))
    return out


def merge_change(change: Path, specs_root: Path, write: bool, retire: set[str], *, strict_drift: bool = False) -> list[str]:
    errors, warnings = validate_change(change, require_signoff=True, allow_resync=True)
    if errors:
        raise MergeError("validation failed; fix these first:\n  " + "\n  ".join(errors))

    # Inline drift check (monorepo-aware and parallel-change-aware):
    # ESCALATE always aborts; UNASKED warns by default (or aborts with --strict-drift) so unrelated hotfixes don't deadlock valid merges.
    managed_root = find_managed_root(change)
    sibling_declared = _approved_sibling_declared_files(change, managed_root)
    drift_findings, _ = drift_report(
        change, specs_root=specs_root, git_base=None, repo_root=managed_root,
        auto_git=True, extra_declared=sibling_declared,
    )
    hard_prefixes = ("ESCALATE", "UNASKED:") if strict_drift else ("ESCALATE",)
    hard_drift = [df for df in drift_findings if df.startswith(hard_prefixes)]
    if hard_drift:
        raise MergeError("drift check failed before merge; resolve first:\n  " + "\n  ".join(hard_drift))
    if not strict_drift:
        for df in drift_findings:
            if df.startswith("UNASKED:"):
                warnings.append(f"[DRIFT] {df}")
    soft_uncovered = [df for df in drift_findings if df.startswith("UNCOVERED_REQ:")]
    soft_unfinished = [df for df in drift_findings if df.startswith("UNFINISHED_TASK")]
    if soft_uncovered:
        sample = ", ".join(s.split()[1] for s in soft_uncovered[:5] if len(s.split()) > 1)
        warnings.append(f"[DRIFT] {len(soft_uncovered)} uncovered requirement(s) remain ({sample}); complete or split before archiving")
    elif soft_unfinished:
        warnings.append(f"[DRIFT] {len(soft_unfinished)} unfinished task(s) remain; finish before archiving")

    # Non-blocking retrospective reminder when changes/<slug>/learnings.md has candidate lessons
    learnings_f = change / "learnings.md"
    if learnings_f.is_file() and learnings_f.read_text(encoding="utf-8", errors="replace").strip():
        warnings.append(
            f"[LEARNINGS] changes/{change.name}/learnings.md has candidate lessons; "
            "review items with `cue + lesson + evidence` for human-approved promotion before archiving"
        )

    plan: list[tuple[Path, str | None, Delta | None, bool, str | None, Path | None]] = []
    planned_by_path: dict[Path, str | None] = {}
    cur_caps: set[str] = set()
    for cap, path in find_deltas(change, []):
        cur_caps.add(cap)
        delta = parse_delta(path, cap, [], [])
        living = specs_root / cap / "spec.md"
        planned_text, base_ex, base_txt = _plan_capability_with_base(delta, living, retire, change=change)
        plan.append((living, planned_text, delta, base_ex, base_txt, None))
        planned_by_path[living.resolve()] = planned_text

    # Roll back living specs whose capability delta was deleted after a prior merge --write
    for rpath, rdata in _list_change_receipts(change, specs_root=specs_root):
        rcap = str(rdata.get("capability") or "")
        rliv_s = str(rdata.get("living_path") or "")
        if not rcap or rcap in cur_caps or not rliv_s:
            continue
        rliv = Path(rliv_s)
        if not rliv.is_file():
            continue
        cur_txt = rliv.read_text(encoding="utf-8", errors="replace")
        r_orig_exists = bool(rdata.get("base_exists"))
        r_orig_text = rdata.get("base_text") if isinstance(rdata.get("base_text"), str) else None
        if r_orig_exists and r_orig_text is not None and _sha256_text(cur_txt) == _sha256_text(r_orig_text):
            continue
        can_resync, r_base_ex, r_base_txt, _ = _reconstruct_base_from_receipt(rliv, cur_txt, rdata)
        if not can_resync:
            raise MergeError(
                f'{rcap}: capability delta was removed after merge, but "{rliv}" has human edits to merged requirements; '
                "reconcile manually before re-merging"
            )
        rolled = r_base_txt if (r_base_ex and r_base_txt is not None) else None
        plan.append((rliv, rolled, None, r_base_ex, r_base_txt, rpath))
        planned_by_path[rliv.resolve()] = rolled

    # Global [REQ-ID] uniqueness across all living specs (existing untouched + planned).
    global_ids: dict[str, str] = {}
    all_specs: dict[Path, str] = {}
    if specs_root.is_dir():
        for existing in sorted(specs_root.rglob("spec.md")):
            if "changes" in existing.parts:
                continue
            resolved = existing.resolve()
            if resolved not in planned_by_path:
                all_specs[resolved] = existing.read_text(encoding="utf-8")
    for p_res, text in planned_by_path.items():
        if text is not None:
            all_specs[p_res] = text
    for spec_path, spec_text in sorted(all_specs.items()):
        for ln in strip_fences(spec_text.splitlines()):
            m = REQ_RE.match(ln)
            if not m:
                continue
            req_name = m.group(1)
            for rid in REQ_ID_RE.findall(req_name):
                where = f'{spec_path.name} ("{req_name}")'
                if rid in global_ids:
                    raise MergeError(f"duplicate {rid} across capabilities: {global_ids[rid]} and {where}")
                global_ids[rid] = where

    report = [f"warning: {w}" for w in warnings]
    for living, text, delta_obj, _bex, _btxt, _orp_rec in plan:
        verb = "rollback-remove" if (delta_obj is None and text is None) else (
            "rollback" if delta_obj is None else ("retire" if text is None else ("update" if living.exists() else "create"))
        )
        report.append(f"{verb} {living}")
    if write:
        root_res = specs_root.resolve()
        for living, text, delta, base_ex, base_txt, orp_rec in plan:
            if text is None:
                if living.exists():
                    living.unlink()
                if orp_rec is not None:
                    try:
                        orp_rec.unlink(missing_ok=True)
                    except OSError:
                        pass
                else:
                    _delete_merge_receipt(change, living)
                parent = living.parent.resolve()
                while parent != root_res and parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
                    parent = parent.parent
            else:
                living.parent.mkdir(parents=True, exist_ok=True)
                living.write_text(text, encoding="utf-8")
                if delta is None:
                    if orp_rec is not None:
                        try:
                            orp_rec.unlink(missing_ok=True)
                        except OSError:
                            pass
                else:
                    prev_rec = _read_merge_receipt(change, living)
                    known_base_shas: set[str] = set()
                    known_merged_shas: set[str] = set()
                    orig_base_exists = base_ex
                    orig_base_text = base_txt
                    if prev_rec is not None:
                        if isinstance(prev_rec.get("known_base_shas"), list):
                            known_base_shas.update(str(x) for x in prev_rec["known_base_shas"] if isinstance(x, str))
                        if prev_rec.get("base_exists") and isinstance(prev_rec.get("base_text"), str):
                            known_base_shas.add(_sha256_text(prev_rec["base_text"]))
                        if isinstance(prev_rec.get("known_merged_shas"), list):
                            known_merged_shas.update(str(x) for x in prev_rec["known_merged_shas"] if isinstance(x, str))
                        if isinstance(prev_rec.get("merged_sha256"), str) and prev_rec["merged_sha256"]:
                            known_merged_shas.add(prev_rec["merged_sha256"])
                        if "orig_base_exists" in prev_rec:
                            orig_base_exists = bool(prev_rec["orig_base_exists"])
                            orig_base_text = prev_rec.get("orig_base_text") if isinstance(prev_rec.get("orig_base_text"), str) else None
                        else:
                            orig_base_exists = bool(prev_rec.get("base_exists"))
                            orig_base_text = prev_rec.get("base_text") if isinstance(prev_rec.get("base_text"), str) else None
                    else:
                        head_at_first_merge = _git_show_head_file(living)
                        if head_at_first_merge is not None:
                            known_base_shas.add(_sha256_text(head_at_first_merge))
                    if base_ex and base_txt is not None:
                        known_base_shas.add(_sha256_text(base_txt))
                    new_merged_sha = _sha256_text(text)
                    known_merged_shas.add(new_merged_sha)
                    try:
                        ch_ino = change.stat().st_ino
                    except OSError:
                        ch_ino = None
                    prop_file = change / "proposal.md"
                    prop_sha = ""
                    if prop_file.is_file():
                        try:
                            prop_sha = hashlib.sha256(prop_file.read_bytes()).hexdigest()
                        except OSError:
                            prop_sha = ""
                    _write_merge_receipt(change, living, {
                        "change_dir": str(change.resolve()),
                        "change_dir_ino": ch_ino,
                        "proposal_sha256": prop_sha,
                        "archive_snapshot": _archive_dir_names_for_change(change),
                        "living_path": str(living.resolve()),
                        "capability": delta.capability,
                        "base_exists": base_ex,
                        "base_text": base_txt,
                        "orig_base_exists": orig_base_exists,
                        "orig_base_text": orig_base_text,
                        "known_base_shas": sorted(known_base_shas),
                        "known_merged_shas": sorted(known_merged_shas),
                        "merged_text": text,
                        "merged_sha256": new_merged_sha,
                        "added_names": [b.name for b in delta.added],
                        "modified_names": [b.name for b in delta.modified],
                        "removed_names": [b.name for b in delta.removed],
                        "renamed_pairs": [[f, t] for f, t in delta.renamed],
                    })
        report.append(f"wrote {len(plan)} capability spec(s); now run audit, then move the change to changes/archive/")
    else:
        report.append("dry run: nothing written (add --write)")
    return report


# --- audit ----------------------------------------------------------------------------------

def audit_living(path: Path) -> list[str]:
    errors: list[str] = []
    doc = parse_doc(path)
    heads = [h.lower() for h, _, _ in doc.sections]
    if heads.count("purpose") != 1 or heads.count("requirements") != 1:
        errors.append(f"{path}: needs exactly one ## Purpose and one ## Requirements")
    for h, _, n in doc.sections:
        if DELTA_HEADER_RE.match("## " + h):
            errors.append(f"{path}:{n}: leftover delta header ## {h}")
        elif h.lower() not in ("purpose", "requirements"):
            errors.append(f"{path}:{n}: unexpected section ## {h} in a living spec")
    purpose = doc.section("Purpose")
    if purpose is not None and purpose_is_placeholder(purpose):
        n = next(n for h, _, n in doc.sections if h.lower() == "purpose")
        errors.append(f"{path}:{n}: ## Purpose is still a TBD/TODO placeholder; write what the capability is for")
    body = doc.section("Requirements") or []
    line_no = next((n for h, _, n in doc.sections if h.lower() == "requirements"), 0)
    blocks, _ = parse_blocks(body, line_no)
    names = [norm(b.name) for b in blocks]
    for n in {x for x in names if names.count(x) > 1}:
        errors.append(f'{path}: duplicate requirement "{n}"')
    ids = [i for b in blocks for i in REQ_ID_RE.findall(b.name)]
    for i in {x for x in ids if ids.count(x) > 1}:
        errors.append(f"{path}: duplicate ID {i}")
    is_legacy_openspec = "openspec" in path.resolve().parts
    for b in blocks:
        # In legacy openspec/ repos, pre-existing ID-less requirements stay valid (spec/SKILL.md Iron Law 2).
        id_err = not (is_legacy_openspec and not REQ_ID_RE.search(b.name))
        check_requirement(b, "Requirement", str(path), errors, [], need_id=True, id_is_error=id_err)
    for i, ln in enumerate(strip_fences(path.read_text(encoding="utf-8").splitlines()), 1):
        if CHANGELOG_RE.search(ln):
            errors.append(f"{path}:{i}: looks like changelog or date text; living specs hold current behaviour only: {ln.strip()[:60]!r}")
    return errors


# --- init / overlap / drift -----------------------------------------------------------------

def init_specs(root: Path, dir_name: str = "specs") -> list[str]:
    """Initialize a lightweight managed specs/changes skeleton (idempotent)."""
    if dir_name == "openspec":
        specs_dir = root / "openspec" / "specs"
        changes_dir = root / "openspec" / "changes"
    else:
        specs_dir = root / "specs"
        changes_dir = root / "specs" / "changes"
    specs_dir.mkdir(parents=True, exist_ok=True)
    changes_dir.mkdir(parents=True, exist_ok=True)
    index_path = specs_dir / "index.md"
    notes: list[str] = []
    if not index_path.exists():
        index_path.write_text(
            "# Specs Index\n\n<!-- check-indexes:start -->\n| Capability | Spec |\n|---|---|\n<!-- check-indexes:end -->\n",
            encoding="utf-8",
        )
        notes.append(f"created {index_path}")
    else:
        notes.append(f"kept existing {index_path}")
    notes.append(f"ready {changes_dir}")
    return notes


def _git_output(cwd: Path, args: list[str]) -> str | None:
    try:
        res = subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=cwd, capture_output=True, text=True, check=False)
    except OSError:
        return None
    return res.stdout if res.returncode == 0 else None


def _change_content_digest(ch: Path) -> str:
    """Deterministic digest of a change's tracked spec/task/proposal files (deduplicates inherited worktree copies)."""
    h = hashlib.sha256()
    files: list[tuple[str, Path]] = []
    for name in ("proposal.md", "design.md", "tasks.md", ".openspec.yaml"):
        fp = ch / name
        if fp.is_file():
            files.append((name, fp))
    sp_dir = ch / "specs"
    if sp_dir.is_dir():
        for sp in sorted(sp_dir.rglob("spec.md")):
            if sp.is_file():
                files.append((sp.relative_to(ch).as_posix(), sp))
    for rel_p, fp in sorted(files):
        try:
            h.update(rel_p.encode("utf-8"))
            h.update(b"\x00")
            h.update(fp.read_bytes())
            h.update(b"\x00")
        except OSError:
            continue
    return h.hexdigest()


def _discover_active_changes(changes_root: Path, include_worktrees: bool = True) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    seen_dirs: set[Path] = set()
    primary_digests: dict[str, str] = {}

    def scan(root_dir: Path, prefix: str = "") -> None:
        if not root_dir.is_dir():
            return
        for entry in sorted(root_dir.iterdir()):
            if not entry.is_dir() or entry.name == "archive" or entry.name.startswith("."):
                continue
            res = entry.resolve()
            if res in seen_dirs:
                continue
            meta_file = entry / ".openspec.yaml"
            if meta_file.is_file():
                meta = _parse_simple_yaml(meta_file)
                if str(meta.get("phase", "")).lower() in ("draft", "parked"):
                    continue
            # A sibling worktree carrying an untouched inherited copy of the SAME change slug is not a self-conflict
            if prefix and entry.name in primary_digests and _change_content_digest(entry) == primary_digests[entry.name]:
                continue
            seen_dirs.add(res)
            if not prefix:
                primary_digests[entry.name] = _change_content_digest(entry)
            label = f"{prefix}{entry.name}" if prefix else entry.name
            found.append((label, entry))

    scan(changes_root)
    if include_worktrees and changes_root.exists():
        top_out = _git_output(changes_root, ["rev-parse", "--show-toplevel"])
        wt_out = _git_output(changes_root, ["worktree", "list", "--porcelain"])
        if top_out and wt_out:
            top = Path(top_out.strip()).resolve()
            try:
                rel_changes = changes_root.resolve().relative_to(top)
            except ValueError:
                rel_changes = None
            if rel_changes is not None:
                for ln in wt_out.splitlines():
                    if not ln.startswith("worktree "):
                        continue
                    wt_path = Path(ln[len("worktree "):].strip()).resolve()
                    if wt_path == top:
                        continue
                    scan(wt_path / rel_changes, prefix=f"{wt_path.name}:")
    return found


def check_overlap_roots(changes_roots: list[Path], include_worktrees: bool = True) -> list[str]:
    """Detect capability, [REQ-ID], and target-file collisions across one or more change roots and worktrees."""
    changes: list[tuple[str, Path]] = []
    seen_dirs: set[Path] = set()
    for cr in changes_roots:
        if not cr.is_dir():
            continue
        for label, ch in _discover_active_changes(cr, include_worktrees=include_worktrees):
            res = ch.resolve()
            if res in seen_dirs:
                continue
            seen_dirs.add(res)
            changes.append((label, ch))
    cap_owners: dict[str, list[str]] = {}
    req_owners: dict[str, list[str]] = {}
    file_owners: dict[str, list[str]] = {}
    change_patterns: list[tuple[str, list[str]]] = []

    for label, ch in changes:
        seen_caps: set[str] = set()
        seen_reqs: set[str] = set()
        for cap, sp in find_deltas(ch, []):
            seen_caps.add(cap)
            for ln in strip_fences(sp.read_text(encoding="utf-8").splitlines()):
                if REQ_RE.match(ln) or RENAME_RE.match(ln):
                    seen_reqs.update(REQ_ID_RE.findall(ln))
        for cap in sorted(seen_caps):
            cap_owners.setdefault(cap, []).append(label)
        for rid in sorted(seen_reqs):
            req_owners.setdefault(rid, []).append(label)
        pats = sorted({p for _, _, p in _extract_file_ops(ch)})
        change_patterns.append((label, pats))
        for rel_path in pats:
            file_owners.setdefault(rel_path, []).append(label)

    collisions: list[str] = []
    for cap, owners in sorted(cap_owners.items()):
        if len(owners) > 1:
            collisions.append(f"capability overlap on '{cap}': {', '.join(owners)}")
    for rid, owners in sorted(req_owners.items()):
        if len(owners) > 1:
            collisions.append(f"requirement ID overlap on {rid}: {', '.join(owners)}")
    for fpath, owners in sorted(file_owners.items()):
        if len(owners) > 1:
            collisions.append(f"target file overlap on '{fpath}': {', '.join(owners)}")
    for idx_a in range(len(change_patterns)):
        label_a, pats_a = change_patterns[idx_a]
        for idx_b in range(idx_a + 1, len(change_patterns)):
            label_b, pats_b = change_patterns[idx_b]
            for pa in pats_a:
                for pb in pats_b:
                    if pa == pb:
                        continue
                    if file_plan_patterns_overlap(pa, pb):
                        collisions.append(f"target file overlap between '{pa}' ({label_a}) and '{pb}' ({label_b})")
    return collisions


def check_overlap(changes_root: Path, include_worktrees: bool = True) -> list[str]:
    """Detect capability, [REQ-ID], and target-file (exact + narrow glob) collisions across active changes and worktrees."""
    return check_overlap_roots([changes_root], include_worktrees=include_worktrees)


def _auto_detect_git_base(probe: Path, change: Path | None = None) -> tuple[Path | None, str | None, str]:
    """Return (git_top, base_ref, note) — prefers change first-commit parent (branch-wide), else HEAD (dirty) / HEAD~1."""
    top = _git_output(probe, ["rev-parse", "--show-toplevel"])
    if not top or not top.strip():
        return None, None, ""
    g_root = Path(top.strip()).resolve()
    if change is not None:
        try:
            rel_prop = (change / "proposal.md").resolve().relative_to(g_root).as_posix()
        except (ValueError, OSError, RuntimeError):
            rel_prop = ""
        if rel_prop and _git_file_exists_in_head(g_root, rel_prop):
            first_sha = _git_output(g_root, ["log", "--diff-filter=A", "--format=%H", "-1", "--", rel_prop])
            if first_sha and first_sha.strip():
                sha = first_sha.strip().splitlines()[-1]
                parent = _git_output(g_root, ["rev-parse", "--verify", f"{sha}~1"])
                if parent and parent.strip():
                    return g_root, f"{sha}~1", "auto-detected change baseline"
    st = _git_output(g_root, ["status", "--porcelain"])
    if st and st.strip():
        if _git_output(g_root, ["rev-parse", "--verify", "HEAD"]):
            return g_root, "HEAD", "auto-detected working tree"
        return g_root, None, ""
    if _git_output(g_root, ["rev-parse", "--verify", "HEAD~1"]):
        return g_root, "HEAD~1", "auto-detected last commit"
    return g_root, None, ""


def drift_report(change: Path, specs_root: Path | None = None, git_base: str | None = None,
                 repo_root: Path | None = None, *, full: bool = False,
                 auto_git: bool = False, extra_declared: set[str] | None = None) -> tuple[list[str], str]:
    """Generate an EGM Drift Report with explicit [NO-FILE-PLAN] scope status and 3-layer diff-focused folding."""
    findings: list[str] = []
    auto_note = ""
    eff_base = git_base
    managed_root = repo_root.resolve() if repo_root is not None else find_managed_root(change)
    git_top: Path | None = None
    if eff_base is None and auto_git:
        det_top, det_base, auto_note = _auto_detect_git_base(managed_root or change, change=change)
        git_top = det_top
        eff_base = det_base
    g_root = managed_root or git_top

    # 1. Open sign-off decisions
    for item in _unchecked_signoff_items(change / "proposal.md"):
        findings.append(f"OPEN_DECISION: {item}")

    # 2. Unchecked tasks & covered [REQ-ID]s
    checked_reqs: set[str] = set()
    unfinished_entries: list[tuple[str, str, set[str]]] = []  # (finding_str, label, req_ids_on_line)
    for label, tf in _task_files(change):
        visible_lines = strip_fences(tf.read_text(encoding="utf-8").splitlines())
        file_unchecked = 0
        file_checked = 0
        file_all_reqs: set[str] = set()
        for ln in visible_lines:
            file_all_reqs.update(REQ_ID_RE.findall(ln))
            if (m := UNCHECKED_BOX_RE.match(ln)):
                file_unchecked += 1
                body_s = m.group(1).strip()
                f_str = f"UNFINISHED_TASK ({label}): {body_s}"
                findings.append(f_str)
                unfinished_entries.append((f_str, label, set(REQ_ID_RE.findall(body_s))))
            elif (m := CHECKED_BOX_RE.match(ln)):
                file_checked += 1
                checked_reqs.update(REQ_ID_RE.findall(m.group(1)))
        if file_checked > 0 and file_unchecked == 0:
            checked_reqs.update(file_all_reqs)

    # 3. Uncovered delta [REQ-ID]s (track capability per REQ-ID for diff-focused grouping)
    delta_reqs: set[str] = set()
    req_to_cap: dict[str, str] = {}
    for cap, sp in find_deltas(change, []):
        for ln in strip_fences(sp.read_text(encoding="utf-8").splitlines()):
            if REQ_RE.match(ln):
                for rid in REQ_ID_RE.findall(ln):
                    delta_reqs.add(rid)
                    req_to_cap.setdefault(rid, cap)
            elif (mr := RENAME_RE.match(ln)):
                if mr.group(1).upper() == "TO":
                    for rid in REQ_ID_RE.findall(mr.group(2)):
                        delta_reqs.add(rid)
                        req_to_cap.setdefault(rid, cap)
    uncovered_entries: list[tuple[str, str, str]] = []  # (finding_str, rid, cap)
    for rid in sorted(delta_reqs - checked_reqs):
        cap_of = req_to_cap.get(rid, "")
        f_str = f"UNCOVERED_REQ: {rid} has no completed [x] task/slice"
        findings.append(f_str)
        uncovered_entries.append((f_str, rid, cap_of))

    # 4. Residual ESCALATE markers in change artifacts
    scan_files: list[tuple[str, Path]] = []
    for p in sorted(change.glob("*.md")):
        scan_files.append((p.name, p))
    scan_files.extend(_task_files(change))
    seen_scan: set[Path] = set()
    for label, p in scan_files:
        res = p.resolve()
        if res in seen_scan or not p.is_file():
            continue
        seen_scan.add(res)
        for i, ln in enumerate(strip_fences(p.read_text(encoding="utf-8").splitlines()), 1):
            if ESCALATE_RE.search(ln):
                findings.append(f"ESCALATE ({label}:{i}): {ln.strip()}")

    # 5. UNASKED / MISSING_FILE_PLAN git diff paths vs declared [Create|Modify|Delete] paths + focus extraction
    declared = {p for _, _, p in _extract_file_ops(change)}
    fp_mode = file_plan_status(change, repo_root=g_root)
    changed_paths: set[str] = set()
    focus_paths: list[str] = []
    focus_non_spec: list[str] = []
    focus_caps: set[str] = set()
    focus_req_ids: set[str] = set()
    if eff_base is not None:
        if git_top is None:
            top = _git_output(managed_root or change, ["rev-parse", "--show-toplevel"])
            git_top = Path(top.strip()).resolve() if (top and top.strip()) else (managed_root or change.parent)
        scope_root = managed_root if managed_root is not None else git_top
        pkg_prefix = ""
        try:
            rel_pkg = scope_root.resolve().relative_to(git_top.resolve()).as_posix()
            if rel_pkg and rel_pkg != ".":
                pkg_prefix = rel_pkg + "/"
        except (ValueError, OSError, RuntimeError):
            pkg_prefix = ""

        # Split scope_base (whole change branch for UNASKED) from focus_base (latest slice for backlog folding)
        focus_base = eff_base
        if git_base is None and auto_git:
            st_cur = _git_output(git_top, ["status", "--porcelain"])
            if st_cur and st_cur.strip() and _git_output(git_top, ["rev-parse", "--verify", "HEAD"]):
                focus_base = "HEAD"
            elif _git_output(git_top, ["rev-parse", "--verify", "HEAD~1"]):
                focus_base = "HEAD~1"

        diff_out = _git_output(git_top, ["diff", "--name-only", eff_base])
        if diff_out:
            changed_paths.update(ln.strip() for ln in diff_out.splitlines() if ln.strip())
        untracked = _git_output(git_top, ["ls-files", "--others", "--exclude-standard"])
        untracked_set = {ln.strip() for ln in (untracked or "").splitlines() if ln.strip()}
        changed_paths.update(untracked_set)

        focus_changed_raw: set[str] = set()
        if focus_base == eff_base:
            focus_changed_raw = set(changed_paths)
        else:
            f_diff = _git_output(git_top, ["diff", "--name-only", focus_base])
            if f_diff:
                focus_changed_raw.update(ln.strip() for ln in f_diff.splitlines() if ln.strip())
            if focus_base == "HEAD":
                focus_changed_raw.update(untracked_set)

        try:
            rel_change = change.resolve().relative_to(scope_root.resolve()).as_posix()
        except ValueError:
            rel_change = ""

        def _strip_pkg(raw_p: str) -> str | None:
            np = _norm_repo_rel(raw_p)
            if pkg_prefix:
                if not np.startswith(pkg_prefix):
                    return None
                return np[len(pkg_prefix):]
            return np

        non_spec_changed: list[str] = []
        for p in sorted(changed_paths):
            norm_p = _strip_pkg(p)
            if norm_p is None:
                continue
            if rel_change and (norm_p.startswith(rel_change + "/") or norm_p == rel_change):
                continue
            if norm_p.startswith(("specs/", "openspec/", "changes/", ".harness/")):
                continue
            non_spec_changed.append(norm_p)

        focus_non_spec: list[str] = []
        for p in sorted(focus_changed_raw):
            norm_p = _strip_pkg(p)
            if norm_p is None:
                continue
            if rel_change and norm_p.startswith(rel_change + "/"):
                sub_rel = norm_p[len(rel_change) + 1 :]
                if sub_rel.startswith("specs/") and sub_rel.endswith("/spec.md"):
                    focus_caps.add(sub_rel[len("specs/") : -len("/spec.md")])
                focus_paths.append(sub_rel)
                continue
            if rel_change and norm_p == rel_change:
                continue
            if norm_p.startswith(("specs/", "openspec/", "changes/", ".harness/")):
                continue
            if extra_declared and file_plan_matches(norm_p, extra_declared) and not (declared and file_plan_matches(norm_p, declared)):
                continue
            focus_non_spec.append(norm_p)
            focus_paths.append(norm_p)

        # Extract [REQ-ID]s touched in current slice (`focus_base`) of change artifacts
        if rel_change:
            git_rel_change = f"{pkg_prefix}{rel_change}" if pkg_prefix else rel_change
            ch_diff = _git_output(git_top, ["diff", "-U0", focus_base, "--", git_rel_change]) or ""
            for dln in ch_diff.splitlines():
                if dln.startswith(("+", "-")) and not dln.startswith(("+++", "---")):
                    focus_req_ids.update(REQ_ID_RE.findall(dln))
        # Match recently touched code paths to capabilities while excluding generic path stop-words
        _drift_stopwords = frozenset({
            "src", "app", "api", "lib", "libs", "pkg", "pkgs", "packages", "service", "services",
            "web", "core", "internal", "common", "shared", "utils", "util", "helpers", "helper",
            "models", "model", "views", "view", "routes", "route", "controllers", "controller",
            "components", "component", "cap", "spec", "specs", "test", "tests", "index", "main", "init",
        })
        code_tokens = {
            seg.lower() for fp in focus_non_spec
            for seg in re.split(r"[/._-]+", fp)
            if len(seg) >= 3 and not seg.isdigit() and seg.lower() not in _drift_stopwords
        }
        norm_focus_strs = [re.sub(r"[-]+", "_", fp.lower()) for fp in focus_non_spec]
        for cap_name in set(req_to_cap.values()):
            cap_norm = re.sub(r"[-]+", "_", cap_name.lower())
            if any(re.search(rf"(?:^|[/_.-]){re.escape(cap_norm)}(?:$|[/_.-])", s) for s in norm_focus_strs):
                focus_caps.add(cap_name)
                continue
            cap_toks = {
                seg.lower() for seg in re.split(r"[/._-]+", cap_name)
                if len(seg) >= 3 and not seg.isdigit() and seg.lower() not in _drift_stopwords
            }
            if cap_toks and (cap_toks & code_tokens):
                focus_caps.add(cap_name)
        effective_declared = declared | (extra_declared or set())
        if not declared:
            prod_changed = [p for p in non_spec_changed if is_production_source(p, allow_companion_configs=True, repo_root=scope_root)]
            struct_changed = [p for p in non_spec_changed if is_structural_boundary(p)]
            grandfathered = fp_mode == "disabled_legacy"
            if not grandfathered and (len(prod_changed) >= 2 or bool(struct_changed)):
                sample = ", ".join(sorted(set(prod_changed) | set(struct_changed))[:5])
                findings.append(
                    f"MISSING_FILE_PLAN: no [Create|Modify|Delete] File Plan declared, but "
                    f"{len(set(prod_changed) | set(struct_changed))} production/structural file(s) changed vs "
                    f"{eff_base} ({sample}); add a ## File Plan section"
                )
        else:
            for norm_p in non_spec_changed:
                if not (is_production_source(norm_p, allow_companion_configs=True, repo_root=scope_root) or is_structural_boundary(norm_p)):
                    continue
                if not file_plan_matches(norm_p, effective_declared):
                    findings.append(f"UNASKED: {norm_p} changed vs {eff_base} but not declared with [Create|Modify|Delete]")

    lines = ["## Drift Report", ""]
    if specs_root is not None:
        lines.append(f"- Specs root: `{specs_root}`")
    if eff_base is not None:
        note_s = f" ({auto_note})" if auto_note else ""
        lines.append(f"- Git base: `{eff_base}`{note_s}")
    if fp_mode == "degraded_single_file":
        lines.append(
            "- Scope check: DEGRADED (`[NO-FILE-PLAN]` — no `## File Plan` declared; "
            "guard enforces 1-file boundary, `UNASKED` whitelist inactive)"
        )
    elif fp_mode == "disabled_legacy":
        lines.append(
            "- Scope check: DEGRADED (`[NO-FILE-PLAN]` historical/drain-only change — "
            "`UNASKED` file-scope whitelist inactive; structural boundaries remain guarded)"
        )
    if not findings:
        lines.append("No drift detected.")
    else:
        layer1 = [f for f in findings if not f.startswith(("UNFINISHED_TASK", "UNCOVERED_REQ:"))]
        total_backlog_candidates = len(unfinished_entries) + len(uncovered_entries)
        use_layered = (not full) and total_backlog_candidates > 5 and (bool(focus_caps) or bool(focus_req_ids) or bool(focus_paths))
        if not use_layered:
            for f_item in findings:
                lines.append(f"- {f_item}")
        else:
            for f_item in layer1:
                lines.append(f"- {f_item}")
            focus_items: list[str] = []
            folded_tasks = 0
            folded_reqs: list[str] = []
            # Derive code_stems from focus_non_spec so editing tasks.md still folds unrelated tasks.
            # On single-capability changes, fold at task/slice granularity rather than capability granularity.
            code_stems = {Path(fp).stem.lower() for fp in focus_non_spec if len(Path(fp).stem) >= 3}
            single_cap = len(set(req_to_cap.values())) <= 1
            matched_task_rids: set[str] = set()
            for f_str, _lbl, line_rids in unfinished_entries:
                low_body = f_str.partition("): ")[2].lower() if "): " in f_str else f_str.lower()
                cap_match = (not single_cap) and any(req_to_cap.get(r) in focus_caps for r in line_rids)
                path_match = any(fp.lower() in low_body for fp in focus_non_spec) or any(st in low_body for st in code_stems)
                is_rel = bool(line_rids & focus_req_ids) or cap_match or path_match
                if is_rel:
                    focus_items.append(f_str)
                    matched_task_rids.update(line_rids)
                else:
                    folded_tasks += 1
            for f_str, rid, cap_of in uncovered_entries:
                cap_match = (not single_cap) and (cap_of in focus_caps)
                if rid in focus_req_ids or rid in matched_task_rids or cap_match:
                    focus_items.append(f_str)
                else:
                    folded_reqs.append(rid)
            if not focus_items and single_cap and total_backlog_candidates > 10:
                # Surface the next 3 upcoming items when no task explicitly names the edited path
                for f_str, _, _ in unfinished_entries[:3]:
                    focus_items.append(f_str)
                folded_tasks = max(0, len(unfinished_entries) - 3)
                for f_str, _, _ in uncovered_entries[:3]:
                    focus_items.append(f_str)
                folded_reqs = [rid for _, rid, _ in uncovered_entries[3:]]
            if focus_items:
                diff_lbl = ", ".join(f"`{p}`" for p in focus_paths[:4])
                lines.append("")
                lines.append(f"### Active Focus Gaps ({diff_lbl})")
                for fi in focus_items:
                    lines.append(f"- {fi}")
            if folded_tasks > 0 or folded_reqs:
                sample_ids = ", ".join(folded_reqs[:3])
                extra_n = max(0, len(folded_reqs) - 3)
                sample_s = f" ({sample_ids}{f', +{extra_n} more' if extra_n else ''})" if sample_ids else ""
                lines.append("")
                lines.append("### Unrelated Backlog (folded)")
                lines.append(
                    f"- BACKLOG_SUMMARY: {folded_tasks} unfinished task(s) and {len(folded_reqs)} uncovered [REQ-ID](s) "
                    f"outside current diff{sample_s}; pass `--full` to expand."
                )
    return findings, "\n".join(lines) + "\n"


EMERGENCY_MAX_TTL_SECONDS = 24 * 3600 + 60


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


def _is_change_package_dir(cand: Path) -> bool:
    """True when `cand` is a `.../changes/<slug>/`, `.../changes/archive`, or `.../changes/archive/<slug>/` dir."""
    is_active_pkg = cand.parent.name == "changes"
    is_archived_pkg = cand.parent.name == "archive" and cand.parent.parent.name == "changes"
    is_archive_dir = cand.name == "archive" and cand.parent.name == "changes"
    if not (is_active_pkg or is_archived_pkg or is_archive_dir):
        return False
    if (
        (cand / ".git").exists()
        or (cand / "openspec").is_dir()
        or (cand / ".harness").is_dir()
        or (cand / "specs" / "index.md").is_file()
        or (cand / "specs" / "changes").is_dir()
    ):
        return False
    if is_archived_pkg or is_archive_dir:
        return True
    return (
        cand.parent.parent.name in ("specs", "openspec")
        or (cand / "proposal.md").is_file()
        or (cand / ".openspec.yaml").is_file()
    )


def is_managed_repo(cand: Path) -> bool:
    """Canonical managed-repo predicate shared by spec_check, guard_check, and claim_check."""
    try:
        if _is_change_package_dir(cand):
            return False
        if cand.name == "openspec" and not (cand / ".git").exists():
            return False
        if (
            (cand / "openspec").is_dir()
            or (cand / "specs" / "index.md").is_file()
            or (cand / "specs" / "changes").is_dir()
            or (cand / ".harness").is_dir()
            or ((cand / "specs").is_dir() and _has_root_proposal(cand))
        ):
            return True
        if (cand / "specs").is_dir():
            return any((cand / "specs").rglob("spec.md"))
    except OSError:
        return False
    return False


def find_managed_root(start: Path) -> Path | None:
    """Walk up from `start` (file or directory, even if non-existent) to the nearest managed root (stopping at .git)."""
    cur = start
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    try:
        cur = cur.resolve()
    except (OSError, RuntimeError):
        return None
    if cur.is_file():
        cur = cur.parent
    for cand in (cur, *cur.parents):
        if is_managed_repo(cand):
            return cand
        try:
            if (cand / ".git").exists():
                return None
        except OSError:
            return None
    return None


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


def _git_file_exists_in_head(repo_root: Path, rel_path: str) -> bool:
    try:
        top_out = _git_output(repo_root, ["rev-parse", "--show-toplevel"])
        git_rel = rel_path
        if top_out:
            top = Path(top_out.strip()).resolve()
            try:
                prefix = repo_root.resolve().relative_to(top).as_posix()
                if prefix and prefix != ".":
                    git_rel = f"{prefix}/{rel_path}"
            except (ValueError, OSError, RuntimeError):
                pass
        r = subprocess.run(
            ["git", "cat-file", "-e", f"HEAD:{git_rel}"],
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=2,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _has_active_emergency(repo_root: Path) -> bool:
    """Aligned with guard_check/claim_check: must be committed in git HEAD (when in git), status: active, and unexpired <= 24h."""
    em_dir = repo_root / ".harness" / "emergency"
    if not em_dir.is_dir():
        return False
    has_git = (repo_root / ".git").exists() or bool(_git_output(repo_root, ["rev-parse", "--is-inside-work-tree"]))
    now = datetime.now(timezone.utc)
    for p in sorted(em_dir.glob("*.md")):
        if not p.is_file():
            continue
        try:
            rel = p.resolve().relative_to(repo_root.resolve()).as_posix()
        except (ValueError, OSError, RuntimeError):
            rel = f".harness/emergency/{p.name}"
        if has_git and not _git_file_exists_in_head(repo_root, rel):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if not re.search(r"^\s*status\s*:\s*['\"]?active['\"]?\s*$", text, re.I | re.M):
            continue
        m_exp = re.search(r"^\s*expires_at\s*:\s*(.+?)\s*$", text, re.I | re.M)
        exp_dt = _parse_iso_timestamp(m_exp.group(1)) if m_exp else None
        if exp_dt is not None and 0 < (exp_dt - now).total_seconds() <= EMERGENCY_MAX_TTL_SECONDS:
            return True
    return False


def repo_status(root: Path, include_worktrees: bool = True, today: date | None = None) -> dict[str, object]:
    """Return concise machine-readable status for a repo (or unmanaged folder), scanning all three change layouts."""
    resolved = root.resolve()
    managed_root = find_managed_root(resolved)
    if managed_root is not None:
        repo_root = managed_root
    else:
        top_out = _git_output(resolved, ["rev-parse", "--show-toplevel"])
        repo_root = Path(top_out.strip()).resolve() if top_out else resolved

    managed = is_managed_repo(repo_root)
    emergency_active = _has_active_emergency(repo_root)
    if not managed:
        return {
            "managed": False,
            "managed_dir": None,
            "repo_root": str(repo_root),
            "emergency_active": emergency_active,
            "active_changes": [],
            "overlaps": [],
        }

    if (repo_root / "openspec").is_dir():
        managed_dir = "openspec"
    elif (repo_root / "specs").is_dir():
        managed_dir = "specs"
    else:
        managed_dir = ".harness"

    changes_roots = [
        cr for cr in (repo_root / "openspec" / "changes", repo_root / "specs" / "changes", repo_root / "changes")
        if cr.is_dir()
    ]

    active_changes: list[dict[str, object]] = []
    seen_ch: set[Path] = set()
    for changes_root in changes_roots:
        for label, ch in _discover_active_changes(changes_root, include_worktrees=include_worktrees):
            res_ch = ch.resolve()
            if res_ch in seen_ch:
                continue
            seen_ch.add(res_ch)
            if not any((ch / f).exists() for f in ("proposal.md", ".openspec.yaml", "tasks.md", "specs")):
                continue
            meta = parse_change_meta(ch)
            phase = str(meta.get("phase") or "planning").lower()
            skip_specs = str(meta.get("skip_specs", "")).lower() in ("true", "1", "yes")
            open_decisions = len(_unchecked_signoff_items(ch / "proposal.md"))
            tasks_done, tasks_total = _count_change_tasks(ch)
            errors, _ = validate_change(ch, require_signoff=False, today=today)
            cap_info = change_capacity_status(ch, today=today)
            fp_mode = file_plan_status(ch, repo_root=repo_root, cap_status=cap_info)
            validate_ok = len(errors) == 0
            ready_to_archive = validate_ok and open_decisions == 0 and tasks_total > 0 and tasks_done == tasks_total
            if ":" in label:
                worktree, slug = label.split(":", 1)
            else:
                worktree, slug = None, label
            handoff_file = ch / "handoff.md"
            has_handoff = handoff_file.is_file()
            try:
                handoff_rel = handoff_file.resolve().relative_to(repo_root.resolve()).as_posix() if has_handoff else None
            except (ValueError, OSError, RuntimeError):
                handoff_rel = str(handoff_file) if has_handoff else None
            active_changes.append({
                "slug": slug,
                "worktree": worktree,
                "phase": phase,
                "skip_specs": skip_specs,
                "open_decisions": open_decisions,
                "tasks_done": tasks_done,
                "tasks_total": tasks_total,
                "validate_ok": validate_ok,
                "error_count": len(errors),
                "reqs": cap_info["reqs"],
                "caps": cap_info["caps"],
                "declared_files": cap_info["declared_files"],
                "file_plan_mode": fp_mode,
                "age_days": cap_info["age_days"],
                "ready_to_archive": ready_to_archive,
                "split_hint": cap_info["split_hint"],
                "has_handoff": has_handoff,
                "handoff_path": handoff_rel,
            })
    overlaps = check_overlap_roots(changes_roots, include_worktrees=include_worktrees)

    return {
        "managed": True,
        "managed_dir": managed_dir,
        "repo_root": str(repo_root),
        "emergency_active": emergency_active,
        "active_changes": active_changes,
        "overlaps": overlaps,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    i_ = sub.add_parser("init")
    i_.add_argument("--dir", choices=("specs", "openspec"), default="specs")
    i_.add_argument("--root", type=Path, default=Path.cwd())
    v = sub.add_parser("validate")
    v.add_argument("change", type=Path)
    v.add_argument("--require-signoff", action="store_true")
    v.add_argument("--repo-root", type=Path, default=None)
    m = sub.add_parser("merge")
    m.add_argument("change", type=Path)
    m.add_argument("--specs", type=Path, required=True)
    m.add_argument("--write", action="store_true")
    m.add_argument("--retire", action="append", default=[])
    m.add_argument("--strict-drift", action="store_true")
    a_ = sub.add_parser("audit")
    a_.add_argument("paths", type=Path, nargs="+")
    o_ = sub.add_parser("overlap")
    o_.add_argument("changes_root", type=Path)
    o_.add_argument("--no-worktrees", action="store_true")
    d_ = sub.add_parser("drift")
    d_.add_argument("change", type=Path)
    d_.add_argument("--specs", type=Path, default=None)
    d_.add_argument("--git-base", default=None)
    d_.add_argument("--repo-root", type=Path, default=None)
    d_.add_argument("--full", action="store_true")
    d_.add_argument("--no-git", action="store_true")
    s_ = sub.add_parser("status")
    s_.add_argument("--root", type=Path, default=Path.cwd())
    s_.add_argument("--no-worktrees", action="store_true")
    s_.add_argument("--json", dest="as_json", action="store_true")
    a = ap.parse_args(argv)

    if a.cmd == "init":
        for line in init_specs(a.root, dir_name=a.dir):
            print(line)
        return 0
    if a.cmd == "validate":
        if not a.change.is_dir():
            print(f"error: {a.change} is not a directory", file=sys.stderr)
            return 2
        errors, warnings = validate_change(a.change, require_signoff=a.require_signoff, repo_root=a.repo_root)
        for w in warnings:
            print(f"warning: {w}")
        for e in errors:
            print(f"error: {e}")
        print("OK" if not errors else f"FAILED: {len(errors)} error(s)")
        return 1 if errors else 0
    if a.cmd == "merge":
        try:
            for line in merge_change(a.change, a.specs, a.write, set(a.retire), strict_drift=a.strict_drift):
                print(line)
        except MergeError as e:
            print(f"error: {e}\nnothing was written")
            return 1
        return 0
    if a.cmd == "overlap":
        if not a.changes_root.is_dir():
            print(f"error: {a.changes_root} is not a directory", file=sys.stderr)
            return 2
        collisions = check_overlap(a.changes_root, include_worktrees=not a.no_worktrees)
        for c in collisions:
            print(f"overlap: {c}")
        print("OK: no overlaps" if not collisions else f"FAILED: {len(collisions)} overlap(s)")
        return 1 if collisions else 0
    if a.cmd == "drift":
        if not a.change.is_dir():
            print(f"error: {a.change} is not a directory", file=sys.stderr)
            return 2
        m_root = a.repo_root.resolve() if a.repo_root is not None else find_managed_root(a.change)
        sibling_decl = _approved_sibling_declared_files(a.change, m_root)
        findings, report = drift_report(
            a.change, specs_root=a.specs, git_base=a.git_base, repo_root=a.repo_root,
            full=a.full, auto_git=(not a.no_git and a.git_base is None),
            extra_declared=sibling_decl,
        )
        print(report, end="")
        return 1 if findings else 0
    if a.cmd == "status":
        if not a.root.is_dir():
            print(f"error: {a.root} is not a directory", file=sys.stderr)
            return 2
        st = repo_status(a.root, include_worktrees=not a.no_worktrees)
        if a.as_json:
            print(json.dumps(st, ensure_ascii=False))
        else:
            if not st["managed"]:
                print(f"unmanaged: {st['repo_root']}")
            else:
                changes = st["active_changes"]
                overlaps = st["overlaps"]
                em_tag = " [EMERGENCY]" if st["emergency_active"] else ""
                print(f"managed ({st['managed_dir']}){em_tag}: {len(changes)} active change(s), {len(overlaps)} overlap(s)")
                for ch in changes:
                    wt = f"{ch['worktree']}:" if ch["worktree"] else ""
                    age_s = f" age={ch['age_days']}d" if ch["age_days"] is not None else ""
                    ready_s = " [READY]" if ch["ready_to_archive"] else ""
                    hint_s = f" ({ch['split_hint']})" if ch["split_hint"] else ""
                    fpm = ch.get("file_plan_mode")
                    fp_tag = " [NO-FILE-PLAN:1-file-cap]" if fpm == "degraded_single_file" else (" [NO-FILE-PLAN:UNBOUNDED]" if fpm == "disabled_legacy" else "")
                    ho_tag = f" [HANDOFF:{ch['handoff_path']}]" if ch.get("has_handoff") else ""
                    print(
                        f"  - {wt}{ch['slug']} [{ch['phase']}] reqs={ch['reqs']} caps={ch['caps']} "
                        f"files={ch['declared_files']}{fp_tag} tasks={ch['tasks_done']}/{ch['tasks_total']} "
                        f"open_dec={ch['open_decisions']} valid={ch['validate_ok']}{age_s}{ready_s}{ho_tag}{hint_s}"
                    )
        return 0
    files: list[Path] = []
    for p in a.paths:
        files += sorted(p.rglob("spec.md")) if p.is_dir() else [p]
    files = [f for f in files if "changes" not in f.parts]
    errors = [e for f in files for e in audit_living(f)]
    for e in errors:
        print(f"error: {e}")
    if not errors and files:
        _record_audit_receipts(files)
    print(f"OK: {len(files)} living spec(s)" if not errors else f"FAILED: {len(errors)} error(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
