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
import json
import posixpath
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

DELTA_KINDS = ("ADDED", "MODIFIED", "REMOVED", "RENAMED")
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
_TABLE_OP_CELL_RE = re.compile(rf"^{_FP_TAG_WRAP}\[(Create|Modify|Delete)\]{_FP_TAG_WRAP}$", re.I)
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
})
DOC_SUFFIXES = (".md", ".mdx", ".rst", ".adoc", ".diff", ".patch", ".log", ".out", ".err", ".csv", ".tsv", ".stamp")
TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:test_[^/]+|[^/]+_test\.[^/]+|[^/]+\.(?:test|spec)\.[^/]+|[A-Za-z0-9_]+(?:Test|Tests|IT|Spec)\.[^/]+)$",
)
STRUCTURAL_BOUNDARY_RE = re.compile(
    r"(?:^|/)migrations/|\.sql$|(?:^|/)schema\.[^/]+$|\.tf(?:vars)?$|(?:^|/)Dockerfile[^/]*$|(?:^|/)\.github/workflows/",
    re.I,
)
STRUCTURAL_BOUNDARY_WILDCARD_RE = re.compile(
    r"(?:^|/)migrations(?:/|$)|\.sql$|(?:^|/)schema(?:\.[^/]+|\*)$|\.tf(?:vars)?$|(?:^|/)Dockerfile[^/]*$|(?:^|/)\.github/workflows(?:/|$)",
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
        for ln in self.lines[1:]:
            if SCENARIO_RE.match(ln):
                break
            body.append(ln)
        return " ".join(x.strip() for x in body if x.strip())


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


def parse_doc(path: Path) -> Doc:
    raw = path.read_text(encoding="utf-8").splitlines()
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


def parse_delta(path: Path, capability: str, errors: list[str], warnings: list[str]) -> Delta:
    doc = parse_doc(path)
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
        for ln_no, text in stray:
            warnings.append(f"{rel}:{ln_no}: text before the first requirement in {kind} is not merged: {text.strip()[:60]!r}")
        getattr(delta, kind.lower()).extend(blocks)
    if not seen_delta:
        errors.append(f"{rel}: no delta sections (## ADDED/MODIFIED/REMOVED/RENAMED Requirements)")
    return delta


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


def _parse_simple_yaml(path: Path) -> dict[str, object]:
    """Parse flat key: value YAML (stdlib only) for .openspec.yaml / openspec/config.yaml."""
    data: dict[str, object] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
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
    norm_p = posixpath.normpath(raw.replace("\\", "/"))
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
                or re.search(r"\.tf(?:vars)?(?:\*|$)", low)
                or "dockerfile" in low
                or re.match(r"^schema(?:[.*].*|\*.*)$", low)
            ):
                return True
    return False


def is_production_source(rel_path: str, allow_companion_configs: bool = True) -> bool:
    norm_p = _norm_repo_rel(rel_path)
    if norm_p.startswith(("/tmp/", "/private/tmp/")) or norm_p.startswith(NON_PROD_PREFIXES):
        return False
    if TEST_DIR_SEG_RE.search(norm_p):
        return False
    low = norm_p.lower()
    if low.endswith(DOC_SUFFIXES):
        return False
    if allow_companion_configs and (low.endswith(".lock") or posixpath.basename(norm_p).lower() in COMPANION_CONFIG_BASENAMES):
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


def _clean_file_plan_path(raw: str, quoted: bool = False) -> str | None:
    s = raw.strip().strip("`'\"").rstrip(",;:").replace("\\", "/")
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
    m_bt = re.search(r"`([^`\n]+)`", cell)
    if m_bt:
        cleaned = _clean_file_plan_path(m_bt.group(1), quoted=True)
        if cleaned:
            return True, cleaned
        return None
    toks = cell.strip().split()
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
            scan_ln = re.sub(
                r"^\s*(?:[-*+]|\d{1,9}[.)])\s+(?:\[.\]\s+(?:\d+(?:\.\d+)+[A-Za-z]*\s+)?)?",
                "",
                ln,
            )
            prefix_hits: list[tuple[tuple[int, int], bool, str, str]] = []
            for m in FILE_OP_PREFIX_RE.finditer(scan_ln):
                quoted = m.group(2) is not None
                raw_p = m.group(2) if quoted else m.group(3)
                norm_p = _clean_file_plan_path(raw_p, quoted=quoted)
                if norm_p:
                    prefix_hits.append((m.span(), quoted, m.group(1).lower(), norm_p))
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
            for p_span, _p_quoted, p_op, p_path in prefix_hits:
                if any(not (p_span[1] <= a[0] or p_span[0] >= a[1]) for a in accepted_spans):
                    continue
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


def change_capacity_status(change: Path, today: date | None = None) -> dict[str, object]:
    """Compute requirement/capability/file counts, age_days, drain-only/ratchet status, and split_hint."""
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

    created_invalid: str | None = None
    age_days: int | None = None
    raw_created = meta.get("created")
    if raw_created is not None and raw_created != "":
        cdate = _parse_created_date(raw_created)
        if cdate is None:
            created_invalid = str(raw_created)
        else:
            ref_today = today if today is not None else datetime.now(timezone.utc).date()
            age_days = max(0, (ref_today - cdate).days)

    deltas = find_deltas(change, [])
    caps = len(deltas)
    reqs = 0
    for cap, path in deltas:
        d = parse_delta(path, cap, [], [])
        reqs += len(d.added) + len(d.modified) + len(d.removed) + len(d.renamed)
    declared_files = len({p for _, _, p in _extract_file_ops(change)})

    over_reqs_soft = reqs > MAX_DELTAS
    over_reqs_hard = reqs > max_deltas_limit
    over_caps_soft = caps > MAX_CAPABILITIES_SOFT
    over_caps_hard = caps > MAX_CAPABILITIES_HARD
    over_age_soft = age_days is not None and age_days > MAX_AGE_DAYS_SOFT
    over_age_hard = age_days is not None and age_days > MAX_AGE_DAYS_HARD
    drain_only = over_age_hard or (legacy_unscoped and (over_reqs_hard or over_caps_hard))
    ratchet_locked = over_reqs_hard or over_caps_hard or over_age_hard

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


def _living_blocks(living_path: Path | None) -> list[Block]:
    if living_path is None or not living_path.is_file():
        return []
    doc = parse_doc(living_path)
    body = doc.section("Requirements") or []
    blocks, _ = parse_blocks(body, 0)
    return blocks


def _delta_already_merged(d: Delta, living_blocks: list[Block]) -> bool:
    """True when every operation in `d` is already identically reflected in `living_blocks` (post-merge, pre-archive)."""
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
        if lb is None or lb.statement != b.statement or [norm(s) for s in lb.scenarios] != [norm(s) for s in b.scenarios]:
            return False
    for b in d.modified:
        lb = by_name.get(norm(b.name))
        if lb is None or lb.statement != b.statement or [norm(s) for s in lb.scenarios] != [norm(s) for s in b.scenarios]:
            return False
    return True


def validate_change(change: Path, require_signoff: bool = False,
                    repo_root: Path | None = None,
                    today: date | None = None) -> tuple[list[str], list[str]]:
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
    cap_status = change_capacity_status(change, today=today)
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

        # H4: early living-spec collision & Purpose warning before archive/merge time
        if living_path is not None and living_path.is_file():
            if _delta_already_merged(d, living_blocks):
                warnings.append(
                    f"{rel}: delta is already merged into living spec; archive changes/{change.name}/ to changes/archive/"
                )
            else:
                removed_or_renamed = sets["removed"] | set(froms)
                surviving_living = [lb for lb in living_blocks if norm(lb.name) not in removed_or_renamed]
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
                if d.purpose is not None:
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

    # Controlled File Plan validation (always) + H3 repo_root existence check (only pre-impl for Create/Delete)
    file_ops = _extract_file_ops(change)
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

    # [DEC-03] Per-change scope & age soft warnings / hard limits / [DRAIN-ONLY]
    legacy_unscoped = bool(cap_status["legacy_unscoped"])
    max_deltas_limit = int(cap_status["max_deltas_limit"])
    caps_count = len(deltas)
    age_days = cap_status["age_days"]
    if total > max_deltas_limit:
        if legacy_unscoped:
            warnings.append(
                f"[DRAIN-ONLY] {total} requirement deltas exceed limit {max_deltas_limit}; "
                "finish existing tasks and archive without adding new requirements"
            )
        else:
            errors.append(
                f"{total} requirement deltas in one change exceed hard limit of {max_deltas_limit}; "
                "split into smaller changes (or have a human set `max_deltas:` in .openspec.yaml)"
            )
    elif total > MAX_DELTAS:
        warnings.append(f"{total} requirement deltas in one change; consider splitting it (over {MAX_DELTAS})")

    if caps_count > MAX_CAPABILITIES_HARD:
        if legacy_unscoped:
            warnings.append(
                f"[DRAIN-ONLY] {caps_count} capabilities exceed limit {MAX_CAPABILITIES_HARD}; "
                "finish existing tasks and archive without adding new capabilities"
            )
        else:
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
    # changes/<slug> under openspec/changes/<slug>, specs/changes/<slug>, or <repo>/changes/<slug>
    parent_root = resolved.parent.parent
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


def plan_capability(delta: Delta, living_path: Path, retire: set[str]) -> str | None:
    """Return the new living-spec text, or None when the capability is retired."""
    cap = delta.capability
    if living_path.exists():
        doc = parse_doc(living_path)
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
        return None
    if living_path.exists():
        return _replace_requirements_blocks(living_path.read_text(encoding="utf-8"), blocks)
    return render_living(title, purpose, blocks)


def merge_change(change: Path, specs_root: Path, write: bool, retire: set[str]) -> list[str]:
    errors, warnings = validate_change(change, require_signoff=True)
    if errors:
        raise MergeError("validation failed; fix these first:\n  " + "\n  ".join(errors))
    plan: list[tuple[Path, str | None]] = []
    planned_by_path: dict[Path, str | None] = {}
    for cap, path in find_deltas(change, []):
        delta = parse_delta(path, cap, [], [])
        living = specs_root / cap / "spec.md"
        planned_text = plan_capability(delta, living, retire)
        plan.append((living, planned_text))
        planned_by_path[living.resolve()] = planned_text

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
    for living, text in plan:
        verb = "retire" if text is None else ("update" if living.exists() else "create")
        report.append(f"{verb} {living}")
    if write:
        root_res = specs_root.resolve()
        for living, text in plan:
            if text is None:
                living.unlink()
                parent = living.parent.resolve()
                while parent != root_res and parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
                    parent = parent.parent
            else:
                living.parent.mkdir(parents=True, exist_ok=True)
                living.write_text(text, encoding="utf-8")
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


def _discover_active_changes(changes_root: Path, include_worktrees: bool = True) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    seen_dirs: set[Path] = set()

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
            seen_dirs.add(res)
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


def check_overlap(changes_root: Path, include_worktrees: bool = True) -> list[str]:
    """Detect capability, [REQ-ID], and target-file (exact + narrow glob) collisions across active changes and worktrees."""
    changes = _discover_active_changes(changes_root, include_worktrees=include_worktrees)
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


def drift_report(change: Path, specs_root: Path | None = None, git_base: str | None = None,
                 repo_root: Path | None = None) -> tuple[list[str], str]:
    """Generate an EGM Drift Report checking unfinished items, uncovered REQs, UNASKED paths, and ESCALATE."""
    findings: list[str] = []

    # 1. Open sign-off decisions
    for item in _unchecked_signoff_items(change / "proposal.md"):
        findings.append(f"OPEN_DECISION: {item}")

    # 2. Unchecked tasks & covered [REQ-ID]s
    checked_reqs: set[str] = set()
    for label, tf in _task_files(change):
        visible_lines = strip_fences(tf.read_text(encoding="utf-8").splitlines())
        file_unchecked = 0
        file_checked = 0
        file_all_reqs: set[str] = set()
        for ln in visible_lines:
            file_all_reqs.update(REQ_ID_RE.findall(ln))
            if (m := UNCHECKED_BOX_RE.match(ln)):
                file_unchecked += 1
                findings.append(f"UNFINISHED_TASK ({label}): {m.group(1).strip()}")
            elif (m := CHECKED_BOX_RE.match(ln)):
                file_checked += 1
                checked_reqs.update(REQ_ID_RE.findall(m.group(1)))
        # If every task/checkbox in a ticket or task file is completed, credit file-level header [REQ-ID]s too.
        if file_checked > 0 and file_unchecked == 0:
            checked_reqs.update(file_all_reqs)

    # 3. Uncovered delta [REQ-ID]s (for RENAMED, require only the TO side ID)
    delta_reqs: set[str] = set()
    for _, sp in find_deltas(change, []):
        for ln in strip_fences(sp.read_text(encoding="utf-8").splitlines()):
            if REQ_RE.match(ln):
                delta_reqs.update(REQ_ID_RE.findall(ln))
            elif (mr := RENAME_RE.match(ln)):
                if mr.group(1).upper() == "TO":
                    delta_reqs.update(REQ_ID_RE.findall(mr.group(2)))
    for rid in sorted(delta_reqs - checked_reqs):
        findings.append(f"UNCOVERED_REQ: {rid} has no completed [x] task/slice")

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

    # 5. UNASKED / MISSING_FILE_PLAN git diff paths vs declared [Create|Modify|Delete] paths
    unasked_skipped = False
    if git_base is not None:
        g_root = repo_root
        if g_root is None:
            top = _git_output(change, ["rev-parse", "--show-toplevel"])
            g_root = Path(top.strip()) if top else change.parent
        declared = {p for _, _, p in _extract_file_ops(change)}
        changed_paths: set[str] = set()
        diff_out = _git_output(g_root, ["diff", "--name-only", git_base])
        if diff_out:
            changed_paths.update(ln.strip() for ln in diff_out.splitlines() if ln.strip())
        untracked = _git_output(g_root, ["ls-files", "--others", "--exclude-standard"])
        if untracked:
            changed_paths.update(ln.strip() for ln in untracked.splitlines() if ln.strip())
        try:
            rel_change = change.resolve().relative_to(g_root.resolve()).as_posix()
        except ValueError:
            rel_change = ""
        non_spec_changed: list[str] = []
        for p in sorted(changed_paths):
            norm_p = _norm_repo_rel(p)
            if rel_change and (norm_p == rel_change or norm_p.startswith(rel_change + "/")):
                continue
            if norm_p.startswith(("specs/", "openspec/")):
                continue
            non_spec_changed.append(norm_p)
        if not declared:
            prod_changed = [p for p in non_spec_changed if is_production_source(p, allow_companion_configs=True)]
            struct_changed = [p for p in non_spec_changed if is_structural_boundary(p)]
            grandfathered = is_grandfathered_change(change, g_root)
            if not grandfathered and (len(prod_changed) >= 2 or bool(struct_changed)):
                sample = ", ".join(sorted(set(prod_changed) | set(struct_changed))[:5])
                findings.append(
                    f"MISSING_FILE_PLAN: no [Create|Modify|Delete] File Plan declared, but "
                    f"{len(set(prod_changed) | set(struct_changed))} production/structural file(s) changed vs "
                    f"{git_base} ({sample}); add a ## File Plan section"
                )
            else:
                unasked_skipped = True
        else:
            for norm_p in non_spec_changed:
                if not file_plan_matches(norm_p, declared):
                    findings.append(f"UNASKED: {norm_p} changed vs {git_base} but not declared with [Create|Modify|Delete]")

    lines = ["## Drift Report", ""]
    if specs_root is not None:
        lines.append(f"- Specs root: `{specs_root}`")
    if git_base is not None:
        lines.append(f"- Git base: `{git_base}`")
    if unasked_skipped:
        lines.append("- Note: no `[Create|Modify|Delete]` File Plan declared (optional `design.md` omitted); `UNASKED` path check skipped.")
    if not findings:
        lines.append("No drift detected.")
    else:
        for f_item in findings:
            lines.append(f"- {f_item}")
    return findings, "\n".join(lines) + "\n"


def _has_active_emergency(repo_root: Path) -> bool:
    em_dir = repo_root / ".harness" / "emergency"
    if not em_dir.is_dir():
        return False
    for p in sorted(em_dir.glob("*.md")):
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if re.search(r"^\s*status\s*:\s*active\s*$", text, re.I | re.M):
            return True
    return False


def repo_status(root: Path, include_worktrees: bool = True, today: date | None = None) -> dict[str, object]:
    """Return concise machine-readable status for a repo (or unmanaged folder)."""
    resolved = root.resolve()
    top_out = _git_output(resolved, ["rev-parse", "--show-toplevel"])
    repo_root = Path(top_out.strip()).resolve() if top_out else resolved

    managed_dir: str | None = None
    changes_roots: list[Path] = []
    if (repo_root / "openspec" / "specs").is_dir() or (repo_root / "openspec" / "changes").is_dir():
        managed_dir = "openspec"
        changes_roots.append(repo_root / "openspec" / "changes")
    elif (
        (repo_root / "specs" / "changes").is_dir()
        or (repo_root / "specs" / "index.md").is_file()
        or ((repo_root / "specs").is_dir() and any((repo_root / "specs").rglob("spec.md")))
    ):
        managed_dir = "specs"
        changes_roots.append(repo_root / "specs" / "changes")
        if (repo_root / "changes").is_dir():
            changes_roots.append(repo_root / "changes")

    emergency_active = _has_active_emergency(repo_root)
    if managed_dir is None or not changes_roots:
        return {
            "managed": False,
            "managed_dir": None,
            "repo_root": str(repo_root),
            "emergency_active": emergency_active,
            "active_changes": [],
            "overlaps": [],
        }

    active_changes: list[dict[str, object]] = []
    overlaps: list[str] = []
    seen_ch: set[Path] = set()
    for changes_root in changes_roots:
        if not changes_root.is_dir():
            continue
        for label, ch in _discover_active_changes(changes_root, include_worktrees=include_worktrees):
            res_ch = ch.resolve()
            if res_ch in seen_ch:
                continue
            seen_ch.add(res_ch)
            meta = parse_change_meta(ch)
            phase = str(meta.get("phase") or "planning").lower()
            skip_specs = str(meta.get("skip_specs", "")).lower() in ("true", "1", "yes")
            open_decisions = len(_unchecked_signoff_items(ch / "proposal.md"))
            tasks_done, tasks_total = _count_change_tasks(ch)
            errors, _ = validate_change(ch, require_signoff=False, today=today)
            cap_info = change_capacity_status(ch, today=today)
            validate_ok = len(errors) == 0
            ready_to_archive = validate_ok and open_decisions == 0 and tasks_total > 0 and tasks_done == tasks_total
            if ":" in label:
                worktree, slug = label.split(":", 1)
            else:
                worktree, slug = None, label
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
                "age_days": cap_info["age_days"],
                "ready_to_archive": ready_to_archive,
                "split_hint": cap_info["split_hint"],
            })
        overlaps.extend(check_overlap(changes_root, include_worktrees=include_worktrees))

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
            for line in merge_change(a.change, a.specs, a.write, set(a.retire)):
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
        findings, report = drift_report(a.change, specs_root=a.specs, git_base=a.git_base, repo_root=a.repo_root)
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
                    print(
                        f"  - {wt}{ch['slug']} [{ch['phase']}] reqs={ch['reqs']} caps={ch['caps']} "
                        f"files={ch['declared_files']} tasks={ch['tasks_done']}/{ch['tasks_total']} "
                        f"open_dec={ch['open_decisions']} valid={ch['validate_ok']}{age_s}{ready_s}{hint_s}"
                    )
        return 0
    files: list[Path] = []
    for p in a.paths:
        files += sorted(p.rglob("spec.md")) if p.is_dir() else [p]
    files = [f for f in files if "changes" not in f.parts]
    errors = [e for f in files for e in audit_living(f)]
    for e in errors:
        print(f"error: {e}")
    print(f"OK: {len(files)} living spec(s)" if not errors else f"FAILED: {len(errors)} error(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
