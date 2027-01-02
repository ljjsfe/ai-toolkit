#!/usr/bin/env python3
"""Static and live-URL launch preflight checker for GEO/AEO, SEO, JSON-LD, iOS PrivacyInfo, and RFC 8058 email.

Zero external dependencies (Python stdlib only). Exits 0 on pass, 1 on any failure.
"""
from __future__ import annotations

import argparse
from email.parser import Parser
import html
from html.parser import HTMLParser
import http.client
import ipaddress
import json
from pathlib import Path
import plistlib
import re
import socket
import sys
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

AI_SEARCH_BOTS = ("OAI-SearchBot", "Claude-SearchBot", "PerplexityBot")
AI_TRAINING_BOTS = ("GPTBot", "ClaudeBot", "CCBot")
REQUIRED_PRIVACY_KEYS = (
    "NSPrivacyTracking",
    "NSPrivacyCollectedDataTypes",
    "NSPrivacyAccessedAPITypes",
)
UNSUB_URI_RE = re.compile(r"<([^>\s]+)>")
SKIP_VISIBLE_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
HEAD_ONLY_TAGS = frozenset({"html", "head", "title", "base", "link", "meta", "style", "script", "noscript", "template"})
IGNORED_DIRS = frozenset({"node_modules", ".git", "Pods", ".venv", "venv"})
CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")
DEFAULT_TIMEOUT = 10.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 5
USER_AGENT = "ai-toolkit-launch-audit/1.1"


def parse_robots_rules(text: str) -> dict[str, list[tuple[str, str]]]:
    """Return mapping lower(user-agent) -> list of (directive, path)."""
    groups: dict[str, list[tuple[str, str]]] = {}
    current_agents: list[str] = []
    seen_rule = False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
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


def parse_robots_sitemaps(text: str) -> list[str]:
    """Return Sitemap directive URLs declared in robots.txt."""
    sitemaps: list[str] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, val = (p.strip() for p in line.split(":", 1))
        if key.lower() == "sitemap" and val:
            sitemaps.append(val)
    return sitemaps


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


def _has_noindex_directive(value: str) -> bool:
    """Return True if a robots meta content or X-Robots-Tag value contains `noindex` or `none`."""
    for raw_tok in re.split(r"[\s,;]+", value.strip().lower()):
        if not raw_tok:
            continue
        directive = raw_tok.rsplit(":", 1)[-1]
        if directive in ("noindex", "none"):
            return True
    return False


def check_robots_text(
    label: str,
    text: str,
    failures: list[str],
    warnings: list[str],
    checks: list[str],
    check_name: str,
) -> dict[str, Any]:
    groups = parse_robots_rules(text)
    wildcard_rules = groups.get("*", [])
    search_status: dict[str, str] = {}
    for bot in AI_SEARCH_BOTS:
        bot_rules = groups.get(bot.lower())
        effective = bot_rules if bot_rules is not None else wildcard_rules
        if _is_root_disallowed(effective):
            failures.append(f"{label}: AI search crawler {bot} is blocked by Disallow rule")
            search_status[bot] = "blocked"
        elif bot_rules is None:
            warnings.append(f"{label}: {bot} has no explicit Allow rule (relying on wildcard *)")
            search_status[bot] = "wildcard-allow"
        else:
            search_status[bot] = "allowed"

    training_status: dict[str, str] = {}
    for bot in AI_TRAINING_BOTS:
        bot_rules = groups.get(bot.lower())
        effective = bot_rules if bot_rules is not None else wildcard_rules
        if _is_root_disallowed(effective):
            training_status[bot] = "blocked"
        elif bot_rules is None:
            training_status[bot] = "wildcard-allow"
        else:
            training_status[bot] = "allowed"

    checks.append(check_name)
    return {
        "search_bots": search_status,
        "training_bots": training_status,
        "sitemaps": parse_robots_sitemaps(text),
    }


def check_robots(path: Path, failures: list[str], warnings: list[str], checks: list[str]) -> None:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    check_robots_text(str(path), text, failures, warnings, checks, f"robots:{path.name}")


class _PageParser(HTMLParser):
    """Unified HTML parser for static and live GEO/SEO signals, robots meta, JSON-LD, and SSR text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_head = False
        self.in_title = False
        self.title_parts: list[str] = []
        self.meta_description: str | None = None
        self.meta_robots: list[str] = []
        self.og: dict[str, str] = {}
        self.canonicals: list[str] = []
        self.has_script = False
        self.in_jsonld = False
        self._current_jsonld: list[str] = []
        self.jsonld_blocks: list[str] = []
        self.skip_stack: list[str] = []
        self.visible_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "head":
            self.in_head = True
        elif t == "body" or (self.in_head and t not in HEAD_ONLY_TAGS):
            self.in_head = False

        if t == "title" and not self.skip_stack and not self.title_parts:
            self.in_title = True
        elif t == "meta":
            name = attr_map.get("name", "").strip().lower()
            prop = attr_map.get("property", "").strip().lower()
            content = attr_map.get("content", "").strip()
            if name == "description" and content and self.meta_description is None:
                self.meta_description = content
            if name in ("robots", "googlebot") and content:
                self.meta_robots.append(content)
            if prop.startswith("og:") and content and prop not in self.og:
                self.og[prop] = content
        elif t == "link":
            rels = {r.strip().lower() for r in attr_map.get("rel", "").split() if r.strip()}
            if "canonical" in rels:
                self.canonicals.append(attr_map.get("href", "").strip())
        elif t == "script":
            self.has_script = True
            stype = attr_map.get("type", "").split(";", 1)[0].strip().lower()
            if stype == "application/ld+json":
                self.in_jsonld = True
                self._current_jsonld = []

        if t in SKIP_VISIBLE_TAGS:
            self.skip_stack.append(t)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "head":
            self.in_head = False
        elif t == "title":
            self.in_title = False
        elif t == "script" and self.in_jsonld:
            self.jsonld_blocks.append("".join(self._current_jsonld))
            self._current_jsonld = []
            self.in_jsonld = False
        if t in SKIP_VISIBLE_TAGS and t in self.skip_stack:
            for idx in range(len(self.skip_stack) - 1, -1, -1):
                if self.skip_stack[idx] == t:
                    del self.skip_stack[idx:]
                    break

    def handle_data(self, data: str) -> None:
        if self.in_jsonld:
            self._current_jsonld.append(data)
        elif self.in_title:
            self.title_parts.append(data)
        elif not self.in_head and not self.skip_stack:
            stripped = " ".join(data.split())
            if stripped:
                self.visible_chunks.append(stripped)

    @property
    def title(self) -> str:
        return " ".join("".join(self.title_parts).split())

    @property
    def visible_text(self) -> str:
        return " ".join(self.visible_chunks)


def _parse_html(text: str) -> _PageParser:
    parser = _PageParser()
    parser.feed(text)
    parser.close()
    return parser


def _extract_types(raw_type: Any) -> list[str]:
    if isinstance(raw_type, str) and raw_type.strip():
        return [raw_type.strip()]
    if isinstance(raw_type, list):
        return [str(t).strip() for t in raw_type if isinstance(t, str) and t.strip()]
    return []


def _audit_parsed_html_schema(
    label: str,
    parser: _PageParser,
    failures: list[str],
    warnings: list[str],
    checks: list[str],
    check_name: str,
) -> list[str]:
    for content in parser.meta_robots:
        if _has_noindex_directive(content):
            failures.append(f'{label}: page contains <meta name="robots" content="{content}"> blocking indexing')
            break

    blocks = parser.jsonld_blocks
    if not blocks:
        warnings.append(f"{label}: no application/ld+json structured Schema block found")
        checks.append(check_name)
        return []

    valid_types: list[str] = []
    warned_faq = False
    for idx, block in enumerate(blocks, 1):
        try:
            obj = json.loads(block.strip())
        except json.JSONDecodeError as exc:
            failures.append(f"{label}: invalid JSON-LD block #{idx} ({exc.msg})")
            continue
        items = obj if isinstance(obj, list) else (obj.get("@graph", [obj]) if isinstance(obj, dict) else [])
        for item in items:
            if isinstance(item, dict):
                types = _extract_types(item.get("@type"))
                valid_types.extend(types)
                if not warned_faq and any(t.lower() == "faqpage" for t in types):
                    warnings.append(
                        f"{label}: JSON-LD uses FAQPage (Google retired FAQ rich results in May 2026; schema type remains valid, keep visible Q&A in HTML)"
                    )
                    warned_faq = True
                if "@context" not in item and not (isinstance(obj, dict) and "@context" in obj):
                    warnings.append(f"{label}: JSON-LD block #{idx} missing @context")
    if not valid_types and not any(label in f and "JSON-LD" in f for f in failures):
        warnings.append(f"{label}: JSON-LD blocks lack @type")
    checks.append(check_name)
    return valid_types


def check_html_schema(path: Path, failures: list[str], warnings: list[str], checks: list[str]) -> None:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    parser = _parse_html(text)
    _audit_parsed_html_schema(str(path), parser, failures, warnings, checks, f"html:{path.name}")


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


def _unwrap_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def _is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip_obj = _unwrap_ip(ip_obj)
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in CGNAT_NET:
        return True
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _blocked_ip_message(host: str, ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address, *, literal: bool) -> str:
    unwrapped = _unwrap_ip(ip_obj)
    hint = ""
    if isinstance(unwrapped, ipaddress.IPv4Address) and unwrapped in BENCHMARK_NET:
        hint = " (fake-IP proxy detected? pass --allow-private if intentional)"
    if literal:
        return f"SSRF guard blocked non-public IP {ip_obj}{hint}"
    return f"SSRF guard blocked {host!r} resolving to non-public IP {ip_obj}{hint}"


def validate_live_url(url: str, *, allow_private: bool = False) -> urllib.parse.SplitResult:
    """Validate URL scheme and guard against SSRF to loopback/private/CGNAT/link-local addresses."""
    if not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("URL contains whitespace or control characters")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"unsupported URL scheme {parsed.scheme!r} (only http/https allowed)")
    host = parsed.hostname
    if not host:
        raise ValueError("URL is missing a hostname")
    if parsed.username or parsed.password:
        raise ValueError("URLs with embedded credentials are not allowed")
    if allow_private:
        return parsed

    hlow = host.lower().rstrip(".")
    if hlow in ("localhost", "localhost.localdomain") or hlow.endswith(".localhost"):
        raise ValueError(f"SSRF guard blocked loopback hostname {host!r}")

    try:
        literal_ip = ipaddress.ip_address(hlow)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_blocked_ip(literal_ip):
            raise ValueError(_blocked_ip_message(host, literal_ip, literal=True))
        return parsed

    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"DNS lookup failed for {host!r}: {exc}") from exc
    if not infos:
        raise ValueError(f"DNS lookup returned no addresses for {host!r}")
    for info in infos:
        addr_str = info[4][0]
        ip_obj = ipaddress.ip_address(addr_str)
        if _is_blocked_ip(ip_obj):
            raise ValueError(_blocked_ip_message(host, ip_obj, literal=False))
    return parsed


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302

    def __init__(self, *, allow_private: bool) -> None:
        super().__init__()
        self.allow_private = allow_private
        self.redirects = 0

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        self.redirects += 1
        if self.redirects > MAX_REDIRECTS:
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                f"exceeded max redirects ({MAX_REDIRECTS})",
                headers,
                fp,
            )
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        validate_live_url(resolved, allow_private=self.allow_private)
        # Python 3.9/3.10 HTTPRedirectHandler.redirect_request rejects 308; map to 307 (method-preserving)
        super_code = 307 if code == 308 else code
        return super().redirect_request(req, fp, super_code, msg, headers, resolved)


def _is_local_or_private_host(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        return True
    try:
        return _is_blocked_ip(ipaddress.ip_address(host))
    except ValueError:
        return False


def _collect_headers(msg: Any) -> dict[str, str]:
    grouped: dict[str, list[str]] = {}
    if msg is not None:
        for k, v in msg.items():
            grouped.setdefault(k.lower(), []).append(v)
    return {k: ", ".join(vals) for k, vals in grouped.items()}


def _decode_bytes(raw: bytes, charset: str | None) -> str:
    try:
        return raw.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _fetch_url(
    url: str,
    *,
    timeout: float,
    allow_private: bool,
) -> tuple[int, str, dict[str, str], str, bool]:
    validate_live_url(url, allow_private=allow_private)
    handlers: list[Any] = [_SafeRedirectHandler(allow_private=allow_private)]
    if allow_private and _is_local_or_private_host(url):
        handlers.insert(0, urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xml,text/plain;q=0.9,*/*;q=0.8",
        },
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            truncated = len(raw) > MAX_RESPONSE_BYTES
            if truncated:
                raw = raw[:MAX_RESPONSE_BYTES]
            charset = resp.headers.get_content_charset("utf-8")
            headers = _collect_headers(resp.headers)
            return resp.getcode() or 200, resp.geturl() or url, headers, _decode_bytes(raw, charset), truncated
    except urllib.error.HTTPError as exc:
        raw = exc.read(MAX_RESPONSE_BYTES + 1) if exc.fp is not None else b""
        truncated = len(raw) > MAX_RESPONSE_BYTES
        if truncated:
            raw = raw[:MAX_RESPONSE_BYTES]
        headers = _collect_headers(exc.headers)
        charset = exc.headers.get_content_charset("utf-8") if exc.headers else "utf-8"
        exc.close()
        return exc.code, exc.geturl() or url, headers, _decode_bytes(raw, charset), truncated


def _looks_like_html_response(headers: dict[str, str], body: str) -> bool:
    ctype = headers.get("content-type", "").lower()
    if "text/html" in ctype or "application/xhtml" in ctype:
        return True
    head = body.lstrip()[:64].lower()
    return head.startswith("<!doctype html") or head.startswith("<html")


FETCH_ERRORS = (ValueError, urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError)


def check_live_url(
    url: str,
    *,
    timeout: float,
    allow_private: bool,
    checked_origins: dict[str, dict[str, Any]],
    failures: list[str],
    warnings: list[str],
    checks: list[str],
    fetcher: Any = None,
) -> dict[str, Any]:
    fetch = fetcher or _fetch_url
    detail: dict[str, Any] = {
        "url": url,
        "final_url": url,
        "http_status": None,
        "title": "",
        "meta_description": "",
        "canonical": "",
        "og": {},
        "ssr_visible_chars": 0,
        "jsonld_types": [],
        "robots": None,
        "sitemap": "not-checked",
    }
    try:
        status, final_url, headers, body, truncated = fetch(
            url, timeout=timeout, allow_private=allow_private
        )
    except FETCH_ERRORS as exc:
        failures.append(f"{url}: fetch failed ({exc})")
        checks.append(f"url:{url}")
        return detail

    detail["http_status"] = status
    detail["final_url"] = final_url
    if truncated:
        warnings.append(f"{url}: response body exceeded {MAX_RESPONSE_BYTES} bytes and was truncated")

    if status < 200 or status >= 300:
        failures.append(f"{url}: returned HTTP {status} (expected 2xx)")
        checks.append(f"url:{url}")
        return detail

    x_robots = headers.get("x-robots-tag", "")
    if x_robots and _has_noindex_directive(x_robots):
        failures.append(f"{url}: HTTP X-Robots-Tag header contains noindex/none ({x_robots})")

    parser = _parse_html(body)
    detail["title"] = parser.title
    detail["meta_description"] = parser.meta_description or ""
    detail["og"] = parser.og
    detail["canonical"] = parser.canonicals[0] if parser.canonicals else ""
    visible_len = len(parser.visible_text)
    detail["ssr_visible_chars"] = visible_len

    if not parser.title:
        failures.append(f"{url}: missing or empty <title> element")
    if not parser.meta_description:
        warnings.append(f'{url}: missing <meta name="description">')

    if not parser.canonicals:
        warnings.append(f'{url}: missing <link rel="canonical">')
    else:
        if len(parser.canonicals) > 1:
            warnings.append(f"{url}: multiple canonical link tags ({len(parser.canonicals)})")
        if not parser.canonicals[0]:
            warnings.append(f"{url}: canonical link tag has empty href")
        else:
            canon_host = urllib.parse.urlsplit(urllib.parse.urljoin(final_url, parser.canonicals[0])).hostname
            page_host = urllib.parse.urlsplit(final_url).hostname
            if canon_host and page_host and canon_host.lower() != page_host.lower():
                warnings.append(f"{url}: canonical host ({canon_host}) differs from page host ({page_host})")

    missing_og = [k for k in ("og:title", "og:description", "og:image") if k not in parser.og]
    if missing_og:
        warnings.append(f"{url}: missing Open Graph tags: {', '.join(missing_og)}")

    if visible_len == 0 and parser.has_script:
        failures.append(f"{url}: empty SSR body with <script> tags (client-only JS shell hides content from crawlers)")
    elif visible_len < 80:
        warnings.append(f"{url}: thin SSR visible text ({visible_len} chars; render key facts in server HTML)")

    detail["jsonld_types"] = _audit_parsed_html_schema(url, parser, failures, warnings, checks, f"url:{url}")

    # Origin-level robots.txt & sitemap.xml (once per origin)
    final_parsed = urllib.parse.urlsplit(final_url)
    origin = f"{final_parsed.scheme}://{final_parsed.netloc}"
    if origin not in checked_origins:
        origin_info: dict[str, Any] = {"robots": None, "sitemap": "missing"}
        robots_url = f"{origin}/robots.txt"
        sitemaps_to_try: list[str] = []
        try:
            r_status, _, r_headers, r_body, _ = fetch(
                robots_url, timeout=timeout, allow_private=allow_private
            )
            if 200 <= r_status < 300:
                if _looks_like_html_response(r_headers, r_body):
                    warnings.append(f"{robots_url}: returned HTML instead of plain-text robots.txt (SPA fallback?)")
                    checks.append(f"robots:{origin}")
                else:
                    origin_info["robots"] = check_robots_text(
                        robots_url, r_body, failures, warnings, checks, f"robots:{origin}"
                    )
                    sitemaps_to_try.extend(origin_info["robots"]["sitemaps"])
            elif r_status == 404:
                warnings.append(f"{robots_url}: returned HTTP 404 (no robots.txt found)")
                checks.append(f"robots:{origin}")
            else:
                warnings.append(f"{robots_url}: returned HTTP {r_status} (could not verify crawler access)")
                checks.append(f"robots:{origin}")
        except FETCH_ERRORS as exc:
            warnings.append(f"{robots_url}: fetch failed ({exc})")
            checks.append(f"robots:{origin}")

        if not sitemaps_to_try:
            sitemaps_to_try.append(f"{origin}/sitemap.xml")

        sitemap_target = urllib.parse.urljoin(f"{origin}/", sitemaps_to_try[0])
        try:
            s_status, _, _, s_body, _ = fetch(
                sitemap_target, timeout=timeout, allow_private=allow_private
            )
            if 200 <= s_status < 300 and ("<urlset" in s_body.lower() or "<sitemapindex" in s_body.lower()):
                origin_info["sitemap"] = f"ok ({sitemap_target})"
            else:
                warnings.append(f"{sitemap_target}: HTTP {s_status} or missing <urlset>/<sitemapindex> XML")
                origin_info["sitemap"] = f"invalid (HTTP {s_status})"
        except FETCH_ERRORS as exc:
            warnings.append(f"{sitemap_target}: sitemap fetch failed ({exc})")
            origin_info["sitemap"] = f"error ({exc})"
        checks.append(f"sitemap:{origin}")
        checked_origins[origin] = origin_info

    detail["robots"] = checked_origins[origin]["robots"]
    detail["sitemap"] = checked_origins[origin]["sitemap"]
    return detail


def render_html_report(report: dict[str, Any]) -> str:
    """Render a self-contained offline HTML report (all dynamic strings escaped)."""
    e = lambda v: html.escape(str(v), quote=True)
    status = str(report.get("status", "unknown")).upper()
    badge_cls = "pass" if status == "PASS" else "fail"
    failures = report.get("failures", [])
    warnings = report.get("warnings", [])
    checks = report.get("checks", [])
    urls = report.get("urls", [])

    def _li(items: list[str], empty_msg: str) -> str:
        if not items:
            return f"<p class='muted'>{e(empty_msg)}</p>"
        return "<ul>" + "".join(f"<li><code>{e(item)}</code></li>" for item in items) + "</ul>"

    url_section = ""
    if urls:
        rows = []
        for u in urls:
            robots_info = u.get("robots") or {}
            search_bots = robots_info.get("search_bots", {})
            train_bots = robots_info.get("training_bots", {})
            search_txt = ", ".join(f"{k}:{v}" for k, v in search_bots.items()) or "none"
            train_txt = ", ".join(f"{k}:{v}" for k, v in train_bots.items()) or "none"
            og_keys = ", ".join(sorted((u.get("og") or {}).keys())) or "none"
            jtypes = ", ".join(u.get("jsonld_types") or []) or "none"
            rows.append(
                "<tr>"
                f"<td><code>{e(u.get('final_url') or u.get('url'))}</code></td>"
                f"<td>{e(u.get('http_status'))}</td>"
                f"<td>{e(u.get('title') or '(missing)')}</td>"
                f"<td>{e(u.get('ssr_visible_chars', 0))}</td>"
                f"<td><code>{e(jtypes)}</code></td>"
                f"<td><code>{e(og_keys)}</code></td>"
                f"<td><code>{e(search_txt)}</code></td>"
                f"<td><code>{e(train_txt)}</code></td>"
                f"<td>{e(u.get('sitemap', ''))}</td>"
                "</tr>"
            )
        url_section = (
            "<section><h2>Live URL Summary</h2><div class='table-wrap'><table>"
            "<thead><tr><th>URL</th><th>HTTP</th><th>Title</th><th>SSR Chars</th>"
            "<th>JSON-LD</th><th>OG Tags</th><th>AI Search Bots</th>"
            "<th>AI Training Bots</th><th>Sitemap</th></tr></thead>"
            "<tbody>" + "".join(rows) + "</tbody></table></div></section>"
        )

    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>Launch Audit Report — {e(status)}</title>"
        "<style>"
        "body{font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;margin:0;padding:24px;"
        "background:#0f172a;color:#e2e8f0;line-height:1.5}"
        "main{max-width:1100px;margin:0 auto}"
        "header{display:flex;align-items:center;justify-content:space-between;gap:16px;margin-bottom:20px}"
        "h1{margin:0;font-size:1.5rem}h2{font-size:1.1rem;margin:0 0 10px;color:#93c5fd}"
        ".badge{padding:6px 14px;border-radius:999px;font-weight:700;font-size:.9rem}"
        ".pass{background:#14532d;color:#86efac}.fail{background:#7f1d1d;color:#fca5a5}"
        ".cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:20px}"
        ".card{background:#1e293b;border:1px solid #334155;border-radius:10px;padding:14px}"
        ".card .k{font-size:.8rem;color:#94a3b8;text-transform:uppercase}.card .v{font-size:1.5rem;font-weight:700}"
        "section{background:#1e293b;border:1px solid #334155;border-radius:10px;padding:16px;margin-bottom:16px}"
        "ul{margin:0;padding-left:20px}li{margin:4px 0}code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.86rem}"
        ".fail-box{border-color:#991b1b}.warn-box{border-color:#92400e}.muted{color:#94a3b8;margin:0}"
        ".table-wrap{overflow-x:auto}table{width:100%;border-collapse:collapse;font-size:.86rem}"
        "th,td{border:1px solid #334155;padding:8px 10px;text-align:left;vertical-align:top}"
        "th{background:#0f172a;color:#cbd5e1}"
        "</style></head><body><main>"
        f"<header><h1>Launch Preflight Audit Report</h1><span class='badge {badge_cls}'>{e(status)}</span></header>"
        "<div class='cards'>"
        f"<div class='card'><div class='k'>Checks</div><div class='v'>{len(checks)}</div></div>"
        f"<div class='card'><div class='k'>Failures</div><div class='v'>{len(failures)}</div></div>"
        f"<div class='card'><div class='k'>Warnings</div><div class='v'>{len(warnings)}</div></div>"
        f"<div class='card'><div class='k'>Live URLs</div><div class='v'>{len(urls)}</div></div>"
        "</div>"
        f"<section class='fail-box'><h2>Failures ({len(failures)})</h2>{_li(failures, 'None — all hard gates passed.')}</section>"
        f"<section class='warn-box'><h2>Warnings ({len(warnings)})</h2>{_li(warnings, 'None.')}</section>"
        f"{url_section}"
        f"<section><h2>Checks Executed ({len(checks)})</h2>{_li(checks, 'None.')}</section>"
        "</main></body></html>\n"
    )


def _not_ignored(p: Path) -> bool:
    return not any(part in IGNORED_DIRS for part in p.parts)


def discover_in_dir(root: Path) -> tuple[list[Path], list[Path], list[Path], list[Path]]:
    robots = sorted(p for p in root.rglob("robots.txt") if _not_ignored(p))
    htmls = sorted(p for p in root.rglob("*.html") if _not_ignored(p))
    privacies = sorted(p for p in root.rglob("PrivacyInfo.xcprivacy") if _not_ignored(p))
    emails = sorted(p for p in root.rglob("*.eml") if _not_ignored(p))
    return robots, htmls, privacies, emails


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Static and live-URL launch preflight audit (GEO/SEO, robots, sitemap, JSON-LD, iOS PrivacyInfo, RFC 8058)"
    )
    ap.add_argument("--dir", type=Path, help="Auto-discover robots.txt, *.html, PrivacyInfo.xcprivacy, and *.eml")
    ap.add_argument("--robots", type=Path, action="append", default=[])
    ap.add_argument("--html", type=Path, action="append", default=[], help="Local HTML file(s) to audit")
    ap.add_argument("--privacy", type=Path, action="append", default=[])
    ap.add_argument("--email", type=Path, action="append", default=[])
    ap.add_argument("--url", action="append", default=[], help="Live http(s) URL(s) to audit for GEO/SEO")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="HTTP timeout in seconds for --url (default: 10)")
    ap.add_argument(
        "--allow-private",
        action="store_true",
        help="Allow loopback/private IPs for --url (local preview/testing only; off by default)",
    )
    ap.add_argument("--report-html", type=Path, help="Write a self-contained visual HTML audit report to this path")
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
    url_details: list[dict[str, Any]] = []
    checked_origins: dict[str, dict[str, Any]] = {}

    for p in robots:
        check_robots(p, failures, warnings, checks)
    for p in htmls:
        check_html_schema(p, failures, warnings, checks)
    for p in privacies:
        check_privacy_manifest(p, failures, warnings, checks)
    for p in emails:
        check_email_rfc8058(p, failures, warnings, checks)
    for u in args.url:
        url_details.append(
            check_live_url(
                u,
                timeout=args.timeout,
                allow_private=args.allow_private,
                checked_origins=checked_origins,
                failures=failures,
                warnings=warnings,
                checks=checks,
            )
        )

    if not checks:
        failures.append("No target files or URLs found (use --dir, --url, --robots, --html, --privacy, or --email)")

    status = "fail" if failures else "pass"
    report: dict[str, Any] = {
        "status": status,
        "checks": checks,
        "failures": failures,
        "warnings": warnings,
    }
    if url_details:
        report["urls"] = url_details

    if args.report_html:
        args.report_html.parent.mkdir(parents=True, exist_ok=True)
        args.report_html.write_text(render_html_report(report), encoding="utf-8")

    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(f"launch_audit: {status.upper()} ({len(checks)} checked, {len(failures)} failures, {len(warnings)} warnings)")
        for f in failures:
            print(f"  FAIL: {f}")
        for w in warnings:
            print(f"  WARN: {w}")
        if args.report_html:
            print(f"  REPORT: {args.report_html}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
