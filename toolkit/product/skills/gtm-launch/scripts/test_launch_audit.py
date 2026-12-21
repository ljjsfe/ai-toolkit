#!/usr/bin/env python3
"""Tests for launch_audit.py (GEO robots.txt, Schema JSON-LD, PrivacyInfo.xcprivacy, RFC 8058)."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "launch_audit.py"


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

    def test_broken_jsonld_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "index.html"
            p.write_text(BAD_HTML_BROKEN_JSONLD, encoding="utf-8")
            res = run_audit("--html", str(p), "--json")
            self.assertEqual(res.returncode, 1)
            payload = json.loads(res.stdout)
            self.assertTrue(any("JSON-LD" in f for f in payload["failures"]))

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

    def test_directory_autodiscovery_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "public").mkdir()
            (root / "public" / "robots.txt").write_text(GOOD_ROBOTS, encoding="utf-8")
            (root / "public" / "index.html").write_text(GOOD_HTML, encoding="utf-8")
            res = run_audit("--dir", str(root), "--json")
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            payload = json.loads(res.stdout)
            self.assertEqual(payload["status"], "pass")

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
            # 1) HTML <meta name="robots" content="noindex,nofollow"> MUST FAIL
            html_p = root / "index.html"
            html_p.write_text(
                '<html><head><meta name="robots" content="noindex,nofollow"></head></html>',
                encoding="utf-8",
            )
            res_h = run_audit("--html", str(html_p), "--json")
            self.assertEqual(res_h.returncode, 1)
            self.assertIn("noindex", " ".join(json.loads(res_h.stdout)["failures"]))

            # 2) Allow: / + Disallow: /* (with UTF-8 BOM) MUST FAIL per RFC 9309 longest match
            rob_p = root / "robots.txt"
            rob_p.write_text("\ufeffUser-agent: *\nAllow: /\nDisallow: /*\n", encoding="utf-8")
            res_r = run_audit("--robots", str(rob_p), "--json")
            self.assertEqual(res_r.returncode, 1)

            # 3) HTTP unsubscribe URI with https:// in query string MUST FAIL RFC 8058
            eml_p = root / "bad.eml"
            eml_p.write_text(
                "From: hi@example.com\r\n"
                "List-Unsubscribe: <http://insecure.example/u?next=https://ok.example>\r\n"
                "List-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n\r\nHi\r\n",
                encoding="utf-8",
            )
            res_e = run_audit("--email", str(eml_p), "--json")
            self.assertEqual(res_e.returncode, 1)


if __name__ == "__main__":
    unittest.main()
