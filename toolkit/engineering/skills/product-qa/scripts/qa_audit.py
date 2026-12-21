#!/usr/bin/env python3
"""Deterministic runtime E2E QA artifact verifier (Python 3 stdlib only).

Verifies Playwright JSON and JUnit XML reports, runtime browser telemetry,
freshness/evidence artifacts, accessibility violations, and spec [REQ-ID] coverage.

Exit codes:
  0 — PASS (warnings allowed)
  1 — FAIL (quality gate violation)
  2 — ERROR (invalid CLI/input/XML/JSON/regex contract; never raw traceback)
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET
from typing import Any

DEFAULT_TIER_BY_MODE = {
    "web": "l2b",
    "api": "l1",
    "cli": "l1",
    "mobile": "l2b",
}

REQUIRED_TELEMETRY_LIST_KEYS = (
    "visited_urls",
    "reloaded_urls",
    "viewports_tested",
    "console_errors",
    "page_errors",
    "http_5xx",
    "network_failures",
)

BENIGN_ABORT_RE = re.compile(r"\b(?:ERR_ABORTED|NS_BINDING_ABORTED)\b", re.I)

CRASH_FINGERPRINT_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("UnhandledPromiseRejection", re.compile(r"UnhandledPromiseRejection", re.I)),
    ("Uncaught (in promise)", re.compile(r"Uncaught\s*\(in promise\)", re.I)),
    ("PageError", re.compile(r"\bPageError\b")),
    ("Hydration failed", re.compile(r"Hydration failed", re.I)),
    ("Client-side exception", re.compile(r"Application error:\s*a client-side exception", re.I)),
    ("Python Traceback", re.compile(r"Traceback \(most recent call last\):")),
    ("HTTP 5xx", re.compile(r'HTTP/(?:1\.[01]|2(?:\.0)?)"?\s+50[0-9]\b')),
)

SENTINELS = (
    "__QA_SENTINEL_ALPHA_9182__",
    "completely different beta text 404",
    "[http://127.0.0.1:3000/app] Uncaught Error: synthetic fault status=500",
    "https://example.invalid/zeta/7391/deep/synthetic/path/segment/alpha/beta/gamma/delta/epsilon/omega/1234567890?k=v&trace=9999999999",
    '{"gamma": 503, "msg": "unexpected synthetic fault payload with extended diagnostic context for sentinel length coverage over 120 chars"}',
    "delta_omega_plain_token",
)
LITERAL_STRIP_RE = re.compile(
    r"\\.|\[[^\]]*\]|\{\d+(?:,\d*)?\}|\(\?(?:P<[^>]+>|[:a-zA-Z-]+)|[.^$*+?{}|()]"
)
FORBIDDEN_ALLOW_CONSTRUCT_RE = re.compile(r"\(\?(?:#|[=!]|<[=!])")

XML_FORBIDDEN_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.I)
DELTA_HEADER_RE = re.compile(r"^##\s+(ADDED|MODIFIED|REMOVED|RENAMED)\s+Requirements(?:\s+#+)?\s*$", re.I)
LIVING_HEADER_RE = re.compile(r"^##\s+Requirements(?:\s+#+)?\s*$", re.I)
ANY_H2_RE = re.compile(r"^##(?!#)\s+")
REQ_HEADER_RE = re.compile(r"^###\s+Requirement:\s*(.+?)(?:\s+#+)?\s*$")
RENAME_TO_RE = re.compile(r"^\s*[-*]\s*TO:\s*`?\s*(?:###\s+Requirement:\s*)?(.+?)\s*`?\s*$", re.I)
SPEC_REQ_ID_RE = re.compile(r"\[REQ-[A-Z0-9-]+\]")
FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})")
VIEWPORT_STR_RE = re.compile(r"^\s*(\d+)\s*[x×X]\s*(\d+)\s*$")

EVIDENCE_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg",
    ".aria", ".snap", ".html", ".txt", ".yml", ".yaml", ".json",
})


class InputContractError(Exception):
    """Raised on R1_INPUT_INTEGRITY or CLI usage errors (exit code 2)."""


class SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise InputContractError(f"CLI error: {message}")


@dataclass
class AllowRule:
    raw: str
    pattern_str: str
    reason: str
    regex: re.Pattern[str]
    matched_count: int = 0


@dataclass
class ParsedReport:
    path: Path
    fmt: str  # "playwright_json" | "junit_xml"
    total: int
    passed: int
    failed: int
    flaky: int
    skipped: int
    syntax_errors: int
    mtime: datetime
    start_dt: datetime
    end_dt: datetime
    has_embedded_time: bool
    passed_titles: list[str] = field(default_factory=list)
    embedded_logs: list[str] = field(default_factory=list)


def utc_from_ts(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def parse_iso_dt(value: Any, label: str, reference_dt: datetime | None = None) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise InputContractError(f"{label}: expected non-empty ISO-8601 timestamp string")
    raw = value.strip()
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise InputContractError(f"{label}: invalid ISO-8601 timestamp {value!r} ({exc})") from exc
    if dt.tzinfo is None:
        as_local = dt.astimezone(timezone.utc)
        if reference_dt is None:
            return as_local
        as_utc = dt.replace(tzinfo=timezone.utc)
        if abs((as_utc - reference_dt).total_seconds()) < abs((as_local - reference_dt).total_seconds()):
            return as_utc
        return as_local
    return dt.astimezone(timezone.utc)


def normalize_req_id(raw: str) -> str | None:
    s = raw.strip()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1].strip()
    s = s.upper().replace("_", "-")
    if not re.fullmatch(r"REQ-[A-Z0-9-]+", s):
        return None
    return f"[{s}]"


def compile_req_matcher(canonical_req: str) -> re.Pattern[str]:
    """Match [REQ-A-001], REQ-A-001, @REQ-A-001, or test_REQ_A_001_suffix without prefix collisions."""
    inner = canonical_req.strip("[]")
    parts = [re.escape(seg) for seg in inner.split("-") if seg]
    body = r"[-_]".join(parts)
    return re.compile(rf"(?<![A-Za-z0-9-]){body}(?![A-Za-z0-9-]|_[0-9]|(?-i:_[A-Z]))", re.I)


def match_spec_reqs_in_title(title: str, ordered_matchers: list[tuple[str, re.Pattern[str]]]) -> list[str]:
    """Longest-match-wins matcher so [REQ-PROJ-1-AUTH] never credits shorter [REQ-PROJ-1]."""
    claimed_spans: list[tuple[int, int]] = []
    hits: list[str] = []
    for rid, rx in ordered_matchers:
        matched_here = False
        for m in rx.finditer(title):
            s, e = m.span()
            if any(cs <= s and e <= ce for cs, ce in claimed_spans):
                continue
            claimed_spans.append((s, e))
            matched_here = True
        if matched_here:
            hits.append(rid)
    return hits


def strip_fences_and_comments(lines: list[str]) -> list[str]:
    out: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    in_comment = False
    for ln in lines:
        if fence_char is not None:
            if re.match(rf"^\s*{re.escape(fence_char)}{{{fence_len},}}\s*$", ln):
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
        if "<!--" in ln:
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


def _split_top_level_alternation(pattern: str) -> list[str]:
    branches: list[str] = []
    buf: list[str] = []
    depth = 0
    in_class = False
    escaped = False
    for ch in pattern:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            buf.append(ch)
            escaped = True
            continue
        if in_class:
            buf.append(ch)
            if ch == "]":
                in_class = False
            continue
        if ch == "[":
            in_class = True
            buf.append(ch)
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(depth - 1, 0)
            buf.append(ch)
        elif ch == "|" and depth == 0:
            branches.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    branches.append("".join(buf))
    return branches


def parse_allow_rules(raw_items: list[str]) -> list[AllowRule]:
    rules: list[AllowRule] = []
    for raw in raw_items:
        if "::" not in raw:
            raise InputContractError(
                f"R1_INPUT_INTEGRITY: --allow-error must use '<regex>::<reason>' format, got {raw!r}"
            )
        pattern_str, reason = raw.split("::", 1)
        pattern_str = pattern_str.strip()
        reason = reason.strip()
        if not pattern_str or not reason:
            raise InputContractError(
                f"R1_INPUT_INTEGRITY: --allow-error requires non-empty regex and reason, got {raw!r}"
            )
        if FORBIDDEN_ALLOW_CONSTRUCT_RE.search(pattern_str):
            raise InputContractError(
                f"R1_INPUT_INTEGRITY: --allow-error regex {pattern_str!r} may not use lookarounds or (?#...) comments"
            )
        try:
            compiled = re.compile(pattern_str, re.I)
        except re.error as exc:
            raise InputContractError(
                f"R1_INPUT_INTEGRITY: invalid --allow-error regex {pattern_str!r}: {exc}"
            ) from exc
        sentinel_hits = sum(1 for s in SENTINELS if compiled.search(s) is not None)
        branches = _split_top_level_alternation(pattern_str)
        min_branch_literals = min(
            len(re.sub(r"\s+", "", LITERAL_STRIP_RE.sub("", b))) for b in branches
        )
        if compiled.search("") is not None or sentinel_hits >= 2 or min_branch_literals < 4:
            raise InputContractError(
                f"R1_INPUT_INTEGRITY: --allow-error regex {pattern_str!r} is overly broad "
                f"(each branch needs >=4 literal chars and <2 synthetic sentinel matches)"
            )
        rules.append(AllowRule(raw=raw, pattern_str=pattern_str, reason=reason, regex=compiled))
    return rules


def parse_non_e2e_reqs(raw_items: list[str]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for raw in raw_items:
        if ":" not in raw:
            raise InputContractError(
                f"R1_INPUT_INTEGRITY: --non-e2e-req must use '<REQ_ID>:<reason>', got {raw!r}"
            )
        req_part, reason = raw.split(":", 1)
        norm = normalize_req_id(req_part)
        reason = reason.strip()
        if not norm or not reason:
            raise InputContractError(
                f"R1_INPUT_INTEGRITY: invalid --non-e2e-req {raw!r} (need REQ-... and non-empty reason)"
            )
        mapping[norm] = reason
    return mapping


def _collect_pw_stream_text(items: Any, out: list[str]) -> None:
    if not isinstance(items, list):
        return
    for item in items:
        if isinstance(item, str) and item.strip():
            out.append(item)
        elif isinstance(item, dict):
            txt = item.get("text")
            if isinstance(txt, str) and txt.strip():
                out.append(txt)


def _walk_pw_suites(
    suites: Any,
    prefix: list[str],
    counts: dict[str, int],
    passed_titles: list[str],
    embedded_logs: list[str],
    result_times: list[tuple[datetime, datetime]],
) -> None:
    if not isinstance(suites, list):
        return
    for suite in suites:
        if not isinstance(suite, dict):
            continue
        title = str(suite.get("title") or "").strip()
        next_prefix = prefix + ([title] if title else [])
        specs = suite.get("specs")
        if isinstance(specs, list):
            for spec in specs:
                if not isinstance(spec, dict):
                    continue
                spec_title = str(spec.get("title") or "").strip()
                spec_tags = [str(tg).strip() for tg in (spec.get("tags") or []) if isinstance(tg, str) and tg.strip()]
                spec_prefix = next_prefix + ([spec_title] if spec_title else [])
                tests = spec.get("tests")
                if not isinstance(tests, list):
                    continue
                for t in tests:
                    if not isinstance(t, dict):
                        continue
                    t_title = str(t.get("title") or "").strip()
                    t_tags = [str(tg).strip() for tg in (t.get("tags") or []) if isinstance(tg, str) and tg.strip()]
                    tag_suffix = " ".join(spec_tags + t_tags)
                    title_parts = spec_prefix + ([t_title] if t_title and t_title != spec_title else [])
                    if tag_suffix:
                        title_parts.append(tag_suffix)
                    full_title = " :: ".join(title_parts)
                    results = t.get("results") if isinstance(t.get("results"), list) else []
                    status = str(t.get("status") or "").lower()
                    expected_status = str(t.get("expectedStatus") or "passed").lower()
                    if not status and results:
                        last_st = str(results[-1].get("status") or "").lower()
                        status = "expected" if last_st == "passed" else ("skipped" if last_st == "skipped" else "unexpected")
                    if status == "expected" and expected_status == "failed":
                        counts["skipped"] += 1
                    elif status == "expected":
                        counts["passed"] += 1
                        passed_titles.append(full_title)
                    elif status == "flaky":
                        counts["flaky"] += 1
                        passed_titles.append(full_title)
                    elif status == "skipped":
                        counts["skipped"] += 1
                    else:
                        counts["failed"] += 1

                    for res in results:
                        if not isinstance(res, dict):
                            continue
                        _collect_pw_stream_text(res.get("stdout"), embedded_logs)
                        _collect_pw_stream_text(res.get("stderr"), embedded_logs)
                        err_obj = res.get("error")
                        if isinstance(err_obj, dict):
                            for k in ("message", "stack"):
                                if isinstance(err_obj.get(k), str) and err_obj[k].strip():
                                    embedded_logs.append(err_obj[k])
                        errs = res.get("errors")
                        if isinstance(errs, list):
                            for e in errs:
                                if isinstance(e, str) and e.strip():
                                    embedded_logs.append(e)
                                elif isinstance(e, dict):
                                    for k in ("message", "stack"):
                                        if isinstance(e.get(k), str) and e[k].strip():
                                            embedded_logs.append(e[k])
                        st_raw = res.get("startTime")
                        if isinstance(st_raw, str) and st_raw.strip():
                            try:
                                r_start = parse_iso_dt(st_raw, "result.startTime")
                                dur_ms = float(res.get("duration") or 0)
                                result_times.append((r_start, r_start + timedelta(milliseconds=max(dur_ms, 0.0))))
                            except (InputContractError, TypeError, ValueError):
                                pass
        _walk_pw_suites(suite.get("suites"), next_prefix, counts, passed_titles, embedded_logs, result_times)


def parse_playwright_json(path: Path, text: str, mtime: datetime) -> ParsedReport:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise InputContractError(
            f"R1_INPUT_INTEGRITY: invalid JSON in {path} (line {exc.lineno}, col {exc.colno}: {exc.msg})"
        ) from exc
    if not isinstance(data, dict):
        raise InputContractError(f"R1_INPUT_INTEGRITY: {path}: Playwright JSON root must be an object")

    counts = {"passed": 0, "failed": 0, "flaky": 0, "skipped": 0}
    passed_titles: list[str] = []
    embedded_logs: list[str] = []
    result_times: list[tuple[datetime, datetime]] = []

    _walk_pw_suites(data.get("suites"), [], counts, passed_titles, embedded_logs, result_times)
    traversed_total = sum(counts.values())

    stats = data.get("stats") if isinstance(data.get("stats"), dict) else {}
    if traversed_total == 0 and stats:
        try:
            counts["passed"] = int(stats.get("expected") or 0)
            counts["failed"] = int(stats.get("unexpected") or 0)
            counts["flaky"] = int(stats.get("flaky") or 0)
            counts["skipped"] = int(stats.get("skipped") or 0)
        except (TypeError, ValueError) as exc:
            raise InputContractError(f"R1_INPUT_INTEGRITY: {path}: non-numeric stats values") from exc

    top_errors = data.get("errors")
    syntax_errors = 0
    if isinstance(top_errors, list):
        syntax_errors = len(top_errors)
        for e in top_errors:
            if isinstance(e, str):
                embedded_logs.append(e)
            elif isinstance(e, dict):
                msg = e.get("message") or e.get("stack") or json.dumps(e)
                embedded_logs.append(str(msg))

    has_embedded_time = False
    start_dt = mtime
    end_dt = mtime
    if isinstance(stats.get("startTime"), str) and stats["startTime"].strip():
        start_dt = parse_iso_dt(stats["startTime"], f"{path}: stats.startTime")
        dur_ms = float(stats.get("duration") or 0)
        end_dt = start_dt + timedelta(milliseconds=max(dur_ms, 0.0))
        has_embedded_time = True
    elif result_times:
        start_dt = min(a for a, _ in result_times)
        end_dt = max(b for _, b in result_times)
        has_embedded_time = True

    total = counts["passed"] + counts["failed"] + counts["flaky"] + counts["skipped"]
    return ParsedReport(
        path=path,
        fmt="playwright_json",
        total=total,
        passed=counts["passed"],
        failed=counts["failed"],
        flaky=counts["flaky"],
        skipped=counts["skipped"],
        syntax_errors=syntax_errors,
        mtime=mtime,
        start_dt=start_dt,
        end_dt=end_dt,
        has_embedded_time=has_embedded_time,
        passed_titles=passed_titles,
        embedded_logs=embedded_logs,
    )


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _has_prolog_dtd(text: str) -> bool:
    """Detect <!DOCTYPE / <!ENTITY in the XML prolog without false-positiving on CDATA HTML logs."""
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if text.startswith("<?", i):
            end = text.find("?>", i + 2)
            i = n if end == -1 else end + 2
        elif text.startswith("<!--", i):
            end = text.find("-->", i + 4)
            i = n if end == -1 else end + 3
        elif text.startswith("<!", i):
            return bool(XML_FORBIDDEN_RE.search(text[i : i + 4096]))
        else:
            return False
    return False


def parse_junit_xml(path: Path, text: str, mtime: datetime) -> ParsedReport:
    if _has_prolog_dtd(text):
        raise InputContractError(
            f"R1_INPUT_INTEGRITY: {path}: XML DOCTYPE/ENTITY declarations are forbidden (XXE guard)"
        )
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        line, col = exc.position if hasattr(exc, "position") and exc.position else (0, 0)
        raise InputContractError(
            f"R1_INPUT_INTEGRITY: invalid XML in {path} (line {line}, col {col}: {exc})"
        ) from exc

    root_name = _strip_ns(root.tag).lower()
    if root_name in ("testsuites", "testsuite"):
        suites = [el for el in root.iter() if _strip_ns(el.tag).lower() == "testsuite"]
    else:
        raise InputContractError(
            f"R1_INPUT_INTEGRITY: {path}: unsupported XML root <{root.tag}> (expected <testsuites> or <testsuite>)"
        )

    passed = failed = skipped = 0
    passed_titles: list[str] = []
    embedded_logs: list[str] = []
    suite_times: list[tuple[datetime, datetime]] = []
    saw_testcase = False

    for suite in suites:
        suite_name = (suite.attrib.get("name") or "").strip()
        ts_raw = suite.attrib.get("timestamp")
        if ts_raw:
            try:
                s_dt = parse_iso_dt(ts_raw, f"{path}: testsuite@timestamp", reference_dt=mtime)
                dur_s = float(suite.attrib.get("time") or 0)
                suite_times.append((s_dt, s_dt + timedelta(seconds=max(dur_s, 0.0))))
            except (InputContractError, ValueError):
                pass
        suite_tc_failed = 0
        suite_tc_seen = False
        has_child_suite = any(_strip_ns(c.tag).lower() == "testsuite" for c in suite)
        for child in suite:
            ctag = _strip_ns(child.tag).lower()
            if ctag in ("system-out", "system-err") and child.text and child.text.strip():
                embedded_logs.append(child.text)
            elif ctag == "testcase":
                saw_testcase = True
                suite_tc_seen = True
                cname = (child.attrib.get("classname") or "").strip()
                tname = (child.attrib.get("name") or "").strip()
                parts = [p for p in (suite_name, cname, tname) if p]
                full_title = " :: ".join(parts)
                is_failed = False
                is_skipped = False
                for tc_child in child:
                    sub = _strip_ns(tc_child.tag).lower()
                    if sub in ("failure", "error"):
                        is_failed = True
                        msg = tc_child.attrib.get("message") or ""
                        body = tc_child.text or ""
                        if msg or body:
                            embedded_logs.append(f"{msg}\n{body}".strip())
                    elif sub == "skipped":
                        is_skipped = True
                    elif sub in ("system-out", "system-err") and tc_child.text and tc_child.text.strip():
                        embedded_logs.append(tc_child.text)
                if is_failed:
                    failed += 1
                    suite_tc_failed += 1
                elif is_skipped:
                    skipped += 1
                else:
                    passed += 1
                    passed_titles.append(full_title)
        if not has_child_suite:
            try:
                attr_f = int(suite.attrib.get("failures") or 0) + int(suite.attrib.get("errors") or 0)
            except ValueError:
                attr_f = 0
            if suite_tc_seen and attr_f > suite_tc_failed:
                failed += attr_f - suite_tc_failed
            elif not suite_tc_seen and attr_f > 0:
                failed += attr_f
                saw_testcase = True

    if not saw_testcase:
        leaf_suites = [
            s for s in suites
            if not any(_strip_ns(c.tag).lower() == "testsuite" for c in s)
        ]
        for suite in leaf_suites:
            try:
                t_cnt = int(suite.attrib.get("tests") or 0)
                f_cnt = int(suite.attrib.get("failures") or 0) + int(suite.attrib.get("errors") or 0)
                s_cnt = int(suite.attrib.get("skipped") or 0)
            except ValueError:
                t_cnt = f_cnt = s_cnt = 0
            failed += f_cnt
            skipped += s_cnt
            passed += max(t_cnt - f_cnt - s_cnt, 0)

    has_embedded_time = bool(suite_times)
    start_dt = min(a for a, _ in suite_times) if suite_times else mtime
    end_dt = max(b for _, b in suite_times) if suite_times else mtime
    total = passed + failed + skipped
    return ParsedReport(
        path=path,
        fmt="junit_xml",
        total=total,
        passed=passed,
        failed=failed,
        flaky=0,
        skipped=skipped,
        syntax_errors=0,
        mtime=mtime,
        start_dt=start_dt,
        end_dt=end_dt,
        has_embedded_time=has_embedded_time,
        passed_titles=passed_titles,
        embedded_logs=embedded_logs,
    )


def parse_report_file(path: Path) -> ParsedReport:
    if not path.exists() or not path.is_file():
        raise InputContractError(f"R1_INPUT_INTEGRITY: report file not found: {path}")
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        mtime = utc_from_ts(path.stat().st_mtime)
    except OSError as exc:
        raise InputContractError(f"R1_INPUT_INTEGRITY: cannot read {path}: {exc}") from exc

    stripped = text.lstrip()
    if path.suffix.lower() == ".json" or stripped.startswith("{") or stripped.startswith("["):
        return parse_playwright_json(path, text, mtime)
    return parse_junit_xml(path, text, mtime)


def extract_spec_reqs(spec_path: Path, warnings: list[str]) -> list[str]:
    if not spec_path.exists():
        raise InputContractError(f"R1_INPUT_INTEGRITY: --spec path does not exist: {spec_path}")
    spec_files: list[Path] = []
    if spec_path.is_file():
        spec_files = [spec_path]
    else:
        specs_sub = spec_path / "specs"
        if specs_sub.is_dir():
            spec_files = sorted(specs_sub.rglob("spec.md"))
        if not spec_files:
            excluded = {"archive", "changes"}
            spec_files = sorted(
                p for p in spec_path.rglob("spec.md")
                if not (excluded & set(p.relative_to(spec_path).parts))
            )
    if not spec_files:
        warnings.append(f"R8_MULTI_REPORT_REQ_MATRIX: no spec.md files found under {spec_path}")
        return []

    req_ids: list[str] = []
    seen: set[str] = set()
    for sf in spec_files:
        lines = strip_fences_and_comments(sf.read_text(encoding="utf-8", errors="replace").splitlines())
        section: str | None = None
        for ln in lines:
            m_delta = DELTA_HEADER_RE.match(ln)
            if m_delta:
                section = m_delta.group(1).upper()
                continue
            if LIVING_HEADER_RE.match(ln):
                section = "LIVING"
                continue
            if ANY_H2_RE.match(ln):
                section = None
                continue
            if section in ("ADDED", "MODIFIED", "LIVING"):
                if REQ_HEADER_RE.match(ln):
                    for rid in SPEC_REQ_ID_RE.findall(ln):
                        if rid not in seen:
                            seen.add(rid)
                            req_ids.append(rid)
            elif section == "RENAMED":
                m_to = RENAME_TO_RE.match(ln)
                if m_to:
                    for rid in SPEC_REQ_ID_RE.findall(m_to.group(1)):
                        if rid not in seen:
                            seen.add(rid)
                            req_ids.append(rid)
    return req_ids


def meaningful_urls(urls: list[Any]) -> list[str]:
    out: list[str] = []
    for u in urls:
        if isinstance(u, str):
            s = u.strip()
            if s and s.lower() != "about:blank":
                out.append(s)
    return out


def parse_viewport_width(entry: Any) -> tuple[int, int] | None:
    if isinstance(entry, dict):
        w = entry.get("width")
        h = entry.get("height", 0)
        if isinstance(w, (int, float)) and w > 0:
            return int(w), int(h) if isinstance(h, (int, float)) else 0
    elif isinstance(entry, str):
        m = VIEWPORT_STR_RE.match(entry)
        if m:
            return int(m.group(1)), int(m.group(2))
    return None


def match_allow_rules(message: str, rules: list[AllowRule]) -> bool:
    for rule in rules:
        if rule.regex.search(message):
            rule.matched_count += 1
            return True
    return False


def format_item(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        if "url" in item and "status" in item:
            extra = {k: v for k, v in item.items() if k not in ("url", "status")}
            base = f"{item['url']} status={item['status']}"
            return f"{base} {json.dumps(extra, ensure_ascii=False, sort_keys=True)}" if extra else base
        if "url" in item and "failure" in item:
            extra = {k: v for k, v in item.items() if k not in ("url", "failure")}
            base = f"{item['url']} failure={item['failure']}"
            return f"{base} {json.dumps(extra, ensure_ascii=False, sort_keys=True)}" if extra else base
        if "text" in item and "url" in item:
            return f"[{item['url']}] {item['text']}" if item.get("url") else str(item["text"])
    try:
        return json.dumps(item, ensure_ascii=False, sort_keys=True)
    except TypeError:
        return str(item)


def load_telemetry_sources(raw_paths: list[str]) -> tuple[list[tuple[Path, dict[str, Any], datetime]], list[str]]:
    """Load one or more telemetry JSON files or directories containing telemetry*.json."""
    resolved_files: list[Path] = []
    for raw in raw_paths:
        p = Path(raw)
        if not p.exists():
            raise InputContractError(f"R1_INPUT_INTEGRITY: telemetry path not found: {p}")
        if p.is_dir():
            found = sorted(f for f in p.glob("telemetry*.json") if f.is_file())
            if not found:
                raise InputContractError(f"R1_INPUT_INTEGRITY: no telemetry*.json files found in directory: {p}")
            resolved_files.extend(found)
        elif p.is_file():
            resolved_files.append(p)
        else:
            raise InputContractError(f"R1_INPUT_INTEGRITY: telemetry path is not a file or directory: {p}")

    loaded: list[tuple[Path, dict[str, Any], datetime]] = []
    errors: list[str] = []
    for tf in resolved_files:
        try:
            raw_tel = tf.read_text(encoding="utf-8-sig", errors="replace")
            tf_mtime = utc_from_ts(tf.stat().st_mtime)
            parsed = json.loads(raw_tel)
        except json.JSONDecodeError as exc:
            raise InputContractError(
                f"R1_INPUT_INTEGRITY: invalid JSON in {tf} (line {exc.lineno}, col {exc.colno}: {exc.msg})"
            ) from exc
        except OSError as exc:
            raise InputContractError(f"R1_INPUT_INTEGRITY: cannot read {tf}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise InputContractError(f"R1_INPUT_INTEGRITY: {tf}: telemetry root must be a JSON object")
        loaded.append((tf, parsed, tf_mtime))
    return loaded, errors


def build_payload(
    *,
    status: str,
    exit_code: int,
    mode: str,
    tier: str,
    reports: list[ParsedReport],
    telemetry_counts: tuple[int, int],
    req_coverage: dict[str, dict[str, Any]],
    allow_rules: list[AllowRule],
    failures: list[str],
    warnings: list[str],
) -> dict[str, Any]:
    total_tests = sum(r.total for r in reports)
    passed = sum(r.passed for r in reports)
    failed = sum(r.failed for r in reports)
    flaky = sum(r.flaky for r in reports)
    skipped = sum(r.skipped for r in reports)
    spec_total = len(req_coverage)
    spec_covered = sum(1 for v in req_coverage.values() if v["status"] in ("covered", "exempted"))
    return {
        "status": status,
        "exit_code": exit_code,
        "mode": mode,
        "tier": tier,
        "summary": {
            "reports_checked": len(reports),
            "total_tests": total_tests,
            "passed": passed,
            "failed": failed,
            "flaky": flaky,
            "skipped": skipped,
            "visited_urls": telemetry_counts[0],
            "reloaded_urls": telemetry_counts[1],
            "spec_reqs_total": spec_total,
            "spec_reqs_covered": spec_covered,
        },
        "reports": [
            {
                "path": str(r.path),
                "format": r.fmt,
                "total": r.total,
                "passed": r.passed,
                "failed": r.failed,
                "flaky": r.flaky,
                "skipped": r.skipped,
                "syntax_errors": r.syntax_errors,
            }
            for r in reports
        ],
        "req_coverage": req_coverage,
        "exemptions_applied": [
            {
                "pattern": rule.pattern_str,
                "reason": rule.reason,
                "matched_count": rule.matched_count,
            }
            for rule in allow_rules
        ],
        "failures": failures,
        "warnings": warnings,
    }


def render_human(payload: dict[str, Any]) -> str:
    s = payload["summary"]
    lines = [
        f"qa_audit.py: {payload['status'].upper()} (exit {payload['exit_code']}) "
        f"[mode={payload['mode']} tier={payload['tier']}]",
        f"Reports: {s['reports_checked']} | Tests: {s['total_tests']} "
        f"(passed={s['passed']} failed={s['failed']} flaky={s['flaky']} skipped={s['skipped']})",
    ]
    if payload["mode"] == "web" or s["visited_urls"] or s["reloaded_urls"]:
        lines.append(f"Browser telemetry: visited_urls={s['visited_urls']} reloaded_urls={s['reloaded_urls']}")
    if s["spec_reqs_total"]:
        lines.append(f"Spec coverage: {s['spec_reqs_covered']}/{s['spec_reqs_total']} [REQ-ID]s")
    if payload["exemptions_applied"]:
        lines.append("Exemptions (--allow-error):")
        for ex in payload["exemptions_applied"]:
            lines.append(f"  - /{ex['pattern']}/ (matched={ex['matched_count']}) :: {ex['reason']}")
    if payload["warnings"]:
        lines.append("Warnings:")
        for w in payload["warnings"]:
            lines.append(f"  - {w}")
    if payload["failures"]:
        lines.append("Failures:")
        for f in payload["failures"]:
            lines.append(f"  - {f}")
    return "\n".join(lines)


def run(argv: list[str]) -> tuple[int, dict[str, Any]]:
    parser = SafeArgumentParser(prog="qa_audit.py", add_help=True)
    parser.add_argument("--mode", required=True, choices=("web", "api", "mobile", "cli"))
    parser.add_argument("--report", action="append", required=True, help="Playwright JSON or JUnit XML report path")
    parser.add_argument("--tier", choices=("l1", "l2a", "l2b", "l3"), default=None)
    parser.add_argument("--telemetry", action="append", default=[], help="Runtime browser telemetry.json path or directory (repeatable; required for --mode web)")
    parser.add_argument("--spec", default=None, help="Change directory or spec.md file for [REQ-ID] coverage")
    parser.add_argument("--non-e2e-req", action="append", default=[], help="REQ_ID:reason non-E2E exemption")
    parser.add_argument("--allow-error", action="append", default=[], help="REGEX::REASON targeted error exemption")
    parser.add_argument("--evidence-dir", default=None, help="Directory holding screenshots/snapshots from this run")
    parser.add_argument("--since", default=None, help="File path or ISO-8601 timestamp reports must post-date")
    parser.add_argument("--max-age-minutes", type=float, default=30.0)
    parser.add_argument("--skew-seconds", type=float, default=120.0)
    parser.add_argument("--strict-flaky", action="store_true")
    parser.add_argument("--require-axe", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")

    args = parser.parse_args(argv)
    mode = args.mode
    tier = args.tier or DEFAULT_TIER_BY_MODE[mode]
    if args.max_age_minutes < 0 or args.skew_seconds < 0:
        raise InputContractError("R1_INPUT_INTEGRITY: --max-age-minutes and --skew-seconds must be >= 0")

    effective_strict_flaky = args.strict_flaky or (tier == "l3")
    effective_require_axe = args.require_axe or (mode == "web" and tier == "l3")

    # R1: validate exemptions, non-E2E reqs, since, evidence-dir, and parse all reports
    allow_rules = parse_allow_rules(args.allow_error)
    non_e2e_reqs = parse_non_e2e_reqs(args.non_e2e_req)

    since_dt: datetime | None = None
    if args.since is not None:
        since_path = Path(args.since)
        if since_path.exists():
            since_dt = utc_from_ts(since_path.stat().st_mtime)
        else:
            since_dt = parse_iso_dt(args.since, "R1_INPUT_INTEGRITY: --since")

    evidence_dir: Path | None = None
    if args.evidence_dir is not None:
        evidence_dir = Path(args.evidence_dir)
        if not evidence_dir.exists() or not evidence_dir.is_dir():
            raise InputContractError(f"R1_INPUT_INTEGRITY: --evidence-dir is not a directory: {evidence_dir}")

    reports = [parse_report_file(Path(rp)) for rp in args.report]

    telemetry_entries: list[tuple[Path, dict[str, Any], datetime]] = []
    if args.telemetry:
        telemetry_entries, _ = load_telemetry_sources(args.telemetry)

    failures: list[str] = []
    warnings: list[str] = []
    now = datetime.now(timezone.utc)
    skew = timedelta(seconds=args.skew_seconds)
    max_age = timedelta(minutes=args.max_age_minutes)

    # R2 & R3: per-report non-empty, zero unexpected/syntax errors, flaky gate
    for rep in reports:
        if rep.total == 0:
            failures.append(f"R2_PER_REPORT_NON_EMPTY: {rep.path} has 0 total tests")
        elif rep.skipped == rep.total:
            failures.append(f"R2_PER_REPORT_NON_EMPTY: {rep.path} has all {rep.total} tests skipped")
        elif rep.passed == 0 and rep.flaky == 0:
            failures.append(f"R2_PER_REPORT_NON_EMPTY: {rep.path} has 0 passing tests")

        if rep.failed > 0:
            failures.append(f"R3_ZERO_UNEXPECTED_AND_FLAKY: {rep.path} has {rep.failed} failed/unexpected test(s)")
        if rep.syntax_errors > 0:
            failures.append(f"R3_ZERO_UNEXPECTED_AND_FLAKY: {rep.path} has {rep.syntax_errors} top-level/syntax error(s)")
        if rep.flaky > 0:
            msg = f"R3_ZERO_UNEXPECTED_AND_FLAKY: {rep.path} has {rep.flaky} flaky test(s)"
            if effective_strict_flaky:
                failures.append(msg)
            else:
                warnings.append(msg)

    # R4: telemetry presence, schema & cross-consistency with anchor report(s)
    tel_valid_schema = False
    visited_urls: list[str] = []
    reloaded_urls: list[str] = []
    viewports_tested: list[Any] = []
    horizontal_overflows: list[Any] = []
    axe_violations: list[Any] = []
    axe_scanned = False
    merged_buckets: dict[str, list[Any]] = {
        "page_errors": [],
        "http_5xx": [],
        "console_errors": [],
        "network_failures": [],
    }
    telemetry_check_times: list[tuple[Path, datetime, datetime | None]] = []

    if mode == "web" and not telemetry_entries:
        failures.append("R4_TELEMETRY_CROSS_CONSISTENCY: --mode web requires --telemetry <telemetry.json|dir>")
    elif telemetry_entries:
        pw_reports = [r for r in reports if r.fmt == "playwright_json"]
        anchors = pw_reports if pw_reports else reports
        min_start = min(r.start_dt for r in anchors)
        max_end = max(r.end_dt for r in anchors)
        min_mtime_win = min(min(r.start_dt, r.mtime) for r in anchors)
        max_mtime_win = max(max(r.end_dt, r.mtime) for r in anchors)

        all_schemas_ok = True
        for tf, tdata, tf_mtime in telemetry_entries:
            missing_keys = [k for k in REQUIRED_TELEMETRY_LIST_KEYS if k not in tdata or not isinstance(tdata[k], list)]
            if missing_keys:
                all_schemas_ok = False
                failures.append(
                    f"R4_TELEMETRY_CROSS_CONSISTENCY: {tf} missing/non-list required keys: {', '.join(missing_keys)}"
                )
            else:
                visited_urls.extend(meaningful_urls(tdata["visited_urls"]))
                reloaded_urls.extend(meaningful_urls(tdata["reloaded_urls"]))
                viewports_tested.extend(tdata["viewports_tested"])
                for bk in merged_buckets:
                    merged_buckets[bk].extend(tdata[bk])

            if "horizontal_overflows" in tdata:
                if isinstance(tdata["horizontal_overflows"], list):
                    horizontal_overflows.extend(tdata["horizontal_overflows"])
                else:
                    failures.append(f"R4_TELEMETRY_CROSS_CONSISTENCY: {tf} horizontal_overflows must be a list")
            if "axe_violations" in tdata:
                if isinstance(tdata["axe_violations"], list):
                    axe_violations.extend(tdata["axe_violations"])
                else:
                    failures.append(f"R4_TELEMETRY_CROSS_CONSISTENCY: {tf} axe_violations must be a list")
            if "axe_scanned" in tdata:
                if isinstance(tdata["axe_scanned"], bool):
                    axe_scanned = axe_scanned or tdata["axe_scanned"]
                else:
                    failures.append(f"R4_TELEMETRY_CROSS_CONSISTENCY: {tf} axe_scanned must be boolean")

            tf_collected_dt: datetime | None = None
            try:
                tf_started_dt = parse_iso_dt(tdata.get("started_at"), f"{tf}: started_at")
                tf_collected_dt = parse_iso_dt(tdata.get("collected_at"), f"{tf}: collected_at")
                if tf_started_dt > tf_collected_dt:
                    failures.append(
                        f"R4_TELEMETRY_CROSS_CONSISTENCY: {tf} started_at ({tdata.get('started_at')}) "
                        f"is after collected_at ({tdata.get('collected_at')})"
                    )
            except InputContractError as exc:
                failures.append(f"R4_TELEMETRY_CROSS_CONSISTENCY: {exc}")

            telemetry_check_times.append((tf, tf_mtime, tf_collected_dt))
            if tf_collected_dt is not None:
                if not (min_start - skew <= tf_collected_dt <= max_end + skew):
                    failures.append(
                        f"R4_TELEMETRY_CROSS_CONSISTENCY: {tf} collected_at ({tf_collected_dt.isoformat()}) "
                        f"outside report window [{min_start.isoformat()} .. {max_end.isoformat()}] +/- {int(args.skew_seconds)}s"
                    )
                if not (min_mtime_win - skew <= tf_mtime <= max_mtime_win + skew):
                    failures.append(
                        f"R4_TELEMETRY_CROSS_CONSISTENCY: {tf} mtime ({tf_mtime.isoformat()}) "
                        f"outside report execution window by more than {int(args.skew_seconds)}s"
                    )
        tel_valid_schema = all_schemas_ok

    # R5: Dual-channel silent error scan (Channel A telemetry + Channel B report stdout/stderr)
    if telemetry_entries and tel_valid_schema:
        for bucket in ("page_errors", "http_5xx", "console_errors"):
            for entry in merged_buckets[bucket]:
                text_entry = format_item(entry)
                if not match_allow_rules(text_entry, allow_rules):
                    failures.append(f"R5_DUAL_SILENT_ERROR_SCAN [telemetry.{bucket}]: {text_entry}")
        for entry in merged_buckets["network_failures"]:
            text_entry = format_item(entry)
            if BENIGN_ABORT_RE.search(text_entry):
                continue
            if not match_allow_rules(text_entry, allow_rules):
                failures.append(f"R5_DUAL_SILENT_ERROR_SCAN [telemetry.network_failures]: {text_entry}")

    for rep in reports:
        seen_hits: set[tuple[str, str]] = set()
        for blob in rep.embedded_logs:
            for line in blob.splitlines():
                line_s = line.strip()
                if not line_s:
                    continue
                for label, rx in CRASH_FINGERPRINT_RES:
                    if rx.search(line_s):
                        key = (label, line_s)
                        if key in seen_hits:
                            continue
                        seen_hits.add(key)
                        if not match_allow_rules(line_s, allow_rules):
                            failures.append(
                                f"R5_DUAL_SILENT_ERROR_SCAN [{rep.path.name} {label}]: {line_s[:240]}"
                            )
                        break

    # R6: Tier behaviour floor (web mode)
    if mode == "web" and telemetry_entries and tel_valid_schema:
        if len(visited_urls) < 1:
            failures.append("R6_TIER_BEHAVIOUR_FLOOR: visited_urls must contain at least 1 URL")
        if horizontal_overflows:
            failures.append(
                f"R6_TIER_BEHAVIOUR_FLOOR: detected {len(horizontal_overflows)} horizontal overflow(s): "
                f"{format_item(horizontal_overflows[0])}"
            )
        if tier in ("l2b", "l3") and len(reloaded_urls) < 1:
            failures.append(
                f"R6_TIER_BEHAVIOUR_FLOOR: tier {tier} requires reloaded_urls >= 1 (page.reload() persistence check)"
            )
        if tier == "l3":
            parsed_vps = [vp for vp in (parse_viewport_width(v) for v in viewports_tested) if vp is not None]
            distinct_vps = set(parsed_vps)
            has_mobile = any(w < 500 for w, _ in distinct_vps)
            has_desktop = any(w >= 1024 for w, _ in distinct_vps)
            if len(distinct_vps) < 2 or not (has_mobile and has_desktop):
                failures.append(
                    "R6_TIER_BEHAVIOUR_FLOOR: tier l3 requires >=2 viewports covering both mobile (<500px) and desktop (>=1024px)"
                )

    # R7: Freshness, --since, and --evidence-dir
    cutoff = now - max_age
    future_limit = now + skew
    for rep in reports:
        if rep.mtime < cutoff:
            failures.append(
                f"R7_FRESHNESS_AND_EVIDENCE: {rep.path} mtime ({rep.mtime.isoformat()}) exceeds max age ({args.max_age_minutes}m)"
            )
        elif rep.has_embedded_time and rep.end_dt < cutoff:
            failures.append(
                f"R7_FRESHNESS_AND_EVIDENCE: {rep.path} embedded timestamp ({rep.end_dt.isoformat()}) exceeds max age ({args.max_age_minutes}m)"
            )
        if rep.has_embedded_time and rep.start_dt > future_limit:
            failures.append(
                f"R7_FRESHNESS_AND_EVIDENCE: {rep.path} embedded timestamp ({rep.start_dt.isoformat()}) is in the future"
            )
        if since_dt is not None:
            if rep.mtime < since_dt or (rep.has_embedded_time and rep.end_dt < since_dt):
                failures.append(
                    f"R7_FRESHNESS_AND_EVIDENCE: {rep.path} predates --since baseline ({since_dt.isoformat()})"
                )

    for tf, tf_mtime, tf_collected_dt in telemetry_check_times:
        if tf_mtime < cutoff or (tf_collected_dt is not None and tf_collected_dt < cutoff):
            failures.append(
                f"R7_FRESHNESS_AND_EVIDENCE: {tf} exceeds max age ({args.max_age_minutes}m)"
            )
        if tf_collected_dt is not None and tf_collected_dt > future_limit:
            failures.append(
                f"R7_FRESHNESS_AND_EVIDENCE: {tf} collected_at ({tf_collected_dt.isoformat()}) is in the future"
            )
        if since_dt is not None and (
            tf_mtime < since_dt or (tf_collected_dt is not None and tf_collected_dt < since_dt)
        ):
            failures.append(
                f"R7_FRESHNESS_AND_EVIDENCE: {tf} predates --since baseline ({since_dt.isoformat()})"
            )

    if evidence_dir is not None:
        min_all_start = min(min(r.start_dt, r.mtime) for r in reports)
        ev_files = [
            p for p in sorted(evidence_dir.rglob("*"))
            if p.is_file() and not any(part.startswith(".") for part in p.relative_to(evidence_dir).parts)
        ]
        valid_media_count = 0
        for ef in ev_files:
            st = ef.stat()
            if st.st_size == 0:
                failures.append(f"R7_FRESHNESS_AND_EVIDENCE: 0-byte evidence file {ef}")
                continue
            ef_mtime = utc_from_ts(st.st_mtime)
            if ef_mtime < min_all_start - skew:
                failures.append(
                    f"R7_FRESHNESS_AND_EVIDENCE: stale evidence file {ef} (mtime {ef_mtime.isoformat()} predates report start)"
                )
            if ef.suffix.lower() in EVIDENCE_EXTENSIONS:
                valid_media_count += 1
        if valid_media_count < 1:
            failures.append(
                f"R7_FRESHNESS_AND_EVIDENCE: {evidence_dir} contains no non-empty screenshot/snapshot evidence files"
            )

    # R8: Multi-report [REQ-ID] coverage matrix
    req_coverage: dict[str, dict[str, Any]] = {}
    if args.spec is not None:
        spec_reqs = extract_spec_reqs(Path(args.spec), warnings)
        ordered_matchers = [
            (rid, compile_req_matcher(rid))
            for rid in sorted(spec_reqs, key=len, reverse=True)
        ]
        covered_by: dict[str, list[str]] = {}
        for rep in reports:
            for title in rep.passed_titles:
                for rid in match_spec_reqs_in_title(title, ordered_matchers):
                    covered_by.setdefault(rid, []).append(f"{rep.path.name}: {title}")
        missing_reqs: list[str] = []
        for rid in spec_reqs:
            if rid in covered_by:
                req_coverage[rid] = {"status": "covered", "evidence": covered_by[rid]}
            elif rid in non_e2e_reqs:
                req_coverage[rid] = {"status": "exempted", "evidence": [f"non-e2e: {non_e2e_reqs[rid]}"]}
            else:
                req_coverage[rid] = {"status": "uncovered", "evidence": []}
                missing_reqs.append(rid)
        if missing_reqs:
            failures.append(
                f"R8_MULTI_REPORT_REQ_MATRIX: uncovered spec requirement(s): {', '.join(missing_reqs)}"
            )

    # R9: @axe-core accessibility gate
    if effective_require_axe:
        if not telemetry_entries or not axe_scanned:
            failures.append(
                "R9_A11Y_CRITICAL_SERIOUS: accessibility scan required (tier l3 / --require-axe) but axe_scanned is not true"
            )
    if axe_violations:
        for v in axe_violations:
            impact = str(v.get("impact") or "").lower() if isinstance(v, dict) else "serious"
            desc = format_item(v)
            if impact in ("critical", "serious"):
                failures.append(f"R9_A11Y_CRITICAL_SERIOUS [{impact}]: {desc}")
            else:
                warnings.append(f"R9_A11Y_CRITICAL_SERIOUS [{impact or 'minor'}]: {desc}")

    exit_code = 1 if failures else 0
    status = "fail" if failures else "pass"
    payload = build_payload(
        status=status,
        exit_code=exit_code,
        mode=mode,
        tier=tier,
        reports=reports,
        telemetry_counts=(len(set(visited_urls)), len(set(reloaded_urls))),
        req_coverage=req_coverage,
        allow_rules=allow_rules,
        failures=failures,
        warnings=warnings,
    )
    return exit_code, payload


def main(argv: list[str] | None = None) -> int:
    raw_argv = sys.argv[1:] if argv is None else argv
    want_json = "--json" in raw_argv
    try:
        exit_code, payload = run(raw_argv)
    except InputContractError as exc:
        mode = "unknown"
        tier = "unknown"
        if "--mode" in raw_argv:
            idx = raw_argv.index("--mode")
            if idx + 1 < len(raw_argv):
                mode = raw_argv[idx + 1]
        payload = build_payload(
            status="error",
            exit_code=2,
            mode=mode,
            tier=tier,
            reports=[],
            telemetry_counts=(0, 0),
            req_coverage={},
            allow_rules=[],
            failures=[str(exc)],
            warnings=[],
        )
        exit_code = 2
    except Exception as exc:  # defensive fallback: never emit raw traceback
        payload = build_payload(
            status="error",
            exit_code=2,
            mode="unknown",
            tier="unknown",
            reports=[],
            telemetry_counts=(0, 0),
            req_coverage={},
            allow_rules=[],
            failures=[f"R1_INPUT_INTEGRITY: unexpected error ({type(exc).__name__}: {exc})"],
            warnings=[],
        )
        exit_code = 2

    if want_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(render_human(payload))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
