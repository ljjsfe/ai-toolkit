#!/usr/bin/env python3
"""List specifics an edit introduced: numbers, dates, quotes and names in AFTER that BEFORE lacks.

Usage:
  new_specifics.py BEFORE.md AFTER.md [--sources NOTES.md ...]

Run it after any rewriting pass (humanizer v4+ may add "a specific detail it knows to be true").
A specific counts as new when it appears in AFTER but in neither BEFORE nor any --sources file.
Each one must be traced to the writer or a source, or reverted / turned into [NEED: ...]
(writing law 1). Matching is literal after light normalisation (case, commas in numbers,
full-width digits) and on whole tokens: a number or date must not sit inside a longer number
("4" is not known from "14"), and a name or quote must not sit inside a longer word; it is a tripwire, so read the flagged lines rather than trusting a clean
run on prose that paraphrases heavily. Exit 1 when anything new is found.
"""
from __future__ import annotations

import argparse
import re
import sys
import unicodedata
from pathlib import Path

NUMBER_RE = re.compile(
    r"(?<![0-9A-Za-z_.])v\d+\.\d+(?:\.\d+)?(?:-[A-Za-z0-9.]+)?"
    r"|(?<![0-9A-Za-z_.])[-+]?\d+(?:,\d{3})*(?:\.\d+)?(?:\s?(?:%|percent|×|bn|万|亿|倍)|[xkm](?![a-z]))?",
    re.I,
)
EN_WORD_NUMBER_RE = re.compile(
    r"\b(?:(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)-(?:one|two|three|four|five|six|seven|eight|nine)"
    r"|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen"
    r"|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|dozen|hundred|thousand|million|billion)\b",
    re.I,
)
CN_NUMBER_RE = re.compile(
    r"百分之[一二两三四五六七八九十百千万零〇点]+"
    r"|[一二两三四五六七八九十百千万亿零〇]+(?:万|亿|倍|成|折)"
    r"|[二两三四五六七八九十百千万亿][一二两三四五六七八九十百千万亿零〇]*(?:千|百|个|次|天|周|月|年|小时|分钟|秒|人|家|元|美元|块|名|条|项)"
)
DATE_RE = re.compile(
    r"\b\d{4}[-/]\d{2}(?:[-/]\d{2})?\b"
    r"|\bQ[1-4](?:[\s-](?:19|20)\d{2}|[\s-]FY\d{2,4})?\b"
    r"|\bFY\d{2,4}\b"
    r"|(?:19|20)\d{2}年(?:\d{1,2}月)?(?:\d{1,2}日)?"
    r"|(?<!\d)\d{1,2}月\d{1,2}日"
    r"|\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+\d{1,2}(?:,\s*\d{4})?\b"
)
QUOTE_RE = re.compile(r"[\"“「『]([^\"”」』]{6,})[\"”」』]")
# Proper names: multi-word Latin phrases (mid-sentence, after CJK, or sentence-start),
# single-word mid-sentence/CJK-adjacent brands ("Stripe", "Redis"), CamelCase/dotted brands at
# sentence start ("GitHub", "OpenAI", "Vue.js"), and common Chinese institution/title names.
_NAME_WORD = r"(?:(?:Dr|Mr|Mrs|Ms|Mt|St|Jr|Sr|Prof)\.|(?:[A-Z]\.){2,}|[A-Z](?:[a-zA-Z0-9&-]|\.(?=[A-Za-z]))+)"
_CJK_LEFT = r"[\u4e00-\u9fff，。（「『：；、]"
NAME_RE = re.compile(
    rf"(?<=[a-z,;:) ])(?:{_NAME_WORD}(?:\s+(?:of|de|&)?\s*{_NAME_WORD})+)"
    rf"|(?<={_CJK_LEFT})(?:{_NAME_WORD}(?:\s+(?:of|de|&)?\s*{_NAME_WORD})*)"
    rf"|(?:(?<=^)|(?<=\n)|(?<=[.!?。！？]\s))(?:{_NAME_WORD}(?:\s+(?:of|de|&)?\s*{_NAME_WORD})+)"
)
SINGLE_BRAND_RE = re.compile(
    rf"(?<=[a-z,;:)\s])(?<!\. )(?<![!?] )(?<![\n])([A-Z][A-Za-z0-9.+-]*[a-z][A-Za-z0-9.+-]*)"
    rf"|(?:^|(?<=\n)|(?<=[.!?]\s))([A-Z][a-z0-9]*[A-Z][A-Za-z0-9]*|[A-Z][a-z]+\.[a-z]+)"
)
CN_TITLE_RE = re.compile(r"《([^》]{2,30})》")
CN_ORG_RE = re.compile(
    r"([\u4e00-\u9fff]{2,12}(?:大学|学院|研究院|研究所|实验室|公司|集团|银行|证券|基金|科技|官网|博客|日报|周刊|出版社|委员会|管理局)+)"
)
CN_ORG_LEAD_STRIP_RE = re.compile(r"^(?:参考|根据|来自|据|在|由|向|对|给|把|被|与|和|及|跟|从|到|为|使用|通过|依托|查看)+")
CN_GENERIC_ORG_RE = re.compile(r"^(?:这|那|每|各|该|本|某|我|你|他|她|它|其|一个|一家|这家|那家|我们|他们|自己|所有|全部|整个|大|小|新|老)")
SENTENCE_STARTER_WORDS = frozenset({
    "The", "A", "An", "This", "That", "These", "Those", "In", "On", "At", "For", "By", "With",
    "From", "After", "Before", "When", "While", "If", "But", "And", "Or", "So", "Yet", "As",
    "It", "We", "They", "You", "He", "She", "Our", "Their", "My", "Your", "His", "Her", "Its",
})


def norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"(?<=\d),(?=\d)", "", text)
    text = re.sub(r"(?<=\d)\s*percent\b", "%", text)
    text = re.sub(r"(?<=\d)\s+%", "%", text)
    return text


def _specifics_with_offsets(text: str) -> list[tuple[str, str, int]]:
    """(kind, surface form, start offset) in document order, deduplicated."""
    seen: dict[str, tuple[str, str, int]] = {}
    date_spans = [m.span() for m in DATE_RE.finditer(text)]
    name_spans: list[tuple[int, int]] = []

    def add(kind: str, surface: str, pos: int) -> None:
        surface = surface.strip()
        if not surface:
            return
        key = norm(surface)
        if key and key not in seen:
            seen[key] = (kind, surface, pos)

    for m in DATE_RE.finditer(text):
        add("date", m.group(0), m.start())
    for m in NUMBER_RE.finditer(text):
        if any(a <= m.start() < b for a, b in date_spans):
            continue
        surface = m.group(0).strip()
        if len(re.sub(r"\D", "", surface)) == 0:
            continue
        add("number", surface, m.start())
    for m in CN_NUMBER_RE.finditer(text):
        if any(a <= m.start() < b for a, b in date_spans):
            continue
        add("number", m.group(0), m.start())
    for m in EN_WORD_NUMBER_RE.finditer(text):
        if any(a <= m.start() < b for a, b in date_spans):
            continue
        add("number", m.group(0), m.start())
    for m in QUOTE_RE.finditer(text):
        add("quote", m.group(1), m.start(1))
    for m in NAME_RE.finditer(text):
        s, pos = m.group(0).strip(), m.start()
        parts = s.split()
        if len(parts) >= 2 and parts[0] in SENTENCE_STARTER_WORDS:
            trimmed = s[len(parts[0]) :].lstrip()
            pos += len(s) - len(trimmed)
            s = trimmed
        name_spans.append((pos, m.end()))
        add("name", s, pos)
    for m in SINGLE_BRAND_RE.finditer(text):
        grp = 1 if m.group(1) is not None else 2
        start, end = m.span(grp)
        if any(a <= start < b for a, b in name_spans) or any(a <= start < b for a, b in date_spans):
            continue
        # Ensure group 1 is truly mid-sentence (not immediately at start of line/text)
        if grp == 1 and (start == 0 or text[start - 1] == "\n"):
            continue
        s = m.group(grp)
        if s in SENTENCE_STARTER_WORDS or len(s) < 2:
            continue
        name_spans.append((start, end))
        add("name", s, start)
    for m in CN_TITLE_RE.finditer(text):
        add("name", m.group(1), m.start(1))
    for m in CN_ORG_RE.finditer(text):
        raw = m.group(1)
        cleaned = CN_ORG_LEAD_STRIP_RE.sub("", raw)
        if len(cleaned) < 4 or CN_GENERIC_ORG_RE.match(cleaned):
            continue
        offset = m.start(1) + (len(raw) - len(cleaned))
        add("name", cleaned, offset)
    return list(seen.values())


def specifics(text: str) -> list[tuple[str, str]]:
    """(kind, surface form) in document order, deduplicated."""
    return [(k, s) for k, s, _ in _specifics_with_offsets(text)]


def is_known(kind: str, surface: str, known: str) -> bool:
    """True when the normalised surface occurs in `known` as a whole token, not inside a longer one."""
    s = norm(surface)
    if kind == "number":
        # Strip dates from known text so "2026-11-14" never masks a newly added number "11" or "14".
        haystack = DATE_RE.sub(" ", known)
        if re.search(r"[\u4e00-\u9fff]", s):
            return s in haystack
        if re.fullmatch(r"[a-z-]+", s):
            return re.search(r"(?<!\w)" + re.escape(s) + r"(?!\w)", haystack) is not None
        left, right = r"(?<![\d.a-z])", r"(?!\.?\d)"
        return re.search(left + re.escape(s) + right, haystack) is not None
    if kind == "date":
        left, right = r"(?<![\d.])", r"(?!\.?\d)"
    else:
        left = r"(?<!\w)" if re.match(r"[A-Za-z0-9_]", s) else ""
        right = r"(?!\w)" if re.search(r"[A-Za-z0-9_]$", s) else ""
    return re.search(left + re.escape(s) + right, known) is not None


def new_specifics(before: str, after: str, sources: list[str]) -> list[tuple[str, str, int]]:
    known = norm(before + "\n" + "\n".join(sources))
    out = []
    for kind, surface, pos in _specifics_with_offsets(after):
        if is_known(kind, surface, known):
            continue
        line = after.count("\n", 0, pos) + 1
        out.append((kind, surface, line))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("before", type=Path)
    ap.add_argument("after", type=Path)
    ap.add_argument("--sources", type=Path, nargs="*", default=[])
    a = ap.parse_args(argv)
    try:
        before, after = a.before.read_text(encoding="utf-8"), a.after.read_text(encoding="utf-8")
        sources = [p.read_text(encoding="utf-8") for p in a.sources]
    except (OSError, UnicodeDecodeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    found = new_specifics(before, after, sources)
    for kind, surface, line in found:
        print(f"{a.after.name}:{line}: new {kind}: {surface}")
    print("OK: no new specifics" if not found else
          f"{len(found)} new specific(s): trace each to the writer or a source, or revert / mark [NEED: ...]")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
