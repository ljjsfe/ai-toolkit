#!/usr/bin/env python3
"""Zero-dependency repository validator and CREDITS.md synchronizer.

Usage:
  python3 scripts/check.py                 # validate skills, rules, vendored skills, externals, CREDITS.md, tests
  python3 scripts/check.py --sync-credits  # regenerate CREDITS.md from skill/rule/external metadata, then validate
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections import OrderedDict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLKIT = ROOT / "toolkit"
CREDITS = ROOT / "CREDITS.md"
VENDORED = TOOLKIT / "vendored.json"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
VALID_TOOLS = {"claude", "codex", "agy"}
VALID_EXTERNAL_STATUS = {"adopted", "optional", "trial"}
MAX_DESC_CHARS = 360
MAX_OWN_DESC_CHARS = 11500
MAX_RESIDENT_DESC_CHARS = 12800
BANNED_LICENSE_RE = re.compile(
    r"\b(?:MITNC|MIT[\s-]+Non[\s-]*Commercial|MIT\s*\+\s*NO\s+CLAUDE|Commons\s+Clause|NOASSERTION)\b",
    re.I,
)
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
REL_REF_RE = re.compile(
    r"(?:`|\]\()((?:references|resources|scripts)/[A-Za-z0-9_./-]+)(?:`|\))"
)
TRIAL_PROSE_RE = re.compile(
    r"\b(?:trial\s+decided|decided\s+to\s+trial|on\s+trial|status:\s*trial)\b|决定试用|试用期|试用中",
    re.I,
)
TRIAL_UNSTARTED_RE = re.compile(r"\bnot\s+yet\s+started\b|尚未开始|未开始", re.I)
# Every source entry ends in a coverage tag, so a credit can never claim more than the text holds:
#   [port "anchor" "anchor"]  carried over as procedure; each anchor must appear in the skill text
#   [idea]                     inspiration only; no procedure from it is claimed
#   [gap <what is missing>]    the upstream has it and we do not (yet); listed openly in CREDITS.md
COVERAGE_TAG_RE = re.compile(r"\s*\[(port|idea|gap)\b([^\[\]]*)\]\s*$")
ANCHOR_RE = re.compile(r'"([^"]+)"')
MIN_ANCHOR_CHARS = 12


def strip_quotes(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        if val[0] == '"':
            try:
                return json.loads(val)
            except json.JSONDecodeError:
                return val[1:-1]
        return val[1:-1].replace("''", "'")
    return val


def yaml_value_problem(raw: str) -> str | None:
    """Why a frontmatter value would parse differently in a real YAML loader, or None.

    The parser here is lenient; Claude Code, Codex and Antigravity use real YAML, so a value
    they cannot read (or read truncated) must fail validation instead of being repaired here."""
    v = raw.strip()
    if v.startswith('"'):
        if not v.endswith('"') or len(v) < 2:
            return "double-quoted value is not closed"
        try:
            json.loads(v)
        except json.JSONDecodeError:
            return "double-quoted value has an unescaped quote or backslash (use single quotes)"
    elif v.startswith("'"):
        if not v.endswith("'") or len(v) < 2 or "'" in v[1:-1].replace("''", ""):
            return "single-quoted value has a lone ' inside (double it as '')"
    elif v[:1] in "[{*&!|>%@`":
        return f"unquoted value starts with {v[0]!r}, which YAML reads as syntax (quote the value)"
    elif re.search(r"\s#", v):
        return "unquoted value contains ' #', which YAML reads as a comment (quote the value)"
    return None


def strip_inline_comment(val: str) -> str:
    in_quote = None
    for i, ch in enumerate(val):
        if ch in ('"', "'"):
            in_quote = None if in_quote == ch else (ch if in_quote is None else in_quote)
        elif ch == "#" and in_quote is None and (i == 0 or val[i - 1].isspace()):
            return val[:i].strip()
    return val.strip()


def _rel_label(path: Path) -> str:
    return str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)


def _line_indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _parse_yaml_mapping(
    fm_lines: list[str], start_idx: int, indent: int, label: str, errors: list[str]
) -> tuple[dict[str, object], int]:
    data: dict[str, object] = {}
    i = start_idx
    while i < len(fm_lines):
        line = fm_lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        cur_indent = _line_indent(line)
        if cur_indent < indent:
            break
        if cur_indent > indent:
            errors.append(f"{label}: unexpected indentation in frontmatter: {line!r}")
            i += 1
            continue
        key, sep, raw_val = line[indent:].partition(":")
        if not sep:
            errors.append(f"{label}: malformed frontmatter line: {line!r}")
            i += 1
            continue
        key = key.strip()
        val = raw_val.strip()

        if val in (">", ">-", ">+", "|", "|-", "|+"):
            folded: list[str] = []
            i += 1
            while i < len(fm_lines) and (not fm_lines[i].strip() or _line_indent(fm_lines[i]) > indent):
                folded.append(fm_lines[i].strip())
                i += 1
            joiner = " " if val.startswith(">") else "\n"
            data[key] = joiner.join(p for p in folded if p).strip()
            continue

        if val == "":
            j = i + 1
            while j < len(fm_lines) and (not fm_lines[j].strip() or fm_lines[j].lstrip().startswith("#")):
                j += 1
            if j < len(fm_lines):
                next_line = fm_lines[j]
                next_indent = _line_indent(next_line)
                if next_indent >= indent and next_line[next_indent:].startswith("- "):
                    item_indent = next_indent
                    items: list[str] = []
                    i = j
                    while i < len(fm_lines):
                        sline = fm_lines[i]
                        if not sline.strip() or sline.lstrip().startswith("#"):
                            i += 1
                            continue
                        s_indent = _line_indent(sline)
                        if s_indent == item_indent and sline[s_indent:].startswith("- "):
                            item_raw = sline[s_indent + 2 :].strip()
                            i += 1
                            cont: list[str] = [item_raw]
                            while i < len(fm_lines) and fm_lines[i].strip() and _line_indent(fm_lines[i]) > item_indent:
                                cont.append(fm_lines[i].strip())
                                i += 1
                            joined_raw = " ".join(cont)
                            if joined_raw and joined_raw[0] not in ('"', "'") and ": " in joined_raw:
                                errors.append(
                                    f"{label}: unquoted ': ' in YAML list item under {key}: {joined_raw!r}"
                                )
                            problem = yaml_value_problem(joined_raw)
                            if problem:
                                errors.append(f"{label}: {problem} in {key}: {joined_raw[:70]!r}")
                            items.append(strip_quotes(joined_raw))
                            continue
                        break
                    data[key] = items
                    continue
                if next_indent > indent:
                    nested, i = _parse_yaml_mapping(fm_lines, j, next_indent, label, errors)
                    data[key] = nested
                    continue
            data[key] = []
            i = j
            continue

        if val[0] not in ('"', "'") and ": " in val:
            errors.append(f"{label}: unquoted ': ' in YAML scalar {key}: {val!r}")
        problem = yaml_value_problem(val)
        if problem:
            errors.append(f"{label}: {problem} in {key}: {val[:70]!r}")
        data[key] = strip_quotes(val)
        i += 1
    return data, i


def parse_skill_frontmatter(path: Path, errors: list[str]) -> dict:
    label = _rel_label(path)
    text = path.read_text(encoding="utf-8")
    lines = text.split("\n")
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        errors.append(f"{label}: missing opening/closing --- frontmatter")
        return {}
    end_idx = lines[1:].index("---") + 1
    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1 :])

    data, _ = _parse_yaml_mapping(fm_lines, 0, 0, label, errors)
    data["_body"] = body
    return data


def parse_rule_sources(path: Path, errors: list[str]) -> OrderedDict[str, list[str]]:
    out: OrderedDict[str, list[str]] = OrderedDict()
    cur: str | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if not raw[0].isspace() and raw.endswith(":"):
            cur = raw[:-1].strip()
            out[cur] = []
        elif cur is not None and raw.startswith("  - "):
            item = raw[4:].strip()
            problem = yaml_value_problem(item)
            if problem:
                errors.append(f"{path.relative_to(ROOT)}: {problem}: {item[:70]!r}")
            out[cur].append(strip_quotes(item))
        else:
            errors.append(f"{path.relative_to(ROOT)}: malformed line: {raw!r}")
    return out


def normalize_for_anchor(text: str) -> str:
    """Lowercase, drop markdown emphasis and code ticks, collapse whitespace."""
    text = re.sub(r"[*`]", "", text.lower())
    return re.sub(r"\s+", " ", text).strip()


def split_coverage(src: str) -> tuple[str, str | None, str]:
    """Return (source text without tag, kind or None, tag argument text)."""
    m = COVERAGE_TAG_RE.search(src)
    if not m:
        return src.strip(), None, ""
    return src[: m.start()].strip(), m.group(1), m.group(2).strip()


def validate_license(owner: str, lic: str, errors: list[str]) -> None:
    m = BANNED_LICENSE_RE.search(lic)
    if m:
        errors.append(
            f"{owner}: banned/non-OSI license {m.group(0)!r} in {lic!r} "
            "(MITNC / Commons Clause / NOASSERTION are rejected)"
        )


def validate_desc_budgets(own_chars: int, resident_chars: int, errors: list[str]) -> None:
    if own_chars > MAX_OWN_DESC_CHARS:
        errors.append(
            f"own skills total description chars {own_chars} exceeds budget cap {MAX_OWN_DESC_CHARS}"
        )
    if resident_chars > MAX_RESIDENT_DESC_CHARS:
        errors.append(
            f"resident skills total description chars {resident_chars} exceeds budget cap {MAX_RESIDENT_DESC_CHARS}"
        )


def validate_source_coverage(owner: str, srcs: list[str], corpus: str, errors: list[str]) -> None:
    """Each source must carry a coverage tag; a `port` must point at text that really exists."""
    norm_corpus = normalize_for_anchor(corpus)
    for src in srcs:
        text, kind, arg = split_coverage(src)
        validate_license(owner, text, errors)
        short = text[:70]
        if kind is None:
            errors.append(f"{owner}: source lacks a [port \"…\"] / [idea] / [gap …] tag: {short!r}")
        elif kind == "port":
            anchors = ANCHOR_RE.findall(arg)
            if not anchors:
                errors.append(f"{owner}: [port] needs at least one quoted anchor: {short!r}")
            for a in anchors:
                if len(a.strip()) < MIN_ANCHOR_CHARS:
                    errors.append(f"{owner}: anchor {a!r} is shorter than {MIN_ANCHOR_CHARS} chars: {short!r}")
                elif normalize_for_anchor(a) not in norm_corpus:
                    errors.append(f"{owner}: claimed port not found in skill text — anchor {a!r} for {short!r}")
        elif kind == "idea" and arg:
            errors.append(f"{owner}: [idea] takes no argument: {short!r}")
        elif kind == "gap" and not arg:
            errors.append(f"{owner}: [gap] must say what is missing: {short!r}")


def skill_corpus(skill_dir: Path, body: str) -> str:
    """The text a port anchor may point at: SKILL.md body plus references/, resources/ and scripts/."""
    parts = [body]
    for sub in ("references", "resources", "scripts"):
        d = skill_dir / sub
        if d.is_dir():
            for f in sorted(d.rglob("*")):
                if f.is_file() and f.suffix in {".md", ".py", ".sh", ".txt", ".html", ".yaml", ".json"}:
                    parts.append(f.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


def _parse_iso_date(raw: str) -> date | None:
    if not ISO_DATE_RE.match(raw):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def validate_external_trials(
    entries: list[dict],
    errors: list[str],
    today: date | None = None,
    label: str = "toolkit/external.yaml",
) -> None:
    ref_date = today or date.today()
    for e in entries:
        name = e["name"] or "<unnamed>"
        status = str(e.get("status", "")).strip().lower()
        if status and status not in VALID_EXTERNAL_STATUS:
            errors.append(
                f"{label}: {name} has invalid status {e['status']!r} "
                f"(expected one of {sorted(VALID_EXTERNAL_STATUS)})"
            )
        prose_blob = " ".join(e.get("prose", []))
        raw_start = str(e.get("trial_start", "")).strip()
        raw_review = str(e.get("trial_review_by", "")).strip()
        is_trial = (
            status == "trial"
            or bool(raw_start or raw_review)
            or bool(TRIAL_PROSE_RE.search(prose_blob))
        )
        if not is_trial:
            continue

        if TRIAL_UNSTARTED_RE.search(prose_blob):
            errors.append(
                f"{label}: {name} is marked for trial but unstarted; "
                "set concrete trial_start and trial_review_by dates once started, or remove the trial entry"
            )
        if not raw_start:
            errors.append(f"{label}: {name} is marked for trial and must declare trial_start: YYYY-MM-DD")
        if not raw_review:
            errors.append(f"{label}: {name} is marked for trial and must declare trial_review_by: YYYY-MM-DD")

        start_dt = _parse_iso_date(raw_start) if raw_start else None
        review_dt = _parse_iso_date(raw_review) if raw_review else None
        if raw_start and start_dt is None:
            errors.append(f"{label}: {name} has invalid trial_start {raw_start!r} (expected YYYY-MM-DD)")
        if raw_review and review_dt is None:
            errors.append(f"{label}: {name} has invalid trial_review_by {raw_review!r} (expected YYYY-MM-DD)")
        if start_dt and review_dt:
            if review_dt < start_dt:
                errors.append(
                    f"{label}: {name} has trial_review_by ({raw_review}) earlier than trial_start ({raw_start})"
                )
            elif ref_date > review_dt:
                errors.append(
                    f"{label}: {name} trial expired on {raw_review} "
                    f"(started {raw_start}, today {ref_date.isoformat()}) — adopt, absorb into a skill, or remove"
                )


def parse_external_yaml(path: Path, errors: list[str], today: date | None = None) -> list[dict]:
    label = str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)
    entries: list[dict] = []
    cur: dict | None = None
    in_install = False
    in_folded = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("- name:"):
            cur = {
                "name": strip_inline_comment(line.split(":", 1)[1]),
                "category": "",
                "repo": "",
                "license": "",
                "tools": [],
                "install": [],
                "optional": False,
                "status": "",
                "trial_start": "",
                "trial_review_by": "",
                "prose": [],
            }
            entries.append(cur)
            in_install = False
            in_folded = False
        elif cur is None or not line.strip() or line.lstrip().startswith("#"):
            continue
        elif in_install and re.match(r"^ {2,4}- ", line):
            cur["install"].append(re.sub(r"^ {2,4}- ", "", line).strip())
        elif in_folded and line.startswith("    "):
            cur["prose"].append(line.strip())
        elif line.startswith("  ") and not line.startswith("   "):
            in_install = False
            in_folded = False
            key, _, raw_val = line.strip().partition(":")
            val = strip_inline_comment(raw_val)
            if val in (">", ">-", "|", "|-"):
                in_folded = True
            elif key == "install":
                in_install = True
            elif key == "tools":
                cur["tools"] = [t.strip() for t in val.split(",") if t.strip()]
            elif key == "optional":
                cur["optional"] = val.lower() == "true"
            elif key in ("category", "repo", "license", "status", "trial_start", "trial_review_by"):
                cur[key] = strip_quotes(val)
            elif key in ("covers", "notes", "why_not_rewritten") and val:
                cur["prose"].append(strip_quotes(val))
    for e in entries:
        for req in ("name", "category", "repo", "license"):
            if not e[req]:
                errors.append(f"{label}: {e['name'] or '<unnamed>'} missing {req}:")
        if e["license"]:
            validate_license(f"{label}: {e['name'] or '<unnamed>'}", e["license"], errors)
        if not e["install"]:
            errors.append(f"{label}: {e['name']} missing install commands")
        if not e["tools"] or (set(e["tools"]) - VALID_TOOLS):
            errors.append(f"{label}: {e['name']} has invalid tools: {e['tools']}")
    validate_external_trials(entries, errors, today=today, label=label)
    return entries


# ---- vendored skills ----------------------------------------------------------------------
# A vendored skill is an upstream skill folder copied byte for byte at a pinned commit, with the
# upstream licence beside it. It is never edited here: scripts/vendor_sync.py replaces it whole,
# and the recorded sha256 of every file makes a local edit fail validation. Guards against an
# upstream rule go in the toolkit skill that uses it, never in the copy.


def file_digests(d: Path) -> dict[str, str]:
    """sha256 of every file under d, keyed by its posix path relative to d."""
    out: dict[str, str] = {}
    for f in sorted(d.rglob("*")):
        if f.is_file() and "__pycache__" not in f.parts and f.name != ".DS_Store":
            out[f.relative_to(d).as_posix()] = hashlib.sha256(f.read_bytes()).hexdigest()
    return out


VENDOR_TEXT_SUFFIXES = {".md", ".txt", ".json"}  # inert text and data; no code


def vendor_file_ok(f: Path) -> bool:
    """Vendoring is for plain text only: .md/.txt/.json (or the LICENSE), never executable."""
    return (f.suffix.lower() in VENDOR_TEXT_SUFFIXES or f.name == "LICENSE") and not (f.stat().st_mode & 0o111)


def include_problem(f: object) -> bool:
    """True when an include entry could point outside its skill folder."""
    if not isinstance(f, str) or not f.strip() or f.startswith(("/", "\\")):
        return True
    return any(part in ("..", "") for part in f.replace("\\", "/").split("/"))


def load_vendored(path: Path, errors: list[str]) -> list[dict]:
    """Flatten vendored.json into one dict per skill; schema problems go to errors."""
    if not path.exists():
        return []
    label = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        errors.append(f"{label}: invalid JSON ({e})")
        return []
    out: list[dict] = []
    for src_name, src in (raw.get("sources") or {}).items():
        where = f"{label}: {src_name}"
        for key, rx in (("repo", REPO_RE), ("sha", SHA_RE), ("synced_on", ISO_DATE_RE)):
            if not isinstance(src.get(key), str) or not rx.match(src[key]):
                errors.append(f"{where}: {key} missing or malformed (got {src.get(key)!r})")
        for key in ("license", "license_path"):
            if not isinstance(src.get(key), str) or not src[key].strip():
                errors.append(f"{where}: {key} missing")
        if isinstance(src.get("license"), str) and src["license"].strip():
            validate_license(where, src["license"], errors)
        skills = src.get("skills") or {}
        if not skills:
            errors.append(f"{where}: no skills listed")
        for name, sk in skills.items():
            dest = str(sk.get("to", ""))
            if not re.fullmatch(rf"toolkit/[a-z0-9-]+/vendor/{re.escape(name)}", dest):
                errors.append(f"{where}: {name}: 'to' must be toolkit/<category>/vendor/{name} (got {dest!r})")
            if not sk.get("from"):
                errors.append(f"{where}: {name}: 'from' missing")
            inc = sk.get("include")
            if inc is not None and (not isinstance(inc, list) or not inc or any(include_problem(f) for f in inc)):
                errors.append(f"{where}: {name}: 'include' must be a non-empty list of relative file paths "
                              f"inside 'from' (no '..', no absolute paths): {inc!r}")
            out.append({
                "name": name, "source": src_name, "repo": src.get("repo", ""),
                "license": src.get("license", ""), "sha": src.get("sha", ""),
                "to": dest, "files": dict(sk.get("files") or {}),
            })
    return out


def validate_vendored(
    entries: list[dict], root: Path, our_names: set[str], external_names: set[str], errors: list[str]
) -> None:
    """Each vendored folder matches its recorded hashes exactly and its name collides with nothing."""
    listed = {e["to"] for e in entries}
    for d in sorted(root.glob("toolkit/*/vendor/*")):
        rel = d.relative_to(root).as_posix()
        if d.is_dir() and rel not in listed:
            errors.append(f"{rel}: vendored folder not listed in toolkit/vendored.json")
    for e in entries:
        d = root / e["to"]
        where = f"{e['to'] or e['name']}"
        if not d.is_dir():
            errors.append(f"{where}: vendored folder missing (run: python3 scripts/vendor_sync.py --update {e['source']})")
            continue
        if not e["files"]:
            errors.append(f"{where}: no file hashes recorded (run: python3 scripts/vendor_sync.py --update {e['source']})")
            continue
        actual = file_digests(d)
        for f in sorted(set(e["files"]) - set(actual)):
            errors.append(f"{where}/{f}: recorded but missing")
        for f in sorted(set(actual) - set(e["files"])):
            errors.append(f"{where}/{f}: not in the upstream copy; vendored folders are never edited here")
        for f in sorted(set(actual) & set(e["files"])):
            if actual[f] != e["files"][f]:
                errors.append(f"{where}/{f}: differs from {e['repo']}@{e['sha'][:7]}; vendored files are never edited here")
        for f in sorted(actual):
            if not vendor_file_ok(d / f):
                errors.append(f"{where}/{f}: not plain text (or executable); such a skill belongs in external.yaml")
        if "LICENSE" not in actual:
            errors.append(f"{where}: upstream LICENSE missing")
        skill_md = d / "SKILL.md"
        if skill_md.is_file():
            m = re.match(r"---\n(.*?)\n---\n", skill_md.read_text(encoding="utf-8"), re.S)
            nm = re.search(r"^name:\s*(.+?)\s*$", m.group(1), re.M) if m else None
            if not nm or strip_quotes(nm.group(1)) != e["name"]:
                errors.append(f"{where}/SKILL.md: frontmatter name must be {e['name']!r}")
        else:
            errors.append(f"{where}: SKILL.md missing")
        if e["name"] in our_names:
            errors.append(f"{where}: name {e['name']!r} is also a toolkit skill")
        if e["name"].lower() in external_names:
            errors.append(f"{where}: {e['name']!r} is still installed by toolkit/external.yaml; drop it there")


def extract_skill_structure(body: str) -> dict[str, set[int]]:
    clean = re.sub(r"```.*?```", "", body, flags=re.S)
    steps = {int(m.group(1)) for m in re.finditer(r"^#{2,3}\s+Step\s+(\d+)\b", clean, re.M)}
    passes = {int(m.group(1)) for m in re.finditer(r"^#{2,3}\s+Pass\s+(\d+)\b", clean, re.M)}
    sections = {int(m.group(1)) for m in re.finditer(r"^#{2,3}\s+(\d+)\.\s+", clean, re.M)}
    laws: set[int] = set()
    law_sec = re.search(r"^##\s+(?:Iron\s+)?[Ll]aws\b.*?\n(.*?)(?=^##\s+|\Z)", clean, re.M | re.S)
    if law_sec:
        laws = {int(m.group(1)) for m in re.finditer(r"^(\d+)\.\s+", law_sec.group(1), re.M)}
    return {"steps": steps, "passes": passes, "sections": sections, "laws": laws}


CROSS_SKILL_RE = re.compile(r"`((?:\.\./)+[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+)`")


def validate_cross_skill_paths(docs: list[tuple[str, Path, str]], skill_dirs: dict[str, Path], errors: list[str]) -> None:
    """`../other-skill/FILE` paths, read as installed: every skill folder is a sibling in one skills dir.

    docs holds (skill name, path of the doc inside that skill folder, text)."""
    import posixpath
    for skill, doc_rel, text in docs:
        base = posixpath.dirname(f"{skill}/{doc_rel.as_posix()}")
        for m in CROSS_SKILL_RE.finditer(text):
            target = posixpath.normpath(posixpath.join(base, m.group(1)))
            head, _, rest = target.partition("/")
            if target.startswith("..") or head not in skill_dirs or not (skill_dirs[head] / rest).is_file():
                errors.append(f"{skill}/{doc_rel.as_posix()}: path {m.group(1)!r} does not resolve to an installed skill file")


def _on_heading_line(text: str, pos: int) -> bool:
    line_start = text.rfind("\n", 0, pos) + 1
    return bool(re.match(r"^#{1,6}\s", text[line_start:]))


def validate_skill_relative_refs(skill_dir: Path, body: str, root: Path, errors: list[str]) -> None:
    smd = skill_dir / "SKILL.md"
    rel = smd.relative_to(root) if smd.is_relative_to(root) else smd
    refs_dir = skill_dir / "references"
    docs_to_scan = [(rel, body)] + [
        (
            ref_md.relative_to(root) if ref_md.is_relative_to(root) else ref_md,
            ref_md.read_text(encoding="utf-8"),
        )
        for ref_md in (sorted(refs_dir.rglob("*.md")) if refs_dir.is_dir() else [])
    ]
    for doc_rel, doc_text in docs_to_scan:
        for m in REL_REF_RE.finditer(doc_text):
            ref_rel = m.group(1)
            if "*" in ref_rel or "<" in ref_rel:
                continue
            if not (skill_dir / ref_rel).exists():
                errors.append(f"{doc_rel}: referenced file {ref_rel!r} does not exist")


def discover_test_scripts(root: Path, errors: list[str]) -> list[tuple[str, Path]]:
    test_scripts: list[tuple[str, Path]] = []
    scripts_dir = root / "scripts"
    if scripts_dir.is_dir():
        for t in sorted(scripts_dir.glob("test_*.py")):
            test_scripts.append((t.name, t))
    hooks_dir = root / "toolkit" / "hooks"
    if hooks_dir.is_dir():
        for hook_sub in sorted(p for p in hooks_dir.iterdir() if p.is_dir()):
            tests = sorted(hook_sub.glob("test_*.py"))
            if any(hook_sub.glob("*.py")) and not tests:
                errors.append(f"{hook_sub.relative_to(root)}: has Python hooks but no test_*.py")
            test_scripts.extend((f"hook {hook_sub.name}", t) for t in tests)
    for script_dir in sorted((root / "toolkit").glob("*/skills/*/scripts")):
        tests = sorted(script_dir.glob("test_*.py"))
        if any(script_dir.glob("*.py")) and not tests:
            errors.append(f"{script_dir.relative_to(root)}: has Python helpers but no test_*.py")
        test_scripts.extend((f"{script_dir.parent.name} scripts", t) for t in tests)
    return test_scripts


def validate_skill_section_refs(
    skill_bodies: dict[str, tuple[Path, str]],
    errors: list[str],
) -> None:
    structures = {name: extract_skill_structure(body) for name, (_, body) in skill_bodies.items()}
    for name, (rel, body) in skill_bodies.items():
        clean = re.sub(r"```.*?```", "", body, flags=re.S)
        own = structures[name]

        for m in re.finditer(r"(?:`([a-z0-9-]+)`\s+)?\bStep\s+(\d+)\b", clean):
            if _on_heading_line(clean, m.start()):
                continue
            target_skill, num = m.group(1), int(m.group(2))
            target = structures.get(target_skill) if target_skill else own
            if target is None or num not in target["steps"]:
                errors.append(f"{rel}: Step {num} reference does not match any Step heading in {target_skill or name}")

        for m in re.finditer(r"(?:`([a-z0-9-]+)`\s+)?\bPass\s+(\d+)\b", clean):
            if _on_heading_line(clean, m.start()):
                continue
            target_skill, num = m.group(1), int(m.group(2))
            target = structures.get(target_skill) if target_skill else own
            if target is None or num not in target["passes"]:
                errors.append(f"{rel}: Pass {num} reference does not match any Pass heading in {target_skill or name}")

        for m in re.finditer(r"(?:`([a-z0-9-]+)`\s+)?\b(?:Iron\s+)?[Ll]aw\s+(\d+)\b", clean):
            if _on_heading_line(clean, m.start()):
                continue
            target_skill, num = m.group(1), int(m.group(2))
            target = structures.get(target_skill) if target_skill else own
            if target is None or num not in target["laws"]:
                errors.append(f"{rel}: law {num} reference does not match any Iron law in {target_skill or name}")

        for m in re.finditer(r"(?:`([a-z0-9-]+)`\s+)?(?:§|section\s+)(\d+)\b", clean, re.I):
            if _on_heading_line(clean, m.start()):
                continue
            target_skill, num = m.group(1), int(m.group(2))
            target = structures.get(target_skill) if target_skill else own
            if target is None or num not in target["sections"]:
                errors.append(
                    f"{rel}: section/§{num} reference does not match any numbered section in {target_skill or name}"
                )


def external_skill_names(externals: list[dict]) -> set[str]:
    """Lower-cased entry names plus every skill an install command selects with -s / --skill."""
    return {e["name"].lower() for e in externals} | {
        sm.lower()
        for e in externals
        for cmd in e["install"]
        for sm in re.findall(r"(?:^|\s)(?:-s|--skill)\s+([A-Za-z0-9_.-]+)", cmd)
    }


def validate_install_external_prefixes(
    install_sh: Path,
    externals: list[dict],
    errors: list[str],
) -> None:
    txt = install_sh.read_text(encoding="utf-8")
    m = re.search(r"BASE_EXTERNAL_PREFIXES\s*=\s*\((.*?)\)", txt, re.S)
    if not m:
        errors.append("install.sh: missing BASE_EXTERNAL_PREFIXES tuple")
        return
    prefixes = re.findall(r'"([^"]+)"|\'([^\']+)\'', m.group(1))
    flat_prefixes = [a or b for a, b in prefixes]
    active_tokens = external_skill_names(externals)
    for pref in flat_prefixes:
        plow = pref.lower()
        if not any(tok == plow or tok.startswith(plow) for tok in active_tokens):
            errors.append(
                f"install.sh: BASE_EXTERNAL_PREFIXES contains stale prefix {pref!r} not backed by toolkit/external.yaml"
            )


def build_expected_credits(
    skill_sources: list[tuple[str, list[str]]],
    rule_sources: OrderedDict[str, list[str]],
    externals: list[dict],
    vendored: list[dict] | None = None,
) -> str:
    sections: dict[str, OrderedDict[str, list[str]]] = {k: OrderedDict() for k in ("port", "idea", "gap")}

    def add(src: str, label: str) -> None:
        text, kind, arg = split_coverage(src)
        key = f"{text} — missing: {arg}" if kind == "gap" else text
        bucket = sections[kind or "idea"]
        bucket.setdefault(key, [])
        if label not in bucket[key]:
            bucket[key].append(label)

    for skill_name, srcs in skill_sources:
        for s in srcs:
            add(s, skill_name)
    for rule_name, srcs in rule_sources.items():
        for s in srcs:
            add(s, f"rule {rule_name}")

    lines = [
        "# Credits",
        "",
        "Skills here were written from the sources below: read and rewritten, not copied.",
        "Sources under CC BY-SA or CC BY-NC-SA contributed ideas only, no wording.",
        "Each source is tagged in its skill's frontmatter; `python3 scripts/check.py` fails if a",
        "ported item's anchor text is not actually present in the skill.",
        "The one exception is the vendored skills listed last: copied unchanged at a pinned commit,",
        "with their licence, and checked against recorded hashes.",
    ]
    headings = {
        "port": ("Ported", "Procedure carried over; anchored in the skill text."),
        "idea": ("Ideas drawn on", "Inspiration only; no procedure from these is claimed."),
        "gap": ("Known gaps", "The upstream has this capability and the toolkit does not (yet)."),
    }
    for kind in ("port", "idea", "gap"):
        title, blurb = headings[kind]
        lines.extend(["", f"## {title}", "", blurb, ""])
        if not sections[kind]:
            lines.append("- none")
        for src, users in sections[kind].items():
            lines.append(f"- {src} — used in: {', '.join(users)}")
    lines.extend(["", "## Vendored (copied unchanged at a pinned commit; licence kept beside each copy)", ""])
    by_source: OrderedDict[str, list[dict]] = OrderedDict()
    for v in vendored or []:
        by_source.setdefault(v["source"], []).append(v)
    if not by_source:
        lines.append("- none")
    for vs in by_source.values():
        v0 = vs[0]
        names = ", ".join(v["name"] for v in vs)
        lines.append(f"- {names} — https://github.com/{v0['repo']} at {v0['sha'][:12]} ({v0['license']})")
    lines.extend([
        "",
        "## Adopted external projects (installed from their own source; not included)",
        "",
    ])
    for e in externals:
        lines.append(f"- {e['name']} ({e['license']}) — {e['repo']}")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sync-credits", action="store_true", help="Write expected CREDITS.md before checking")
    args = ap.parse_args()

    errors: list[str] = []
    skill_mds = sorted(TOOLKIT.glob("*/skills/*/SKILL.md"))
    seen_names: dict[str, Path] = {}
    skill_sources: list[tuple[str, list[str]]] = []
    skill_bodies: dict[str, tuple[Path, str]] = {}
    total_desc_chars = 0
    resident_desc_chars = 0

    for smd in skill_mds:
        rel = smd.relative_to(ROOT)
        fm = parse_skill_frontmatter(smd, errors)
        if not fm:
            continue
        name = fm.get("name")
        if name != smd.parent.name:
            errors.append(f"{rel}: frontmatter name {name!r} != directory name {smd.parent.name!r}")
        if isinstance(name, str):
            if name in seen_names:
                errors.append(f"{rel}: duplicate skill name {name!r} (also at {seen_names[name]})")
            seen_names[name] = rel

        desc = fm.get("description")
        if not isinstance(desc, str) or not desc.strip():
            errors.append(f"{rel}: missing non-empty description")
        else:
            total_desc_chars += len(desc)
            if str(fm.get("disable-model-invocation", "")).lower() != "true":
                resident_desc_chars += len(desc)
            if len(desc) > MAX_DESC_CHARS:
                errors.append(f"{rel}: description is {len(desc)} chars (budget cap: {MAX_DESC_CHARS})")

        ver = fm.get("version")
        if not isinstance(ver, str) or not SEMVER_RE.match(ver):
            errors.append(f"{rel}: missing/invalid semver version (got {ver!r})")

        srcs = fm.get("sources")
        if not isinstance(srcs, list) or not srcs:
            errors.append(f"{rel}: missing non-empty sources list")
        else:
            skill_sources.append((smd.parent.name, [str(s) for s in srcs]))

        body = str(fm.get("_body", ""))
        skill_bodies[smd.parent.name] = (rel, body)
        if isinstance(srcs, list):
            validate_source_coverage(str(rel), [str(s) for s in srcs], skill_corpus(smd.parent, body), errors)
        validate_skill_relative_refs(smd.parent, body, ROOT, errors)

    validate_skill_section_refs(skill_bodies, errors)

    # Validate rules & sources.yaml
    rule_files = sorted(r for r in (TOOLKIT / "rules").glob("*.md") if not r.name.endswith(".local.md"))
    rule_stems = {r.stem for r in rule_files}
    for rf in rule_files:
        txt = rf.read_text(encoding="utf-8")
        if txt.startswith("---"):
            m = re.match(r"---\n(.*?)\n---\n(.*)", txt, re.S)
            if not m:
                errors.append(f"{rf.relative_to(ROOT)}: unclosed frontmatter")
            else:
                globs = re.findall(r'-\s*"([^"]+)"', m.group(1))
                if not globs:
                    errors.append(f"{rf.relative_to(ROOT)}: path rule has no quoted globs")
                if not m.group(2).strip().startswith("# "):
                    errors.append(f"{rf.relative_to(ROOT)}: rule body must start with '# Title'")

    rule_sources = parse_rule_sources(TOOLKIT / "rules" / "sources.yaml", errors)
    missing_rule_prov = sorted(rule_stems - set(rule_sources))
    extra_rule_prov = sorted(set(rule_sources) - rule_stems)
    if missing_rule_prov:
        errors.append(f"toolkit/rules/sources.yaml: missing provenance for rules: {missing_rule_prov}")
    if extra_rule_prov:
        errors.append(f"toolkit/rules/sources.yaml: unknown rule keys: {extra_rule_prov}")
    for rule_name, srcs in rule_sources.items():
        rule_md = TOOLKIT / "rules" / f"{rule_name}.md"
        if rule_md.exists():
            validate_source_coverage(
                f"toolkit/rules/sources.yaml ({rule_name})", srcs, rule_md.read_text(encoding="utf-8"), errors
            )

    # Validate category READMEs don't promise personal.local.md when category has no local skills/
    for cat_readme in sorted(TOOLKIT.glob("*/README.md")):
        if "personal.local.md" in cat_readme.read_text(encoding="utf-8"):
            if not list((cat_readme.parent / "skills").glob("*/SKILL.md")):
                errors.append(
                    f"{cat_readme.relative_to(ROOT)}: mentions personal.local.md but category has no local skills/"
                )

    # Every credited upstream must be registered (repo + reviewed commit) so drift can be checked.
    lock_path = TOOLKIT / "upstreams.json"
    lock = json.loads(lock_path.read_text(encoding="utf-8")).get("upstreams", {}) if lock_path.exists() else {}
    credited_names: set[str] = set()
    for _, srcs in skill_sources + list(rule_sources.items()):
        for src in srcs:
            for m in re.finditer(r"upstream/(\{[^}]+\}|[A-Za-z0-9._-]+)", split_coverage(src)[0]):
                raw = m.group(1)
                credited_names.update(x.strip() for x in raw.strip("{}").split(","))
    for name in sorted(credited_names - set(lock)):
        errors.append(f"toolkit/upstreams.json: credited upstream {name!r} is not registered (repo, reviewed_sha)")
    for name in sorted(set(lock) - credited_names):
        errors.append(f"toolkit/upstreams.json: {name!r} is registered but no source credits it")

    externals = parse_external_yaml(TOOLKIT / "external.yaml", errors)
    validate_install_external_prefixes(ROOT / "install.sh", externals, errors)
    vendored = load_vendored(VENDORED, errors)
    validate_vendored(vendored, ROOT, set(seen_names), external_skill_names(externals), errors)
    skill_dirs = {smd.parent.name: smd.parent for smd in skill_mds}
    skill_dirs.update({v["name"]: ROOT / v["to"] for v in vendored if v["to"]})
    cross_docs = [
        (smd.parent.name, f.relative_to(smd.parent), f.read_text(encoding="utf-8"))
        for smd in skill_mds
        for f in [smd]
        + (sorted((smd.parent / "references").rglob("*.md")) if (smd.parent / "references").is_dir() else [])
    ]
    validate_cross_skill_paths(cross_docs, skill_dirs, errors)
    # Vendored descriptions are resident too (except disable-model-invocation: true). They are
    # never trimmed here (the copy stays unchanged), so they sit outside the per-skill cap but
    # count toward the resident budget cap.
    vendored_desc_chars = 0
    for v in vendored:
        vmd = ROOT / v["to"] / "SKILL.md"
        if vmd.is_file():
            vfm = parse_skill_frontmatter(vmd, errors)
            d = vfm.get("description")
            if isinstance(d, str):
                vendored_desc_chars += len(d)
                if str(vfm.get("disable-model-invocation", "")).lower() != "true":
                    resident_desc_chars += len(d)
    validate_desc_budgets(total_desc_chars, resident_desc_chars, errors)
    expected_credits = build_expected_credits(skill_sources, rule_sources, externals, vendored)
    if args.sync_credits:
        CREDITS.write_text(expected_credits, encoding="utf-8")
        print(f"Synced {CREDITS.relative_to(ROOT)}")

    actual_credits = CREDITS.read_text(encoding="utf-8") if CREDITS.exists() else ""
    if actual_credits != expected_credits:
        errors.append("CREDITS.md is out of sync with skill/rule/external sources (run: python3 scripts/check.py --sync-credits)")

    # Auto-discover and run all unit tests across scripts/, toolkit/hooks/*/, and toolkit/*/skills/*/scripts/
    test_scripts = discover_test_scripts(ROOT, errors)
    for label, test_script in test_scripts:
        res = subprocess.run([sys.executable, str(test_script)], capture_output=True, text=True)
        if res.returncode != 0:
            errors.append(f"{label} tests failed:\n{res.stdout}\n{res.stderr}")

    if errors:
        print(f"FAILED ({len(errors)} issue(s)):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    avg_desc = total_desc_chars // max(len(skill_mds), 1)
    kinds = {"port": 0, "idea": 0, "gap": 0}
    for _, srcs in skill_sources + list(rule_sources.items()):
        for src in srcs:
            kind = split_coverage(src)[1]
            if kind:
                kinds[kind] += 1
    print(
        f"OK: {len(skill_mds)} skills ({total_desc_chars} own / {resident_desc_chars} resident description chars, avg {avg_desc}; "
        f"+{vendored_desc_chars} from vendored skills), "
        f"{len(rule_files)} rules, {len(vendored)} vendored, {len(externals)} externals, CREDITS.md in sync, unit tests green. "
        f"Sources: {kinds['port']} ported (anchored), {kinds['idea']} idea-only, {kinds['gap']} known gaps."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
