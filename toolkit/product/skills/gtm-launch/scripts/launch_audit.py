#!/usr/bin/env python3
"""Static launch preflight checker for GEO/AEO robots.txt, JSON-LD Schema, iOS PrivacyInfo, and RFC 8058 email headers.

Zero external dependencies (Python stdlib only). Exits 0 on pass, 1 on any failure.
"""
from __future__ import annotations

import argparse
from email.parser import Parser
import json
import plistlib
import re
import sys
from pathlib import Path

AI_SEARCH_BOTS = ("OAI-SearchBot", "Claude-SearchBot", "PerplexityBot")
REQUIRED_PRIVACY_KEYS = (
    "NSPrivacyTracking",
    "NSPrivacyCollectedDataTypes",
    "NSPrivacyAccessedAPITypes",
)
JSONLD_RE = re.compile(
    r'<script\b[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.I | re.S,
)
META_NOINDEX_RE = re.compile(
    r'<meta\b[^>]*\bname=["\']robots["\'][^>]*\bcontent=["\'][^"\']*\bnoindex\b'
    r'|<meta\b[^>]*\bcontent=["\'][^"\']*\bnoindex\b[^"\']*["\'][^>]*\bname=["\']robots["\']',
    re.I,
)
UNSUB_URI_RE = re.compile(r"<([^>\s]+)>")


def parse_robots_rules(text: str) -> dict[str, list[tuple[str, str]]]:
    """Return mapping lower(user-agent) -> list of (directive, path)."""
    groups: dict[str, list[tuple[str, str]]] = {}
    current_agents: list[str] = []
    seen_rule = False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if ":" not in line:
            continue
        key, val = (p.strip() for p in line.split(":", 1))
        klow = key.lower()
        if klow == "user-agent":
            if seen_rule:
                current_agents = []
                seen_rule = False
            agent = val.lower()
            current_agents.append(agent)
            groups.setdefault(agent, [])
        elif klow in ("allow", "disallow") and current_agents:
            seen_rule = True
            for agent in current_agents:
                groups.setdefault(agent, []).append((klow, val))
    return groups


def _is_root_disallowed(rules: list[tuple[str, str]]) -> bool:
    """RFC 9309 §2.2.2 longest-path-match for root `/` (handles Disallow: /, /*, * vs Allow: /)."""
    best_allow = 0
    best_disallow = 0
    for directive, path in rules:
        if path in ("/", "/*", "*"):
            length = len(path)
            if directive == "allow":
                best_allow = max(best_allow, length)
            elif directive == "disallow":
                best_disallow = max(best_disallow, length)
    return best_disallow > 0 and best_disallow > best_allow


def check_robots(path: Path, failures: list[str], warnings: list[str], checks: list[str]) -> None:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    groups = parse_robots_rules(text)
    wildcard_rules = groups.get("*", [])
    for bot in AI_SEARCH_BOTS:
        bot_rules = groups.get(bot.lower())
        effective = bot_rules if bot_rules is not None else wildcard_rules
        if _is_root_disallowed(effective):
            failures.append(f"{path}: AI search crawler {bot} is blocked by Disallow rule")
        elif bot_rules is None:
            warnings.append(f"{path}: {bot} has no explicit Allow rule (relying on wildcard *)")
    checks.append(f"robots:{path.name}")


def check_html_schema(path: Path, failures: list[str], warnings: list[str], checks: list[str]) -> None:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    if META_NOINDEX_RE.search(text):
        failures.append(f"{path}: page contains <meta name=\"robots\" content=\"...noindex...\"> blocking indexing")
    blocks = JSONLD_RE.findall(text)
    if not blocks:
        warnings.append(f"{path}: no application/ld+json structured Schema block found")
        checks.append(f"html:{path.name}")
        return
    valid_types: list[str] = []
    for idx, block in enumerate(blocks, 1):
        try:
            obj = json.loads(block.strip())
        except json.JSONDecodeError as exc:
            failures.append(f"{path}: invalid JSON-LD block #{idx} ({exc.msg})")
            continue
        items = obj if isinstance(obj, list) else (obj.get("@graph", [obj]) if isinstance(obj, dict) else [])
        for item in items:
            if isinstance(item, dict):
                t = item.get("@type")
                if t:
                    valid_types.append(str(t))
                if "@context" not in item and not (isinstance(obj, dict) and "@context" in obj):
                    warnings.append(f"{path}: JSON-LD block #{idx} missing @context")
    if not valid_types and not any("JSON-LD" in f for f in failures):
        warnings.append(f"{path}: JSON-LD blocks lack @type")
    checks.append(f"html:{path.name}")


def check_privacy_manifest(path: Path, failures: list[str], warnings: list[str], checks: list[str]) -> None:
    try:
        data = plistlib.loads(path.read_bytes())
    except Exception as exc:  # noqa: BLE001
        failures.append(f"{path}: invalid plist XML ({exc})")
        checks.append(f"privacy:{path.name}")
        return
    if not isinstance(data, dict):
        failures.append(f"{path}: root plist element must be a dict")
        checks.append(f"privacy:{path.name}")
        return
    for key in REQUIRED_PRIVACY_KEYS:
        if key not in data:
            failures.append(f"{path}: PrivacyInfo.xcprivacy missing required key {key}")
    accessed = data.get("NSPrivacyAccessedAPITypes")
    if isinstance(accessed, list):
        for i, entry in enumerate(accessed):
            if not isinstance(entry, dict) or not entry.get("NSPrivacyAccessedAPIType") or not entry.get("NSPrivacyAccessedAPITypeReasons"):
                failures.append(f"{path}: NSPrivacyAccessedAPITypes[{i}] missing type or reasons")
    checks.append(f"privacy:{path.name}")


def check_email_rfc8058(path: Path, failures: list[str], warnings: list[str], checks: list[str]) -> None:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    msg = Parser().parsestr(text, headersonly=True)
    unsub = " ".join((msg.get("List-Unsubscribe") or "").split())
    unsub_post = " ".join((msg.get("List-Unsubscribe-Post") or "").split())
    uris = UNSUB_URI_RE.findall(unsub)
    if not unsub:
        failures.append(f"{path}: missing List-Unsubscribe header (RFC 8058)")
    elif not any(u.lower().startswith("https://") for u in uris):
        failures.append(f"{path}: List-Unsubscribe must include an angle-bracketed <https://...> URI for RFC 8058 one-click")
    if unsub_post.lower() != "list-unsubscribe=one-click":
        failures.append(f"{path}: missing or invalid List-Unsubscribe-Post: List-Unsubscribe=One-Click header")
    checks.append(f"email:{path.name}")


def discover_in_dir(root: Path) -> tuple[list[Path], list[Path], list[Path], list[Path]]:
    robots = sorted(root.rglob("robots.txt"))
    htmls = sorted(p for p in root.rglob("index.html") if "node_modules" not in p.parts)
    privacies = sorted(root.rglob("PrivacyInfo.xcprivacy"))
    emails = sorted(root.rglob("*.eml"))
    return robots, htmls, privacies, emails


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Static launch preflight audit (GEO robots, JSON-LD, iOS PrivacyInfo, RFC 8058)")
    ap.add_argument("--dir", type=Path, help="Auto-discover robots.txt, index.html, PrivacyInfo.xcprivacy, and *.eml")
    ap.add_argument("--robots", type=Path, action="append", default=[])
    ap.add_argument("--html", type=Path, action="append", default=[])
    ap.add_argument("--privacy", type=Path, action="append", default=[])
    ap.add_argument("--email", type=Path, action="append", default=[])
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)

    robots, htmls, privacies, emails = list(args.robots), list(args.html), list(args.privacy), list(args.email)
    if args.dir:
        d_rob, d_html, d_priv, d_eml = discover_in_dir(args.dir)
        robots.extend(d_rob)
        htmls.extend(d_html)
        privacies.extend(d_priv)
        emails.extend(d_eml)

    failures: list[str] = []
    warnings: list[str] = []
    checks: list[str] = []

    for p in robots:
        check_robots(p, failures, warnings, checks)
    for p in htmls:
        check_html_schema(p, failures, warnings, checks)
    for p in privacies:
        check_privacy_manifest(p, failures, warnings, checks)
    for p in emails:
        check_email_rfc8058(p, failures, warnings, checks)

    if not checks:
        failures.append("No target files found or provided (use --dir, --robots, --html, --privacy, or --email)")

    status = "fail" if failures else "pass"
    report = {
        "status": status,
        "checks": checks,
        "failures": failures,
        "warnings": warnings,
    }
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(f"launch_audit: {status.upper()} ({len(checks)} checked, {len(failures)} failures, {len(warnings)} warnings)")
        for f in failures:
            print(f"  FAIL: {f}")
        for w in warnings:
            print(f"  WARN: {w}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
