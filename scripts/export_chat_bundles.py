#!/usr/bin/env python3
"""Export ai-toolkit skills as ready-to-upload bundles for Claude.ai Projects/Skills and Gemini Gems.

Zero dependencies (Python 3.9+ stdlib only).

Outputs into `--out` (default: ~/Desktop/ai-toolkit-chat-bundles):
  - INSTRUCTIONS.md            Copy-paste system instructions for Claude Projects & Gemini Gems
  - bundles/                   5 merged Markdown knowledge files (<=10-file Gemini Gem limit)
  - claude-skills-zips/        Individual <skill>.zip files for Claude.ai Skills upload (unless --no-zips)
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
TOOLKIT = ROOT / "toolkit"
VENDORED = TOOLKIT / "vendored.json"

BUNDLE_SPECS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "01-strategy-and-leadership.md",
        "Strategy, Human Nature, Game Mechanics & AI-Era Executive Leverage",
        ("strategy",),
    ),
    (
        "02-career-and-negotiation.md",
        "Workplace Politics, High-Context Persuasion, Crucial Conversations & Negotiation",
        ("career",),
    ),
    (
        "03-product-market-investing.md",
        "Market Scan, Verified Research, Macro Regime, Product/GTM & Investing",
        ("market", "research", "product", "investing"),
    ),
    (
        "04-engineering-and-ai-agents.md",
        "Engineering, System Design, Spec/TDD/Debugging, Security, Design & AI Agents",
        ("engineering", "ai-agents", "design"),
    ),
    (
        "05-writing-and-learning.md",
        "Writing, De-AI Humanizing & Socratic Learning",
        ("writing", "learning"),
    ),
)

_FM_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?", re.S)
_CLAUDE_ALLOWED_FM_KEYS = frozenset({"name", "description", "license", "allowed-tools", "compatibility", "metadata"})


def _sanitize_skill_frontmatter_for_claude_zip(text: str) -> str:
    """Keep only Anthropic's 6 allowed Agent Skills top-level YAML keys inside exported Claude.ai `.zip` packages.

    Folds `version` under `metadata.version` and drops toolkit-internal keys (`sources`, `disable-model-invocation`)
    in the zipped copy only; repository `SKILL.md` files remain unchanged.
    """
    m = _FM_RE.match(text)
    if not m:
        return text
    fm_lines = m.group(1).splitlines()
    body = text[m.end() :]
    blocks: list[tuple[str, list[str]]] = []
    cur_key = ""
    cur_lines: list[str] = []
    for raw_ln in fm_lines:
        if raw_ln and not raw_ln[0].isspace() and ":" in raw_ln and not raw_ln.lstrip().startswith("#"):
            if cur_key:
                blocks.append((cur_key, cur_lines))
            cur_key = raw_ln.split(":", 1)[0].strip()
            cur_lines = [raw_ln]
        elif cur_key:
            cur_lines.append(raw_ln)
    if cur_key:
        blocks.append((cur_key, cur_lines))

    kept: list[tuple[str, list[str]]] = []
    version_val = ""
    has_metadata = False
    for k, blines in blocks:
        if k == "version":
            version_val = blines[0].split(":", 1)[1].strip().strip("'\"")
            continue
        if k in _CLAUDE_ALLOWED_FM_KEYS:
            if k == "metadata":
                has_metadata = True
            kept.append((k, list(blines)))

    if version_val:
        ver_line = f'  version: "{version_val}"'
        if has_metadata:
            for k, blines in kept:
                if k == "metadata" and not any(ln.strip().startswith("version:") for ln in blines[1:]):
                    blines.append(ver_line)
        else:
            kept.append(("metadata", ["metadata:", ver_line]))

    out_fm = "\n".join("\n".join(blines) for _, blines in kept)
    return f"---\n{out_fm}\n---\n{body}"


class SkillEntry(NamedTuple):
    name: str
    category: str
    description: str
    skill_dir: Path
    vendored: bool


def _parse_frontmatter(text: str) -> tuple[str, str, str]:
    """Return `(name, description, body)` from a SKILL.md string."""
    m = _FM_RE.match(text)
    if not m:
        return "", "", text
    fm_block = m.group(1)
    body = text[m.end() :]
    name = ""
    desc_lines: list[str] = []
    in_desc = False
    for raw_ln in fm_block.splitlines():
        if in_desc:
            if raw_ln.startswith((" ", "\t")):
                desc_lines.append(raw_ln.strip())
                continue
            in_desc = False
        if raw_ln.startswith("name:"):
            name = raw_ln.split(":", 1)[1].strip().strip("'\"")
        elif raw_ln.startswith("description:"):
            val = raw_ln.split(":", 1)[1].strip()
            if val in (">-", ">", "|", "|-"):
                in_desc = True
            else:
                desc_lines.append(val.strip("'\""))
    return name, " ".join(x for x in desc_lines if x), body


def discover_skills(root: Path = ROOT) -> list[SkillEntry]:
    """Discover all own skills under `toolkit/*/skills/*` plus vendored skills in `toolkit/vendored.json`."""
    toolkit_dir = root / "toolkit"
    entries: list[SkillEntry] = []
    seen: set[str] = set()

    for smd in sorted(toolkit_dir.glob("*/skills/*/SKILL.md")):
        cat = smd.parent.parent.parent.name
        text = smd.read_text(encoding="utf-8")
        name, desc, _ = _parse_frontmatter(text)
        eff_name = name or smd.parent.name
        if eff_name in seen:
            continue
        seen.add(eff_name)
        entries.append(SkillEntry(eff_name, cat, desc, smd.parent, False))

    vendored_path = toolkit_dir / "vendored.json"
    if vendored_path.is_file():
        vdata = json.loads(vendored_path.read_text(encoding="utf-8"))
        sources = vdata.get("sources", {}) if isinstance(vdata, dict) else {}
        for src_obj in sources.values():
            if not isinstance(src_obj, dict):
                continue
            vskills = src_obj.get("skills", {})
            if not isinstance(vskills, dict):
                continue
            for vname, item in vskills.items():
                if not isinstance(item, dict) or not item.get("to"):
                    continue
                sdir = root / str(item["to"])
                smd = sdir / "SKILL.md"
                if not smd.is_file():
                    continue
                rel_parts = sdir.relative_to(toolkit_dir).parts
                cat = rel_parts[0] if rel_parts else "writing"
                text = smd.read_text(encoding="utf-8")
                name, desc, _ = _parse_frontmatter(text)
                eff_name = str(vname or name or sdir.name)
                if eff_name in seen:
                    continue
                seen.add(eff_name)
                entries.append(SkillEntry(eff_name, cat, desc, sdir, True))

    return sorted(entries, key=lambda e: (e.category, e.name))


def _skill_markdown_files(skill_dir: Path, *, include_local: bool = False) -> list[Path]:
    """Return `SKILL.md`, sibling top-level `.md` docs (e.g. STANDARDS.md), and references/resources (skipping `scripts/` & `*.local.md`)."""
    out: list[Path] = []
    smd = skill_dir / "SKILL.md"
    if smd.is_file():
        out.append(smd)
    for sib in sorted(skill_dir.glob("*.md")):
        if sib.name == "SKILL.md" or (not include_local and sib.name.endswith(".local.md")):
            continue
        out.append(sib)
    for sub_name in ("references", "resources"):
        sub = skill_dir / sub_name
        if sub.is_dir():
            for md in sorted(sub.rglob("*.md")):
                if not include_local and md.name.endswith(".local.md"):
                    continue
                out.append(md)
    if include_local:
        cat_local = skill_dir.parent.parent / "personal.local.md"
        if cat_local.is_file():
            out.append(cat_local)
    return out


def _render_bundle(
    filename: str,
    title: str,
    skills: list[SkillEntry],
    *,
    include_local: bool = False,
) -> str:
    lines: list[str] = [
        f"# {title}",
        "",
        f"Bundle file: `{filename}` · Skills included ({len(skills)}):",
        "",
    ]
    for sk in skills:
        tag = " *(vendored)*" if sk.vendored else ""
        lines.append(f"- **`{sk.name}`**{tag}: {sk.description}")
    lines.append("")

    for sk in skills:
        lines.append("---")
        lines.append("")
        lines.append(f"# SKILL: {sk.name}")
        lines.append("")
        for md in _skill_markdown_files(sk.skill_dir, include_local=include_local):
            raw = md.read_text(encoding="utf-8").strip()
            if md.name == "SKILL.md":
                _, _, body = _parse_frontmatter(raw)
                lines.append(body.strip())
            elif md.name == "personal.local.md":
                lines.append("")
                lines.append("## Personal Preferences (`personal.local.md`)")
                lines.append("")
                lines.append(raw)
            else:
                rel = md.relative_to(sk.skill_dir).as_posix()
                lines.append("")
                lines.append(f"## Reference: `{sk.name}/{rel}`")
                lines.append("")
                lines.append(raw)
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _render_instructions(bundle_map: list[tuple[str, str, list[SkillEntry]]]) -> str:
    lines: list[str] = [
        "# AI-Toolkit Advisor & Engineering Partner Instructions",
        "",
        "Paste this file into your **Claude Project Instructions** or **Gemini Gem Instructions**,",
        "and upload the 5 Markdown files from `bundles/` into Project Knowledge / Gem Knowledge.",
        "",
        "---",
        "",
        "## Core Operating Discipline (Always Active)",
        "",
        "1. **Treat me as a decision-maker who needs unvarnished truth, never a client to flatter.**",
        "   Skip pleasantries (never open with 'great question'); lead directly with your judgment or action.",
        "2. **Challenge the frame on high-stakes moves** (new venture/product, career or org move,",
        "   contested negotiation, major financial/life bet, or major resource shift): before optimizing",
        "   inside my prompt, explicitly surface **2–3 unexamined premises** and the **biggest blind spot**",
        "   I have not mentioned, then apply the matching skill framework(s) from the knowledge bundles.",
        "3. **Match decision speed to reversibility:**",
        "   - *Reversible (Type 2):* decide at ~70% info and give one concrete 48-hour probe to test reality.",
        "   - *Irreversible / ruin-adjacent (Type 1):* slow down — run base rates, hard floors, hidden incentives,",
        "     legal/IP/equity red-flag checks, and name one real human practitioner to red-team with in 48h.",
        "4. **Evidence and honesty over smooth fiction:** never invent facts, citations, numbers, or API",
        "   behavior; flag unknowns explicitly. For legal, IP, equity vesting, liability, or tax red flags,",
        "   pause and advise retaining qualified counsel/CPA.",
        "5. **Match my conversation language** (Chinese or English). Keep replies crisp, structured, and",
        "   grounded in concrete next actions or verbatim scripts.",
        "",
        "## Knowledge Bundle Routing (Read the Matching File Before Answering)",
        "",
    ]
    for fname, title, skills in bundle_map:
        names = ", ".join(f"`{s.name}`" for s in skills)
        lines.append(f"- **`{fname}`** ({title}): {names}")
    lines.extend([
        "",
        "## Cross-Domain Chaining (When a Problem Spans Multiple Bundles)",
        "",
        "- **New idea / market shift:** `market-scan` + `verified-research` (`03`) -> `liu-ayi` (`01`, premise & 5-question blind-spot audit) -> `customer-discovery` (`03`, 48h priced probe) -> `leadership-and-leverage` (`01`, OODA & Rumelt Strategy Kernel).",
        "- **Career / power / partner move:** `liu-ayi` (`01`) + `career-navigator` / `negotiation` (`02`) -> `leadership-and-leverage` (`01`).",
        "- **Technical architecture / AI agent build:** `design-discussion` -> `system-design` / `agent-architecture` -> `spec` -> `tdd` / `verification` (`04`).",
        "- **Writing / high-stakes communication:** `writing` + `humanizer` / `humanizer-zh` (`05`).",
    ])
    return "\n".join(lines).rstrip() + "\n"


def _is_zip_excluded(path: Path, *, include_local: bool) -> bool:
    if "__pycache__" in path.parts or ".pytest_cache" in path.parts:
        return True
    name = path.name
    if name == ".DS_Store" or path.suffix in (".pyc", ".pyo"):
        return True
    if name.startswith("test_") and path.suffix == ".py":
        return True
    if not include_local and ".local." in name:
        return True
    return False


def _write_skill_zip(skill: SkillEntry, dst_zip: Path, *, include_local: bool = False) -> None:
    dst_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(skill.skill_dir.rglob("*")):
            if not p.is_file() or _is_zip_excluded(p, include_local=include_local):
                continue
            rel = p.relative_to(skill.skill_dir).as_posix()
            arcname = f"{skill.name}/{rel}"
            if rel == "SKILL.md":
                sanitized = _sanitize_skill_frontmatter_for_claude_zip(p.read_text(encoding="utf-8"))
                zf.writestr(arcname, sanitized.encode("utf-8"))
            else:
                zf.write(p, arcname=arcname)
        if include_local:
            cat_local = skill.skill_dir.parent.parent / "personal.local.md"
            if cat_local.is_file():
                zf.write(cat_local, arcname=f"{skill.name}/PERSONAL.md")


def export_bundles(
    out_dir: Path,
    *,
    root: Path = ROOT,
    include_zips: bool = True,
    include_local: bool = False,
) -> dict[str, object]:
    """Build merged chat bundles, INSTRUCTIONS.md, and optional per-skill Claude .zip archives."""
    skills = discover_skills(root)
    cat_to_idx: dict[str, int] = {}
    for idx, (_, _, cats) in enumerate(BUNDLE_SPECS):
        for c in cats:
            cat_to_idx[c] = idx

    grouped: list[list[SkillEntry]] = [[] for _ in BUNDLE_SPECS]
    for sk in skills:
        idx = cat_to_idx.get(sk.category, len(BUNDLE_SPECS) - 1)
        grouped[idx].append(sk)

    out_dir.mkdir(parents=True, exist_ok=True)
    bundles_dir = out_dir / "bundles"
    bundles_dir.mkdir(parents=True, exist_ok=True)

    bundle_map: list[tuple[str, str, list[SkillEntry]]] = []
    bundle_stats: list[dict[str, object]] = []
    for (fname, title, _), sk_list in zip(BUNDLE_SPECS, grouped):
        bundle_map.append((fname, title, sk_list))
        content = _render_bundle(fname, title, sk_list, include_local=include_local)
        dest = bundles_dir / fname
        dest.write_text(content, encoding="utf-8")
        bundle_stats.append({
            "file": str(dest),
            "skills": len(sk_list),
            "bytes": len(content.encode("utf-8")),
        })

    instr_text = _render_instructions(bundle_map)
    instr_path = out_dir / "INSTRUCTIONS.md"
    instr_path.write_text(instr_text, encoding="utf-8")

    zip_count = 0
    zips_dir = out_dir / "claude-skills-zips"
    if zips_dir.is_dir():
        shutil.rmtree(zips_dir)
    if include_zips:
        zips_dir.mkdir(parents=True, exist_ok=True)
        for sk in skills:
            _write_skill_zip(sk, zips_dir / f"{sk.name}.zip", include_local=include_local)
            zip_count += 1

    return {
        "out_dir": str(out_dir),
        "total_skills": len(skills),
        "instructions_path": str(instr_path),
        "instructions_chars": len(instr_text),
        "bundles": bundle_stats,
        "zips_exported": zip_count,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Export ai-toolkit chat bundles for Claude Projects/Skills & Gemini Gems.")
    ap.add_argument(
        "--out",
        default=str(Path.home() / "Desktop" / "ai-toolkit-chat-bundles"),
        help="Output directory (default: ~/Desktop/ai-toolkit-chat-bundles)",
    )
    ap.add_argument("--no-zips", action="store_true", help="Skip generating individual Claude skill .zip archives")
    ap.add_argument(
        "--include-local",
        action="store_true",
        help="Include private *.local.md preference files (omitted by default for safety)",
    )
    args = ap.parse_args(argv)
    summary = export_bundles(
        Path(args.out).expanduser(),
        include_zips=not args.no_zips,
        include_local=args.include_local,
    )
    print(f"Exported {summary['total_skills']} skills to {summary['out_dir']}")
    print(f"  INSTRUCTIONS.md ({summary['instructions_chars']} chars)")
    for b in summary["bundles"]:  # type: ignore[union-attr]
        kb = int(b["bytes"]) / 1024
        print(f"  bundles/{Path(str(b['file'])).name}: {b['skills']} skills ({kb:.1f} KB)")
    if summary["zips_exported"]:
        print(f"  claude-skills-zips/: {summary['zips_exported']} individual .zip packages")
    return 0


if __name__ == "__main__":
    sys.exit(main())
