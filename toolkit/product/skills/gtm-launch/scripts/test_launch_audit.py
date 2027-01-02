#!/usr/bin/env python3
"""Tests for launch_audit.py (static + live URL GEO/SEO, SSRF/308/charset/HTMLParser, HTML report, PrivacyInfo, RFC 8058)."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import http.client
import importlib.util
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
from typing import Any
import unittest

SCRIPT = Path(__file__).resolve().parent / "launch_audit.py"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("launch_audit_mod", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _loopback_tcp_allowed(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0):
            return True
    except PermissionError:
        return False
    except OSError:
        return False


def run_audit(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


GOOD_ROBOTS = """\
User-agent: *
Allow: /

User-agent: OAI-SearchBot
Allow: /

User-agent: Claude-SearchBot
Allow: /

User-agent: PerplexityBot
Allow: /

User-agent: GPTBot
Disallow: /
"""

BAD_ROBOTS_BLOCKS_SEARCH = """\
User-agent: *
Allow: /

User-agent: OAI-SearchBot
Disallow: /

User-agent: PerplexityBot
Disallow: /
"""

GOOD_HTML = """\
<!doctype html>
<html>
<head>
  <title>Acme Tool</title>
  <script type="application/ld+json">
  {
    "@context": "https://schema.org",
    "@type": "SoftwareApplication",
    "name": "Acme Tool",
    "applicationCategory": "DeveloperApplication",
    "offers": {"@type": "Offer", "price": "29", "priceCurrency": "USD"}
  }
  </script>
</head>
<body><h1>Acme Tool</h1></body>
</html>
"""

BAD_HTML_BROKEN_JSONLD = """\
<!doctype html>
<html><head>
  <script type="application/ld+json">{ invalid json </script>
</head><body></body></html>
"""

GOOD_PRIVACY_PLIST = """\
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>NSPrivacyTracking</key>
  <false/>
  <key>NSPrivacyTrackingDomains</key>
  <array/>
  <key>NSPrivacyCollectedDataTypes</key>
  <array/>
  <key>NSPrivacyAccessedAPITypes</key>
  <array>
    <dict>
      <key>NSPrivacyAccessedAPIType</key>
      <string>NSPrivacyAccessedAPICategoryUserDefaults</string>
      <key>NSPrivacyAccessedAPITypeReasons</key>
      <array><string>CA92.1</string></array>
    </dict>
  </array>
</dict>
</plist>
"""

BAD_PRIVACY_PLIST = """\
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
  <key>NSPrivacyTracking</key>
  <false/>
</dict>
</plist>
"""

GOOD_EMAIL_HEADERS = """\
From: updates@acme.example
To: user@example.com
Subject: Product Update
List-Unsubscribe: <https://acme.example/unsubscribe?id=123>, <mailto:unsub@acme.example>
List-Unsubscribe-Post: List-Unsubscribe=One-Click

Hello!
"""

BAD_EMAIL_HEADERS = """\
From: updates@acme.example
To: user@example.com
Subject: Product Update
List-Unsubscribe: <mailto:unsub@acme.example>

Hello!
"""

GOOD_SITEMAP = """\
<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>http://127.0.0.1/</loc></url>
</urlset>
"""


def _start_fixture_server(routes: dict[str, tuple[int, list[tuple[str, str]], str]]) -> tuple[HTTPServer, threading.Thread, str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            entry = routes.get(self.path)
            if entry is None:
                self.send_response(404)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"Not Found")
                return
            code, hdrs, body = entry
            self.send_response(code)
            for k, v in hdrs:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{port}"


class LaunchAuditTests(unittest.TestCase):
    def test_all_good_artifacts_pass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "robots.txt").write_text(GOOD_ROBOTS, encoding="utf-8")
            (root / "index.html").write_text(GOOD_HTML, encoding="utf-8")
            (root / "PrivacyInfo.xcprivacy").write_text(GOOD_PRIVACY_PLIST, encoding="utf-8")
            (root / "newsletter.eml").write_text(GOOD_EMAIL_HEADERS, encoding="utf-8")

            res = run_audit(
                "--robots", str(root / "robots.txt"),
                "--html", str(root / "index.html"),
                "--privacy", str(root / "PrivacyInfo.xcprivacy"),
                "--email", str(root / "newsletter.eml"),
                "--json",
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            payload = json.loads(res.stdout)
            self.assertEqual(payload["status"], "pass")
            self.assertEqual(payload["failures"], [])

    def test_robots_blocking_ai_search_crawler_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "robots.txt"
            p.write_text(BAD_ROBOTS_BLOCKS_SEARCH, encoding="utf-8")
            res = run_audit("--robots", str(p), "--json")
            self.assertEqual(res.returncode, 1)
            payload = json.loads(res.stdout)
            self.assertEqual(payload["status"], "fail")
            joined = " ".join(payload["failures"])
            self.assertIn("OAI-SearchBot", joined)
            self.assertIn("PerplexityBot", joined)

    def test_broken_jsonld_quoted_and_unquoted_fails(self) -> None:
        for html_doc in (
            BAD_HTML_BROKEN_JSONLD,
            "<!doctype html><html><head><script type=application/ld+json>{bad</script></head><body>Hi</body></html>",
        ):
            with tempfile.TemporaryDirectory() as td:
                p = Path(td) / "index.html"
                p.write_text(html_doc, encoding="utf-8")
                res = run_audit("--html", str(p), "--json")
                self.assertEqual(res.returncode, 1)
                payload = json.loads(res.stdout)
                self.assertTrue(any("JSON-LD" in f for f in payload["failures"]), payload)

    def test_minified_unquoted_noindex_none_and_commented_noindex(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1) Unquoted minified attributes MUST FAIL
            p1 = root / "minified.html"
            p1.write_text("<html><head><meta name=robots content=noindex></head><body>Hi</body></html>", encoding="utf-8")
            res1 = run_audit("--html", str(p1), "--json")
            self.assertEqual(res1.returncode, 1, res1.stdout)

            # 2) content="none" means noindex, nofollow -> MUST FAIL
            p2 = root / "none.html"
            p2.write_text('<html><head><meta name="robots" content="none"></head><body>Hi</body></html>', encoding="utf-8")
            res2 = run_audit("--html", str(p2), "--json")
            self.assertEqual(res2.returncode, 1, res2.stdout)

            # 3) Commented-out noindex MUST NOT false-fail
            p3 = root / "commented.html"
            p3.write_text(
                '<html><head><!-- <meta name="robots" content="noindex"> --></head><body>Hi</body></html>',
                encoding="utf-8",
            )
            res3 = run_audit("--html", str(p3), "--json")
            self.assertEqual(res3.returncode, 0, res3.stdout)

    def test_faqpage_jsonld_warns_accurately(self) -> None:
        faq_html = (
            "<!doctype html><html><head>"
            '<script type="application/ld+json">'
            '{"@context":"https://schema.org","@type":"FAQPage","mainEntity":[]}'
            "</script></head><body><h1>FAQ</h1></body></html>"
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "index.html"
            p.write_text(faq_html, encoding="utf-8")
            res = run_audit("--html", str(p), "--json")
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            payload = json.loads(res.stdout)
            self.assertTrue(any("FAQPage" in w and "retired FAQ rich results" in w for w in payload["warnings"]), payload)

    def test_incomplete_privacy_manifest_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "PrivacyInfo.xcprivacy"
            p.write_text(BAD_PRIVACY_PLIST, encoding="utf-8")
            res = run_audit("--privacy", str(p), "--json")
            self.assertEqual(res.returncode, 1)
            payload = json.loads(res.stdout)
            joined = " ".join(payload["failures"])
            self.assertIn("NSPrivacyAccessedAPITypes", joined)
            self.assertIn("NSPrivacyCollectedDataTypes", joined)

    def test_email_missing_rfc8058_one_click_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "newsletter.eml"
            p.write_text(BAD_EMAIL_HEADERS, encoding="utf-8")
            res = run_audit("--email", str(p), "--json")
            self.assertEqual(res.returncode, 1)
            payload = json.loads(res.stdout)
            joined = " ".join(payload["failures"])
            self.assertIn("List-Unsubscribe-Post", joined)
            self.assertIn("https://", joined)

    def test_directory_autodiscovery_scans_all_html_and_skips_vendor_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "public").mkdir()
            (root / "public" / "robots.txt").write_text(GOOD_ROBOTS, encoding="utf-8")
            (root / "public" / "index.html").write_text(GOOD_HTML, encoding="utf-8")
            # Ignored vendor dirs must not cause false failures
            (root / "node_modules" / "pkg").mkdir(parents=True)
            (root / "node_modules" / "pkg" / "robots.txt").write_text(BAD_ROBOTS_BLOCKS_SEARCH, encoding="utf-8")
            (root / "Pods" / "sdk").mkdir(parents=True)
            (root / "Pods" / "sdk" / "PrivacyInfo.xcprivacy").write_text(BAD_PRIVACY_PLIST, encoding="utf-8")

            res = run_audit("--dir", str(root), "--json")
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

            # Non-index HTML page (pricing.html) with noindex MUST be caught
            (root / "public" / "pricing.html").write_text(
                "<html><head><meta name=robots content=noindex></head><body>Pricing</body></html>",
                encoding="utf-8",
            )
            res2 = run_audit("--dir", str(root), "--json")
            self.assertEqual(res2.returncode, 1)
            self.assertIn("pricing.html", " ".join(json.loads(res2.stdout)["failures"]))

    def test_p2_3_folded_rfc5322_email_headers_pass(self) -> None:
        folded = (
            "From: Launch <hi@example.com>\r\n"
            "To: user@example.com\r\n"
            "Subject: Folded RFC 8058\r\n"
            "List-Unsubscribe:\r\n"
            " <https://example.com/unsub?token=very-long-token>,\r\n"
            " <mailto:unsub@example.com>\r\n"
            "List-Unsubscribe-Post:\r\n"
            " List-Unsubscribe=One-Click\r\n\r\n"
            "Hello!\r\n"
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "folded.eml"
            p.write_text(folded, encoding="utf-8")
            res = run_audit("--email", str(p), "--json")
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    def test_robots_disallow_wildcard_star_and_blank_line_after_user_agent(self) -> None:
        robots_txt = (
            "User-agent: OAI-SearchBot\n\n"
            "Disallow: /*\n"
            "User-agent: *\n"
            "Allow: /\n"
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "robots.txt"
            p.write_text(robots_txt, encoding="utf-8")
            res = run_audit("--robots", str(p), "--json")
            self.assertEqual(res.returncode, 1)
            payload = json.loads(res.stdout)
            self.assertTrue(any("OAI-SearchBot" in f for f in payload["failures"]), payload)

    def test_r8_noindex_rfc9309_longest_match_bom_and_strict_unsub_uri(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            html_p = root / "index.html"
            html_p.write_text(
                '<html><head><meta name="robots" content="noindex,nofollow"></head></html>',
                encoding="utf-8",
            )
            res_h = run_audit("--html", str(html_p), "--json")
            self.assertEqual(res_h.returncode, 1)
            self.assertIn("noindex", " ".join(json.loads(res_h.stdout)["failures"]))

            rob_p = root / "robots.txt"
            rob_p.write_text("\ufeffUser-agent: *\nAllow: /\nDisallow: /*\n", encoding="utf-8")
            res_r = run_audit("--robots", str(rob_p), "--json")
            self.assertEqual(res_r.returncode, 1)

            eml_p = root / "bad.eml"
            eml_p.write_text(
                "From: hi@example.com\r\n"
                "List-Unsubscribe: <http://insecure.example/u?next=https://ok.example>\r\n"
                "List-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n\r\nHi\r\n",
                encoding="utf-8",
            )
            res_e = run_audit("--email", str(eml_p), "--json")
            self.assertEqual(res_e.returncode, 1)

    def test_live_url_ssrf_cgnat_whitespace_and_fake_ip_guards(self) -> None:
        for bad in (
            "file:///etc/passwd",
            "ftp://example.com/a",
            "http://127.0.0.1:8080/",
            "http://localhost/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://100.100.100.200/latest/meta-data/",
            "http://10.0.0.1/",
            "https://user:pass@example.com/",
            "https://example.com/bad path",
        ):
            res = run_audit("--url", bad, "--json")
            self.assertEqual(res.returncode, 1, f"Expected failure for {bad}")
            payload = json.loads(res.stdout)
            self.assertEqual(payload["status"], "fail")

        # 198.18.0.1 (fake-IP proxy range) is blocked with helpful --allow-private hint
        res_fake = run_audit("--url", "http://198.18.0.1/", "--json")
        self.assertEqual(res_fake.returncode, 1)
        self.assertIn("--allow-private", " ".join(json.loads(res_fake.stdout)["failures"]))

    def test_live_url_happy_path_svg_title_omitted_body_and_html_report_in_process(self) -> None:
        mod = _load_module()
        good_live_html = """\
<!doctype html>
<html lang="en">
<head>
  <title>Acme GEO Ready &lt;Product&gt;</title>
  <meta name="description" content="Server-rendered product page with structured pricing and specs.">
  <link rel="canonical" href="https://acme.example/">
  <meta property="og:title" content="Acme GEO Ready">
  <meta property="og:description" content="Structured pricing and clear specs.">
  <meta property="og:image" content="https://acme.example/og.png">
  <script type="application/ld+json">
  {
    "@context": "https://schema.org",
    "@type": "SoftwareApplication",
    "name": "Acme",
    "offers": {"@type": "Offer", "price": "19", "priceCurrency": "USD"}
  }
  </script>
</head>
<body>
  <h1>Acme GEO Ready Product</h1>
  <p>Transparent pricing starting at $19 per month with full SSR documentation and verifiable benchmarks for teams.</p>
</body>
</html>
"""
        table = {
            "https://acme.example/": (200, "https://acme.example/", {"content-type": "text/html"}, good_live_html, False),
            "https://acme.example/robots.txt": (
                200,
                "https://acme.example/robots.txt",
                {"content-type": "text/plain"},
                GOOD_ROBOTS + "\nSitemap: /sitemap.xml\n",
                False,
            ),
            "https://acme.example/sitemap.xml": (200, "https://acme.example/sitemap.xml", {"content-type": "application/xml"}, GOOD_SITEMAP, False),
        }

        def fake_fetch(url: str, *, timeout: float, allow_private: bool) -> Any:
            return table[url]

        failures: list[str] = []
        warnings: list[str] = []
        checks: list[str] = []
        detail = mod.check_live_url(
            "https://acme.example/",
            timeout=5.0,
            allow_private=False,
            checked_origins={},
            failures=failures,
            warnings=warnings,
            checks=checks,
            fetcher=fake_fetch,
        )
        self.assertEqual(failures, [])
        self.assertEqual(warnings, [])
        self.assertEqual(detail["http_status"], 200)
        self.assertGreaterEqual(detail["ssr_visible_chars"], 80)
        self.assertIn("SoftwareApplication", detail["jsonld_types"])
        self.assertEqual(detail["robots"]["search_bots"]["OAI-SearchBot"], "allowed")
        self.assertEqual(detail["robots"]["training_bots"]["GPTBot"], "blocked")
        self.assertEqual(detail["sitemap"], "ok (https://acme.example/sitemap.xml)")

        html_out = mod.render_html_report(
            {"status": "pass", "checks": checks, "failures": failures, "warnings": warnings, "urls": [detail]}
        )
        self.assertIn("<!doctype html>", html_out)
        self.assertIn("PASS", html_out)
        self.assertIn("Acme GEO Ready &lt;Product&gt;", html_out)

        # Inline SVG <title> must NOT satisfy page <title>; omitted </head> & <body> must still extract SSR text
        quirky_html = (
            "<!doctype html><html><head><meta name=description content=desc>"
            "<h1>Visible headline with plenty of server rendered copy for search engines and AI crawlers to read reliably</h1>"
            "<svg><title>Icon Title</title></svg><script src=/a.js></script></html>"
        )
        p = mod._parse_html(quirky_html)
        self.assertEqual(p.title, "")
        self.assertGreaterEqual(len(p.visible_text), 80)

    def test_live_url_edge_cases_charset_http_exception_robots_503_and_html_robots(self) -> None:
        mod = _load_module()
        # Unknown charset falls back cleanly to UTF-8 without LookupError
        self.assertEqual(mod._decode_bytes(b"hello", "utf8mb4"), "hello")

        # Duplicate X-Robots-Tag header values are joined so first `noindex` is not lost
        class FakeHeaders:
            def items(self) -> list[tuple[str, str]]:
                return [("X-Robots-Tag", "noindex"), ("X-Robots-Tag", "noarchive")]

        joined_hdrs = mod._collect_headers(FakeHeaders())
        self.assertTrue(mod._has_noindex_directive(joined_hdrs["x-robots-tag"]))

        # http.client.HTTPException is caught cleanly instead of crashing the whole audit
        def broken_fetch(url: str, *, timeout: float, allow_private: bool) -> Any:
            raise http.client.BadStatusLine("MALFORMED")

        failures: list[str] = []
        warnings: list[str] = []
        checks: list[str] = []
        mod.check_live_url(
            "https://broken.example/",
            timeout=5.0,
            allow_private=False,
            checked_origins={},
            failures=failures,
            warnings=warnings,
            checks=checks,
            fetcher=broken_fetch,
        )
        self.assertEqual(len(failures), 1)
        self.assertIn("fetch failed", failures[0])

        # SPA HTML at /robots.txt warns instead of silently treating HTML as allow-all; 503 warns accurately
        for robots_resp, expected_warn in (
            ((200, "https://r.example/robots.txt", {"content-type": "text/html"}, "<!doctype html><html></html>", False), "SPA fallback"),
            ((503, "https://r.example/robots.txt", {"content-type": "text/plain"}, "Service Unavailable", False), "HTTP 503"),
        ):
            def r_fetch(url: str, *, timeout: float, allow_private: bool, _rr: Any = robots_resp) -> Any:
                if url.endswith("/robots.txt"):
                    return _rr
                if url.endswith("/sitemap.xml"):
                    return (404, url, {}, "Not Found", False)
                return (200, url, {"content-type": "text/html"}, "<html><head><title>T</title></head><body>" + ("x " * 60) + "</body></html>", False)

            f2: list[str] = []
            w2: list[str] = []
            c2: list[str] = []
            mod.check_live_url(
                "https://r.example/",
                timeout=5.0,
                allow_private=False,
                checked_origins={},
                failures=f2,
                warnings=w2,
                checks=c2,
                fetcher=r_fetch,
            )
            self.assertTrue(any(expected_warn in w for w in w2), w2)

    def test_static_report_html_cli_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "robots.txt").write_text(GOOD_ROBOTS, encoding="utf-8")
            (root / "index.html").write_text(GOOD_HTML, encoding="utf-8")
            report_path = root / "out" / "audit.html"
            res = run_audit("--dir", str(root), "--report-html", str(report_path), "--json")
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertTrue(report_path.is_file())
            rendered = report_path.read_text(encoding="utf-8")
            self.assertIn("<!doctype html>", rendered)
            self.assertIn("PASS", rendered)

    def test_live_url_308_redirect_duplicate_headers_and_bad_charset_http_fixture(self) -> None:
        good_live_html = """\
<!doctype html>
<html lang="en">
<head>
  <title>Acme GEO Ready &lt;Product&gt;</title>
  <meta name="description" content="Server-rendered product page with structured pricing and specs.">
  <link rel="canonical" href="http://127.0.0.1/">
  <meta property="og:title" content="Acme GEO Ready">
  <meta property="og:description" content="Structured pricing and clear specs.">
  <meta property="og:image" content="http://127.0.0.1/og.png">
  <script type="application/ld+json">
  {"@context":"https://schema.org","@type":"SoftwareApplication","name":"Acme"}
  </script>
</head>
<body>
  <h1>Acme GEO Ready Product</h1>
  <p>Transparent pricing starting at $19 per month with full SSR documentation and verifiable benchmarks for teams.</p>
</body>
</html>
"""
        routes: dict[str, tuple[int, list[tuple[str, str]], str]] = {
            "/old": (308, [("Location", "/new")], ""),
            "/new": (200, [("Content-Type", "text/html; charset=utf8mb4")], good_live_html),
            "/dup-noindex": (
                200,
                [
                    ("Content-Type", "text/html; charset=utf-8"),
                    ("X-Robots-Tag", "noindex"),
                    ("X-Robots-Tag", "noarchive"),
                ],
                good_live_html,
            ),
            "/robots.txt": (200, [("Content-Type", "text/plain")], GOOD_ROBOTS + "\nSitemap: /sitemap.xml\n"),
            "/sitemap.xml": (200, [("Content-Type", "application/xml")], GOOD_SITEMAP),
        }
        server, _, base = _start_fixture_server(routes)
        try:
            if not _loopback_tcp_allowed(server.server_address[1]):
                self.skipTest("loopback TCP connect blocked by sandbox")
            with tempfile.TemporaryDirectory() as td:
                report_path = Path(td) / "audit-report.html"
                # 1) 308 Permanent Redirect + unknown charset=utf8mb4 MUST PASS (even on Python 3.9!)
                res = run_audit(
                    "--url", f"{base}/old",
                    "--allow-private",
                    "--json",
                    "--report-html", str(report_path),
                )
                self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
                payload = json.loads(res.stdout)
                self.assertEqual(payload["status"], "pass")
                self.assertEqual(payload["urls"][0]["final_url"], f"{base}/new")
                self.assertIn("Acme GEO Ready &lt;Product&gt;", report_path.read_text(encoding="utf-8"))

                # 2) Duplicate X-Robots-Tag (noindex first, noarchive second) MUST FAIL
                res2 = run_audit("--url", f"{base}/dup-noindex", "--allow-private", "--json")
                self.assertEqual(res2.returncode, 1, res2.stdout)
                self.assertIn("X-Robots-Tag", " ".join(json.loads(res2.stdout)["failures"]))
        finally:
            server.shutdown()
            server.server_close()

    def test_redirect_handler_blocks_ssrf_and_handles_308(self) -> None:
        import urllib.request

        mod = _load_module()
        handler = mod._SafeRedirectHandler(allow_private=False)
        req = urllib.request.Request("https://example.com/")
        with self.assertRaises(ValueError):
            handler.redirect_request(
                req, None, 302, "Found", {}, "http://169.254.169.254/latest/meta-data/"
            )
        # Verify 308 handler is wired and maps cleanly across Python 3.9+
        self.assertTrue(hasattr(handler, "http_error_308"))
        req_ok = urllib.request.Request("http://127.0.0.1/old")
        handler_priv = mod._SafeRedirectHandler(allow_private=True)
        redirected = handler_priv.redirect_request(req_ok, None, 308, "Permanent Redirect", {}, "/new")
        self.assertIsNotNone(redirected)
        self.assertEqual(redirected.full_url, "http://127.0.0.1/new")


if __name__ == "__main__":
    unittest.main()
