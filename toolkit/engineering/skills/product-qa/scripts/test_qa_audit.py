#!/usr/bin/env python3
"""Adversarial unit and CLI tests for qa_audit.py (zero external dependencies)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parent / "qa_audit.py"


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def set_mtime(path: Path, dt: datetime) -> None:
    ts = dt.timestamp()
    os.utime(path, (ts, ts))


def make_playwright_report(
    tests: list[dict],
    *,
    start: datetime | None = None,
    duration_ms: int = 1200,
    top_errors: list[dict] | None = None,
) -> dict:
    start_dt = start or (datetime.now(timezone.utc) - timedelta(seconds=5))
    specs = []
    expected = unexpected = flaky = skipped = 0
    for idx, t in enumerate(tests):
        status = t.get("status", "expected")
        if status == "expected":
            expected += 1
        elif status == "flaky":
            flaky += 1
        elif status == "skipped":
            skipped += 1
        else:
            unexpected += 1
        results = t.get("results")
        if results is None:
            res_status = "passed" if status in ("expected", "flaky") else ("skipped" if status == "skipped" else "failed")
            results = [{
                "status": res_status,
                "duration": 100,
                "startTime": iso(start_dt + timedelta(milliseconds=idx * 50)),
                "stdout": t.get("stdout", []),
                "stderr": t.get("stderr", []),
                "errors": t.get("errors", []),
            }]
        specs.append({
            "title": t["title"],
            "ok": status in ("expected", "flaky", "skipped"),
            "tests": [{
                "projectName": t.get("project", "chromium"),
                "status": status,
                "results": results,
            }],
        })
    return {
        "config": {"version": "1.56.0"},
        "suites": [{
            "title": "cuj.spec.ts",
            "specs": specs,
        }] if specs else [],
        "errors": top_errors or [],
        "stats": {
            "startTime": iso(start_dt),
            "duration": duration_ms,
            "expected": expected,
            "unexpected": unexpected,
            "flaky": flaky,
            "skipped": skipped,
        },
    }


def make_telemetry(
    *,
    started: datetime | None = None,
    collected: datetime | None = None,
    visited_urls: list[str] | None = None,
    reloaded_urls: list[str] | None = None,
    viewports_tested: list[dict] | None = None,
    axe_scanned: bool = False,
    console_errors: list | None = None,
    page_errors: list | None = None,
    http_5xx: list | None = None,
    network_failures: list | None = None,
    horizontal_overflows: list | None = None,
    axe_violations: list | None = None,
) -> dict:
    now = datetime.now(timezone.utc)
    start_dt = started or (now - timedelta(seconds=5))
    end_dt = collected or (now - timedelta(seconds=2))
    return {
        "started_at": iso(start_dt),
        "collected_at": iso(end_dt),
        "visited_urls": ["http://127.0.0.1:3000/dashboard"] if visited_urls is None else visited_urls,
        "reloaded_urls": ["http://127.0.0.1:3000/dashboard"] if reloaded_urls is None else reloaded_urls,
        "viewports_tested": (
            [{"width": 1280, "height": 800}] if viewports_tested is None else viewports_tested
        ),
        "axe_scanned": axe_scanned,
        "console_errors": [] if console_errors is None else console_errors,
        "page_errors": [] if page_errors is None else page_errors,
        "http_5xx": [] if http_5xx is None else http_5xx,
        "network_failures": [] if network_failures is None else network_failures,
        "horizontal_overflows": [] if horizontal_overflows is None else horizontal_overflows,
        "axe_violations": [] if axe_violations is None else axe_violations,
    }


def run_audit(*args: str) -> tuple[int, dict, str]:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), *args, "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    self_tb = "Traceback (most recent call last):"
    if self_tb in proc.stderr:
        raise AssertionError(f"Unexpected raw Python traceback on stderr:\nSTDERR:\n{proc.stderr}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"Expected valid JSON on stdout, got:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}") from exc
    return proc.returncode, data, proc.stderr


class QaAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_json(self, name: str, payload: object, mtime: datetime | None = None) -> Path:
        p = self.tmp / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        if mtime is not None:
            set_mtime(p, mtime)
        return p

    def write_text(self, name: str, content: str, mtime: datetime | None = None) -> Path:
        p = self.tmp / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        if mtime is not None:
            set_mtime(p, mtime)
        return p

    # 1. Empty run & multi-report partial-empty fail
    def test_01_empty_report_and_partial_empty_multi_report_fail(self) -> None:
        empty_pw = self.write_json("empty.json", make_playwright_report([]))
        tel = self.write_json("telemetry.json", make_telemetry())
        rc, data, _ = run_audit("--mode", "web", "--report", str(empty_pw), "--telemetry", str(tel))
        self.assertEqual(rc, 1)
        self.assertTrue(any("R2_PER_REPORT_NON_EMPTY" in f for f in data["failures"]))

        # Multi-report: report A passes 2 tests, report B has 0 tests -> MUST FAIL
        good_pw = self.write_json(
            "good.json",
            make_playwright_report([{"title": "checkout ok"}, {"title": "reload ok"}]),
        )
        empty_junit = self.write_text(
            "empty.xml",
            '<?xml version="1.0"?><testsuite name="api" tests="0" failures="0"></testsuite>',
        )
        rc2, data2, _ = run_audit(
            "--mode", "web",
            "--report", str(good_pw),
            "--report", str(empty_junit),
            "--telemetry", str(tel),
        )
        self.assertEqual(rc2, 1)
        self.assertTrue(any("R2_PER_REPORT_NON_EMPTY" in f and "empty.xml" in f for f in data2["failures"]))

    # 2. All-skipped / fixme tests fail
    def test_02_all_skipped_report_fails(self) -> None:
        pw = self.write_json(
            "skipped.json",
            make_playwright_report([
                {"title": "test A", "status": "skipped"},
                {"title": "test B", "status": "skipped"},
            ]),
        )
        tel = self.write_json("telemetry.json", make_telemetry())
        rc, data, _ = run_audit("--mode", "web", "--report", str(pw), "--telemetry", str(tel))
        self.assertEqual(rc, 1)
        self.assertTrue(any("R2_PER_REPORT_NON_EMPTY" in f for f in data["failures"]))

    # 3. Telemetry cross-consistency: missing, stale/desynced, missing required keys
    def test_03_telemetry_isolation_stale_and_missing_keys(self) -> None:
        now = datetime.now(timezone.utc)
        pw = self.write_json(
            "pw.json",
            make_playwright_report([{"title": "dashboard loads"}], start=now - timedelta(seconds=10)),
            mtime=now - timedelta(seconds=8),
        )

        # 3a. Missing --telemetry in web mode -> exit 1
        rc, data, _ = run_audit("--mode", "web", "--report", str(pw))
        self.assertEqual(rc, 1)
        self.assertTrue(any("R4_TELEMETRY_CROSS_CONSISTENCY" in f for f in data["failures"]))

        # 3b. Desynced telemetry (collected_at 10 minutes before report) -> exit 1
        old_dt = now - timedelta(minutes=10)
        stale_tel = self.write_json(
            "stale_tel.json",
            make_telemetry(started=old_dt - timedelta(seconds=5), collected=old_dt),
            mtime=now - timedelta(seconds=7),
        )
        rc2, data2, _ = run_audit(
            "--mode", "web", "--report", str(pw), "--telemetry", str(stale_tel),
        )
        self.assertEqual(rc2, 1)
        self.assertTrue(any("R4_TELEMETRY_CROSS_CONSISTENCY" in f for f in data2["failures"]))

        # 3c. Missing required array keys -> exit 1
        bad_keys = make_telemetry(started=now - timedelta(seconds=10), collected=now - timedelta(seconds=8))
        del bad_keys["http_5xx"]
        del bad_keys["reloaded_urls"]
        bad_tel = self.write_json("bad_keys.json", bad_keys, mtime=now - timedelta(seconds=8))
        rc3, data3, _ = run_audit(
            "--mode", "web", "--report", str(pw), "--telemetry", str(bad_tel),
        )
        self.assertEqual(rc3, 1)
        self.assertTrue(any("R4_TELEMETRY_CROSS_CONSISTENCY" in f for f in data3["failures"]))

        # 3d. Multi-report (API JUnit older by 5 min + fresh Web Playwright JSON + fresh telemetry)
        # Telemetry aligns to Web Playwright report, so cross-consistency passes (freshness still within 30m)
        api_dt = now - timedelta(minutes=5)
        api_xml = self.write_text(
            "api.xml",
            f'<testsuite name="api" tests="1" timestamp="{iso(api_dt)}"><testcase name="api ok"/></testsuite>',
            mtime=api_dt,
        )
        good_tel = self.write_json(
            "good_tel.json",
            make_telemetry(started=now - timedelta(seconds=10), collected=now - timedelta(seconds=8)),
            mtime=now - timedelta(seconds=8),
        )
        rc4, data4, _ = run_audit(
            "--mode", "web",
            "--report", str(api_xml),
            "--report", str(pw),
            "--telemetry", str(good_tel),
        )
        self.assertEqual(rc4, 0, msg=data4)

    # 4. Dual-channel silent errors: clean telemetry + embedded stderr crash MUST fail; ERR_ABORTED benign
    def test_04_dual_channel_silent_errors_and_err_aborted_exclusion(self) -> None:
        now = datetime.now(timezone.utc)
        pw_crash = self.write_json(
            "pw_crash.json",
            make_playwright_report([
                {
                    "title": "create project",
                    "status": "expected",
                    "stderr": [{"text": "UnhandledPromiseRejection: boom in background job"}],
                }
            ], start=now - timedelta(seconds=5)),
            mtime=now - timedelta(seconds=3),
        )
        clean_tel = self.write_json(
            "clean_tel.json",
            make_telemetry(
                started=now - timedelta(seconds=5),
                collected=now - timedelta(seconds=3),
                network_failures=[
                    {"url": "http://127.0.0.1:3000/old", "failure": "net::ERR_ABORTED"},
                    "NS_BINDING_ABORTED on route change",
                ],
            ),
            mtime=now - timedelta(seconds=3),
        )
        rc, data, _ = run_audit("--mode", "web", "--report", str(pw_crash), "--telemetry", str(clean_tel))
        self.assertEqual(rc, 1)
        self.assertTrue(any("R5_DUAL_SILENT_ERROR_SCAN" in f and "UnhandledPromiseRejection" in f for f in data["failures"]))

        # Without stderr crash, ERR_ABORTED / NS_BINDING_ABORTED alone MUST PASS
        pw_ok = self.write_json(
            "pw_ok.json",
            make_playwright_report([{"title": "create project"}], start=now - timedelta(seconds=5)),
            mtime=now - timedelta(seconds=3),
        )
        rc2, data2, _ = run_audit("--mode", "web", "--report", str(pw_ok), "--telemetry", str(clean_tel))
        self.assertEqual(rc2, 0, msg=data2)

        # Telemetry 5xx fails unless targeted --allow-error matches
        tel_500 = self.write_json(
            "tel_500.json",
            make_telemetry(
                started=now - timedelta(seconds=5),
                collected=now - timedelta(seconds=3),
                http_5xx=[{"url": "http://127.0.0.1:3000/api/injected-500", "status": 500}],
            ),
            mtime=now - timedelta(seconds=3),
        )
        rc3, data3, _ = run_audit("--mode", "web", "--report", str(pw_ok), "--telemetry", str(tel_500))
        self.assertEqual(rc3, 1)
        self.assertTrue(any("R5_DUAL_SILENT_ERROR_SCAN" in f for f in data3["failures"]))

        rc4, data4, _ = run_audit(
            "--mode", "web",
            "--report", str(pw_ok),
            "--telemetry", str(tel_500),
            "--allow-error", r"/api/injected-500::intentional fault injection for form retention test",
        )
        self.assertEqual(rc4, 0, msg=data4)
        self.assertEqual(data4["exemptions_applied"][0]["matched_count"], 1)

    # 5. Anti-wildcard --allow-error (dual sentinel), missing reason, invalid regex -> exit 2 JSON
    def test_05_allow_error_anti_wildcard_and_contract_exit_2(self) -> None:
        pw = self.write_json("pw.json", make_playwright_report([{"title": "ok"}]))
        tel = self.write_json("tel.json", make_telemetry())

        for bad_spec in [
            r".*::hide all",
            r".+::hide all",
            r"[\s\S]*::hide all",
            r"(?:a|[^a])*::hide all",
            r"timeout_without_reason",
            r"timeout::   ",
            r"[unclosed(::broken regex",
        ]:
            rc, data, _ = run_audit(
                "--mode", "web",
                "--report", str(pw),
                "--telemetry", str(tel),
                "--allow-error", bad_spec,
            )
            self.assertEqual(rc, 2, msg=f"Expected exit 2 for {bad_spec!r}, got {rc}: {data}")
            self.assertEqual(data["status"], "error")

    # 6. Tier L2a vs L2b vs L3 behaviour floors + horizontal overflow + strict flaky
    def test_06_tier_l2a_vs_l2b_vs_l3_behaviour_floors(self) -> None:
        now = datetime.now(timezone.utc)
        pw = self.write_json(
            "pw.json",
            make_playwright_report([{"title": "page render"}], start=now - timedelta(seconds=5)),
            mtime=now - timedelta(seconds=3),
        )
        tel_no_reload = self.write_json(
            "tel_no_reload.json",
            make_telemetry(
                started=now - timedelta(seconds=5),
                collected=now - timedelta(seconds=3),
                reloaded_urls=[],
                viewports_tested=[{"width": 1280, "height": 800}],
                axe_scanned=False,
            ),
            mtime=now - timedelta(seconds=3),
        )

        # L2a allows empty reloaded_urls
        rc_l2a, data_l2a, _ = run_audit(
            "--mode", "web", "--tier", "l2a", "--report", str(pw), "--telemetry", str(tel_no_reload),
        )
        self.assertEqual(rc_l2a, 0, msg=data_l2a)

        # L2b (default for web) rejects empty reloaded_urls
        rc_l2b, data_l2b, _ = run_audit(
            "--mode", "web", "--report", str(pw), "--telemetry", str(tel_no_reload),
        )
        self.assertEqual(rc_l2b, 1)
        self.assertEqual(data_l2b["tier"], "l2b")
        self.assertTrue(any("R6_TIER_BEHAVIOUR_FLOOR" in f for f in data_l2b["failures"]))

        # Horizontal overflow fails even L2a
        tel_overflow = self.write_json(
            "tel_overflow.json",
            make_telemetry(
                started=now - timedelta(seconds=5),
                collected=now - timedelta(seconds=3),
                reloaded_urls=[],
                horizontal_overflows=[{"url": "http://127.0.0.1:3000/pricing", "viewport": "390x844"}],
            ),
            mtime=now - timedelta(seconds=3),
        )
        rc_ov, data_ov, _ = run_audit(
            "--mode", "web", "--tier", "l2a", "--report", str(pw), "--telemetry", str(tel_overflow),
        )
        self.assertEqual(rc_ov, 1)
        self.assertTrue(any("R6_TIER_BEHAVIOUR_FLOOR" in f for f in data_ov["failures"]))

        # L3 requires dual viewports (mobile <500 + desktop >=1024), axe_scanned=True, and zero flaky
        tel_l3_bad_vp = self.write_json(
            "tel_l3_bad_vp.json",
            make_telemetry(
                started=now - timedelta(seconds=5),
                collected=now - timedelta(seconds=3),
                viewports_tested=[{"width": 1280, "height": 800}, {"width": 1440, "height": 900}],
                axe_scanned=True,
            ),
            mtime=now - timedelta(seconds=3),
        )
        rc_l3_vp, data_l3_vp, _ = run_audit(
            "--mode", "web", "--tier", "l3", "--report", str(pw), "--telemetry", str(tel_l3_bad_vp),
        )
        self.assertEqual(rc_l3_vp, 1)
        self.assertTrue(any("R6_TIER_BEHAVIOUR_FLOOR" in f for f in data_l3_vp["failures"]))

        pw_flaky = self.write_json(
            "pw_flaky.json",
            make_playwright_report([{"title": "checkout", "status": "flaky"}], start=now - timedelta(seconds=5)),
            mtime=now - timedelta(seconds=3),
        )
        tel_l3_ok = self.write_json(
            "tel_l3_ok.json",
            make_telemetry(
                started=now - timedelta(seconds=5),
                collected=now - timedelta(seconds=3),
                viewports_tested=[{"width": 1280, "height": 800}, {"width": 390, "height": 844}],
                axe_scanned=True,
            ),
            mtime=now - timedelta(seconds=3),
        )
        # Flaky warns in L2b but fails in L3
        rc_flaky_l2b, data_flaky_l2b, _ = run_audit(
            "--mode", "web", "--tier", "l2b", "--report", str(pw_flaky), "--telemetry", str(tel_l3_ok),
        )
        self.assertEqual(rc_flaky_l2b, 0, msg=data_flaky_l2b)
        self.assertTrue(any("flaky" in w.lower() for w in data_flaky_l2b["warnings"]))

        rc_flaky_l3, data_flaky_l3, _ = run_audit(
            "--mode", "web", "--tier", "l3", "--report", str(pw_flaky), "--telemetry", str(tel_l3_ok),
        )
        self.assertEqual(rc_flaky_l3, 1)
        self.assertTrue(any("R3_ZERO_UNEXPECTED_AND_FLAKY" in f for f in data_flaky_l3["failures"]))

    # 7. Multi-report [REQ-ID] matrix union (bracketed, bare, underscore) + --non-e2e-req + RENAMED TO
    def test_07_multi_report_spec_req_matrix(self) -> None:
        now = datetime.now(timezone.utc)
        spec_dir = self.tmp / "changes" / "billing-v2"
        self.write_text(
            "changes/billing-v2/specs/billing/spec.md",
            """# Billing

## ADDED Requirements

### Requirement: [REQ-BILL-001] Create invoice
The system SHALL create invoices.

### Requirement: [REQ-BILL-002] Webhook retry
The system SHALL retry failed webhooks.

## MODIFIED Requirements

### Requirement: [REQ-BILL-003] Audit log migration
The system SHALL record migration metadata.

## REMOVED Requirements

### Requirement: [REQ-BILL-OLD] Legacy export
**Reason**: Retired.

## RENAMED Requirements
- FROM: `### Requirement: [REQ-BILL-004-OLD] Old name`
- TO: `### Requirement: [REQ-BILL-004] Renamed billing check`
""",
        )

        # Web report covers REQ-BILL-001 (bracketed) and REQ-BILL-004 (bare without brackets)
        pw = self.write_json(
            "pw.json",
            make_playwright_report([
                {"title": "[REQ-BILL-001] user creates invoice and reloads"},
                {"title": "REQ-BILL-004 renamed billing check renders"},
            ], start=now - timedelta(seconds=5)),
            mtime=now - timedelta(seconds=3),
        )
        # API report covers REQ_BILL_002 (pytest underscore style!)
        api_xml = self.write_text(
            "api.xml",
            f'<testsuite name="api" tests="1" timestamp="{iso(now - timedelta(seconds=5))}">'
            f'<testcase classname="test_webhook" name="test_REQ_BILL_002_retry_logic"/></testsuite>',
            mtime=now - timedelta(seconds=3),
        )
        tel = self.write_json(
            "tel.json",
            make_telemetry(started=now - timedelta(seconds=5), collected=now - timedelta(seconds=3)),
            mtime=now - timedelta(seconds=3),
        )

        # Missing REQ-BILL-003 -> FAIL
        rc_miss, data_miss, _ = run_audit(
            "--mode", "web",
            "--report", str(pw),
            "--report", str(api_xml),
            "--telemetry", str(tel),
            "--spec", str(spec_dir),
        )
        self.assertEqual(rc_miss, 1)
        self.assertTrue(any("R8_MULTI_REPORT_REQ_MATRIX" in f and "[REQ-BILL-003]" in f for f in data_miss["failures"]))
        self.assertNotIn("[REQ-BILL-OLD]", data_miss["req_coverage"])
        self.assertNotIn("[REQ-BILL-004-OLD]", data_miss["req_coverage"])

        # Add --non-e2e-req for REQ-BILL-003 -> PASS (4/4 covered)
        rc_ok, data_ok, _ = run_audit(
            "--mode", "web",
            "--report", str(pw),
            "--report", str(api_xml),
            "--telemetry", str(tel),
            "--spec", str(spec_dir),
            "--non-e2e-req", "REQ-BILL-003:pure schema migration verified by unit test",
        )
        self.assertEqual(rc_ok, 0, msg=data_ok)
        self.assertEqual(data_ok["summary"]["spec_reqs_total"], 4)
        self.assertEqual(data_ok["summary"]["spec_reqs_covered"], 4)

    # 8. Freshness (--max-age-minutes), --since, and --evidence-dir (0-byte & stale screenshots)
    def test_08_freshness_since_and_evidence_dir(self) -> None:
        now = datetime.now(timezone.utc)
        old_dt = now - timedelta(hours=2)

        # 8a. Stale report (>30m) fails
        stale_pw = self.write_json(
            "stale.json",
            make_playwright_report([{"title": "ok"}], start=old_dt),
            mtime=old_dt,
        )
        stale_tel = self.write_json(
            "stale_tel.json",
            make_telemetry(started=old_dt, collected=old_dt + timedelta(seconds=2)),
            mtime=old_dt,
        )
        rc_stale, data_stale, _ = run_audit(
            "--mode", "web", "--report", str(stale_pw), "--telemetry", str(stale_tel),
        )
        self.assertEqual(rc_stale, 1)
        self.assertTrue(any("R7_FRESHNESS_AND_EVIDENCE" in f for f in data_stale["failures"]))

        # 8b. Report older than --since file fails
        t_report = now - timedelta(seconds=40)
        t_edit = now - timedelta(seconds=5)
        fresh_pw = self.write_json(
            "fresh.json",
            make_playwright_report([{"title": "ok"}], start=t_report),
            mtime=t_report,
        )
        fresh_tel = self.write_json(
            "fresh_tel.json",
            make_telemetry(started=t_report, collected=t_report + timedelta(seconds=2)),
            mtime=t_report,
        )
        edited_src = self.write_text("app.ts", "export const v = 2;\n", mtime=t_edit)
        rc_since, data_since, _ = run_audit(
            "--mode", "web",
            "--report", str(fresh_pw),
            "--telemetry", str(fresh_tel),
            "--since", str(edited_src),
        )
        self.assertEqual(rc_since, 1)
        self.assertTrue(any("R7_FRESHNESS_AND_EVIDENCE" in f for f in data_since["failures"]))

        # 8c. --evidence-dir with 0-byte png fails
        ev_zero = self.tmp / "ev_zero"
        ev_zero.mkdir()
        p_zero = ev_zero / "home.png"
        p_zero.write_bytes(b"")
        set_mtime(p_zero, t_report + timedelta(seconds=1))
        rc_zero, data_zero, _ = run_audit(
            "--mode", "web",
            "--report", str(fresh_pw),
            "--telemetry", str(fresh_tel),
            "--evidence-dir", str(ev_zero),
        )
        self.assertEqual(rc_zero, 1)
        self.assertTrue(any("R7_FRESHNESS_AND_EVIDENCE" in f and "0-byte" in f for f in data_zero["failures"]))

        # 8d. --evidence-dir with stale screenshot predating report fails
        ev_old = self.tmp / "ev_old"
        ev_old.mkdir()
        p_old = ev_old / "home.png"
        p_old.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        set_mtime(p_old, now - timedelta(minutes=15))
        rc_ev_old, data_ev_old, _ = run_audit(
            "--mode", "web",
            "--report", str(fresh_pw),
            "--telemetry", str(fresh_tel),
            "--evidence-dir", str(ev_old),
        )
        self.assertEqual(rc_ev_old, 1)
        self.assertTrue(any("R7_FRESHNESS_AND_EVIDENCE" in f for f in data_ev_old["failures"]))

        # 8e. Fresh non-empty screenshot passes
        ev_ok = self.tmp / "ev_ok"
        ev_ok.mkdir()
        p_ok = ev_ok / "home.png"
        p_ok.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        set_mtime(p_ok, t_report + timedelta(seconds=1))
        rc_ev_ok, data_ev_ok, _ = run_audit(
            "--mode", "web",
            "--report", str(fresh_pw),
            "--telemetry", str(fresh_tel),
            "--evidence-dir", str(ev_ok),
        )
        self.assertEqual(rc_ev_ok, 0, msg=data_ev_ok)

    # 9. Maestro / Pytest JUnit XML pass & failure + system-err silent crash
    def test_09_junit_xml_mobile_and_api_pass_and_fail(self) -> None:
        now = datetime.now(timezone.utc)
        maestro_ok = self.write_text(
            "maestro_ok.xml",
            f"""<?xml version="1.0" encoding="UTF-8"?>
<testsuites>
  <testsuite name="Maestro" tests="2" failures="0" errors="0" timestamp="{iso(now - timedelta(seconds=5))}">
    <testcase name="login-flow" classname="flows"/>
    <testcase name="checkout-flow" classname="flows"/>
  </testsuite>
</testsuites>
""",
            mtime=now - timedelta(seconds=3),
        )
        rc_ok, data_ok, _ = run_audit("--mode", "mobile", "--report", str(maestro_ok))
        self.assertEqual(rc_ok, 0, msg=data_ok)
        self.assertEqual(data_ok["summary"]["passed"], 2)

        pytest_fail = self.write_text(
            "pytest_fail.xml",
            f"""<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="pytest" tests="2" failures="1" errors="0" timestamp="{iso(now - timedelta(seconds=5))}">
  <testcase classname="test_api" name="test_create_returns_201"/>
  <testcase classname="test_api" name="test_malformed_returns_400">
    <failure message="Expected 400 got 500">AssertionError</failure>
  </testcase>
</testsuite>
""",
            mtime=now - timedelta(seconds=3),
        )
        rc_fail, data_fail, _ = run_audit("--mode", "api", "--report", str(pytest_fail))
        self.assertEqual(rc_fail, 1)
        self.assertTrue(any("R3_ZERO_UNEXPECTED_AND_FLAKY" in f for f in data_fail["failures"]))

        # API test passed, but system-err contains Traceback -> caught by R5 Channel B
        pytest_silent = self.write_text(
            "pytest_silent.xml",
            f"""<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="pytest" tests="1" failures="0" timestamp="{iso(now - timedelta(seconds=5))}">
  <testcase classname="test_api" name="test_webhook">
    <system-err>Traceback (most recent call last):
  File "worker.py", line 10, in handle
RuntimeError: swallowed worker crash</system-err>
  </testcase>
</testsuite>
""",
            mtime=now - timedelta(seconds=3),
        )
        rc_silent, data_silent, _ = run_audit("--mode", "api", "--report", str(pytest_silent))
        self.assertEqual(rc_silent, 1)
        self.assertTrue(any("R5_DUAL_SILENT_ERROR_SCAN" in f for f in data_silent["failures"]))

    # 10. @axe-core critical/serious fails vs minor/moderate warns; L3 requires axe_scanned=True
    def test_10_axe_core_serious_fail_vs_minor_warn(self) -> None:
        now = datetime.now(timezone.utc)
        pw = self.write_json(
            "pw.json",
            make_playwright_report([{"title": "checkout"}], start=now - timedelta(seconds=5)),
            mtime=now - timedelta(seconds=3),
        )
        vp = [{"width": 1280, "height": 800}, {"width": 390, "height": 844}]

        # L3 with axe_scanned=False -> FAIL
        tel_no_axe = self.write_json(
            "tel_no_axe.json",
            make_telemetry(started=now - timedelta(seconds=5), collected=now - timedelta(seconds=3), viewports_tested=vp, axe_scanned=False),
            mtime=now - timedelta(seconds=3),
        )
        rc1, d1, _ = run_audit("--mode", "web", "--tier", "l3", "--report", str(pw), "--telemetry", str(tel_no_axe))
        self.assertEqual(rc1, 1)
        self.assertTrue(any("R9_A11Y_CRITICAL_SERIOUS" in f for f in d1["failures"]))

        # Serious violation -> FAIL
        tel_serious = self.write_json(
            "tel_serious.json",
            make_telemetry(
                started=now - timedelta(seconds=5),
                collected=now - timedelta(seconds=3),
                viewports_tested=vp,
                axe_scanned=True,
                axe_violations=[{"id": "color-contrast", "impact": "serious", "nodes": 2}],
            ),
            mtime=now - timedelta(seconds=3),
        )
        rc2, d2, _ = run_audit("--mode", "web", "--tier", "l3", "--report", str(pw), "--telemetry", str(tel_serious))
        self.assertEqual(rc2, 1)
        self.assertTrue(any("R9_A11Y_CRITICAL_SERIOUS" in f for f in d2["failures"]))

        # Minor violation only -> PASS with warning
        tel_minor = self.write_json(
            "tel_minor.json",
            make_telemetry(
                started=now - timedelta(seconds=5),
                collected=now - timedelta(seconds=3),
                viewports_tested=vp,
                axe_scanned=True,
                axe_violations=[{"id": "region", "impact": "minor", "nodes": 1}],
            ),
            mtime=now - timedelta(seconds=3),
        )
        rc3, d3, _ = run_audit("--mode", "web", "--tier", "l3", "--report", str(pw), "--telemetry", str(tel_minor))
        self.assertEqual(rc3, 0, msg=d3)
        self.assertTrue(any("minor" in w.lower() for w in d3["warnings"]))

    # 11. Missing file, broken JSON, broken XML, XXE <!ENTITY -> exit 2 JSON, zero traceback
    def test_11_malformed_inputs_and_xxe_guard_exit_2_no_traceback(self) -> None:
        # 11a. Missing report file
        rc1, d1, _ = run_audit("--mode", "api", "--report", str(self.tmp / "nope.json"))
        self.assertEqual(rc1, 2)
        self.assertEqual(d1["status"], "error")

        # 11b. Broken JSON
        bad_json = self.write_text("broken.json", '{"stats": {bad json')
        rc2, d2, _ = run_audit("--mode", "api", "--report", str(bad_json))
        self.assertEqual(rc2, 2)
        self.assertEqual(d2["status"], "error")

        # 11c. Broken XML
        bad_xml = self.write_text("broken.xml", "<testsuite><testcase></testsuite>")
        rc3, d3, _ = run_audit("--mode", "api", "--report", str(bad_xml))
        self.assertEqual(rc3, 2)
        self.assertEqual(d3["status"], "error")

        # 11d. XXE <!DOCTYPE / <!ENTITY
        xxe_xml = self.write_text(
            "xxe.xml",
            '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            '<testsuite name="x" tests="1"><testcase name="&xxe;"/></testsuite>',
        )
        rc4, d4, _ = run_audit("--mode", "api", "--report", str(xxe_xml))
        self.assertEqual(rc4, 2)
        self.assertEqual(d4["status"], "error")
        self.assertTrue(any("DOCTYPE" in f or "ENTITY" in f for f in d4["failures"]))

    # 12. Prefix collision guard, syntax errors, CLI usage error JSON, and human output
    def test_12_prefix_collision_syntax_error_cli_error_and_human_output(self) -> None:
        now = datetime.now(timezone.utc)
        # 12a. REQ-BILL-0020 must NOT satisfy REQ-BILL-002
        spec_file = self.write_text(
            "spec.md",
            "# Billing\n\n## Requirements\n\n### Requirement: [REQ-BILL-002] Retry\nThe system SHALL retry.\n",
        )
        api_xml = self.write_text(
            "api.xml",
            f'<testsuite name="api" tests="1" timestamp="{iso(now - timedelta(seconds=5))}">'
            f'<testcase name="test_REQ_BILL_0020_other"/></testsuite>',
            mtime=now - timedelta(seconds=3),
        )
        rc_col, d_col, _ = run_audit("--mode", "api", "--report", str(api_xml), "--spec", str(spec_file))
        self.assertEqual(rc_col, 1)
        self.assertTrue(any("[REQ-BILL-002]" in f for f in d_col["failures"]))

        # 12b. Playwright top-level syntax error fails R3
        pw_syn = self.write_json(
            "pw_syn.json",
            make_playwright_report(
                [{"title": "ok"}],
                start=now - timedelta(seconds=5),
                top_errors=[{"message": "SyntaxError: Unexpected token"}],
            ),
            mtime=now - timedelta(seconds=3),
        )
        tel = self.write_json(
            "tel.json",
            make_telemetry(started=now - timedelta(seconds=5), collected=now - timedelta(seconds=3)),
            mtime=now - timedelta(seconds=3),
        )
        rc_syn, d_syn, _ = run_audit("--mode", "web", "--report", str(pw_syn), "--telemetry", str(tel))
        self.assertEqual(rc_syn, 1)
        self.assertTrue(any("R3_ZERO_UNEXPECTED_AND_FLAKY" in f for f in d_syn["failures"]))

        # 12c. CLI invalid mode still returns exit 2 JSON with zero traceback
        rc_cli, d_cli, _ = run_audit("--mode", "bogus", "--report", str(api_xml))
        self.assertEqual(rc_cli, 2)
        self.assertEqual(d_cli["status"], "error")

        # 12d. Human-readable output (without --json)
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--mode", "api", "--report", str(api_xml)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn("qa_audit.py: PASS", proc.stdout)

        # 12e. about:blank-only visited/reloaded URLs do not satisfy R6
        tel_blank = self.write_json(
            "tel_blank.json",
            make_telemetry(
                started=now - timedelta(seconds=5),
                collected=now - timedelta(seconds=3),
                visited_urls=["about:blank", ""],
                reloaded_urls=["about:blank"],
            ),
            mtime=now - timedelta(seconds=3),
        )
        pw_ok = self.write_json(
            "pw_ok.json",
            make_playwright_report([{"title": "ok"}], start=now - timedelta(seconds=5)),
            mtime=now - timedelta(seconds=3),
        )
        rc_blank, d_blank, _ = run_audit("--mode", "web", "--report", str(pw_ok), "--telemetry", str(tel_blank))
        self.assertEqual(rc_blank, 1)
        self.assertTrue(any("R6_TIER_BEHAVIOUR_FLOOR" in f for f in d_blank["failures"]))

        # 12f. Future-forged timestamps fail R7
        future_dt = now + timedelta(days=1)
        pw_future = self.write_json(
            "pw_future.json",
            make_playwright_report([{"title": "ok"}], start=future_dt),
            mtime=now - timedelta(seconds=3),
        )
        tel_future = self.write_json(
            "tel_future.json",
            make_telemetry(started=future_dt, collected=future_dt + timedelta(seconds=2)),
            mtime=now - timedelta(seconds=3),
        )
        rc_fut, d_fut, _ = run_audit("--mode", "web", "--report", str(pw_future), "--telemetry", str(tel_future))
        self.assertEqual(rc_fut, 1)
        self.assertTrue(any("R7_FRESHNESS_AND_EVIDENCE" in f and "future" in f for f in d_fut["failures"]))

    # 13. Review P1 & P2 regressions: documented allow-error, naive local JUnit timestamp,
    #     multi-file/dir telemetry merge, anti-wildcard bypasses, REQ-1-2 collision,
    #     Playwright tags & test.fail(), nested testsuite, living specs excluding changes/
    def test_13_review_regressions_p1_and_p2(self) -> None:
        now = datetime.now(timezone.utc)

        # 13a. Documented fault-injection --allow-error regex matches {url, status} AND console {text, url}
        pw_ok = self.write_json(
            "pw_ok.json",
            make_playwright_report([{"title": "[REQ-PROJ-1] retains form"}], start=now - timedelta(seconds=5)),
            mtime=now - timedelta(seconds=3),
        )
        tel_fi = self.write_json(
            "tel_fi.json",
            make_telemetry(
                started=now - timedelta(seconds=5),
                collected=now - timedelta(seconds=3),
                http_5xx=[{"url": "http://127.0.0.1:3000/api/projects", "status": 500}],
                console_errors=[{
                    "text": "Failed to load resource: the server responded with a status of 500 ()",
                    "url": "http://127.0.0.1:3000/api/projects",
                }],
            ),
            mtime=now - timedelta(seconds=3),
        )
        rc_fi, d_fi, _ = run_audit(
            "--mode", "web", "--tier", "l2b",
            "--report", str(pw_ok),
            "--telemetry", str(tel_fi),
            "--allow-error", r"/api/projects.*500::intentional 500 fault injection for form retention test",
        )
        self.assertEqual(rc_fi, 0, msg=d_fi)
        self.assertEqual(d_fi["exemptions_applied"][0]["matched_count"], 2)

        # 13b. Naive local JUnit XML timestamp (Maestro / pytest < 8.3) succeeds in any timezone
        local_ts = datetime.now().isoformat(timespec="seconds")
        maestro_naive = self.write_text(
            "maestro_naive.xml",
            f'<testsuite name="Maestro" tests="1" timestamp="{local_ts}" time="1.0"><testcase name="login"/></testsuite>',
            mtime=now,
        )
        rc_naive, d_naive, _ = run_audit("--mode", "mobile", "--report", str(maestro_naive))
        self.assertEqual(rc_naive, 0, msg=d_naive)

        # 13c. Multi-worker / multi-project telemetry directory merges Desktop + Mobile & preserves worker-1 errors
        tel_dir = self.tmp / "telemetry"
        tel_dir.mkdir()
        self.write_json(
            "telemetry/telemetry-101.json",
            make_telemetry(
                started=now - timedelta(seconds=10),
                collected=now - timedelta(seconds=6),
                viewports_tested=[{"width": 1280, "height": 800}],
                axe_scanned=True,
                console_errors=["WORKER_1_REAL_ERROR"],
            ),
            mtime=now - timedelta(seconds=6),
        )
        self.write_json(
            "telemetry/telemetry-102.json",
            make_telemetry(
                started=now - timedelta(seconds=5),
                collected=now - timedelta(seconds=2),
                viewports_tested=[{"width": 390, "height": 844}],
                axe_scanned=False,
                console_errors=[],
            ),
            mtime=now - timedelta(seconds=2),
        )
        # Worker 1 error MUST NOT be lost when Worker 2 finishes cleanly
        rc_dir_err, d_dir_err, _ = run_audit("--mode", "web", "--tier", "l3", "--report", str(pw_ok), "--telemetry", str(tel_dir))
        self.assertEqual(rc_dir_err, 1)
        self.assertTrue(any("WORKER_1_REAL_ERROR" in f for f in d_dir_err["failures"]))

        # Clean Worker 1 + Worker 2 satisfy L3 dual viewports + axe_scanned union
        self.write_json(
            "telemetry/telemetry-101.json",
            make_telemetry(
                started=now - timedelta(seconds=10),
                collected=now - timedelta(seconds=6),
                viewports_tested=[{"width": 1280, "height": 800}],
                axe_scanned=True,
            ),
            mtime=now - timedelta(seconds=6),
        )
        rc_dir_ok, d_dir_ok, _ = run_audit("--mode", "web", "--tier", "l3", "--report", str(pw_ok), "--telemetry", str(tel_dir))
        self.assertEqual(rc_dir_ok, 0, msg=d_dir_ok)

        # 13d. Anti-wildcard bypass attempts rejected with exit 2
        for bypass in [
            r"^[^_c]::bypass1",
            r".{40}::bypass2",
            r"(?!__QA)(?!completely)^.::bypass3",
            r"[\s:]::bypass4",
            r"500::too short",
        ]:
            rc_bp, d_bp, _ = run_audit(
                "--mode", "web", "--report", str(pw_ok), "--telemetry", str(tel_dir), "--allow-error", bypass,
            )
            self.assertEqual(rc_bp, 2, msg=f"Expected exit 2 for {bypass!r}, got {rc_bp}: {d_bp}")

        # 13e. REQ-PROJ-1 must NOT be satisfied by [REQ-PROJ-1-2]; Playwright native spec.tags work; test.fail() is NOT covered
        spec_root = self.tmp / "living_specs"
        self.write_text(
            "living_specs/proj/spec.md",
            "# Proj\n\n## Requirements\n\n"
            "### Requirement: [REQ-PROJ-1] Create\nThe system SHALL create.\n\n"
            "### Requirement: [REQ-PROJ-2] Tag covered\nThe system SHALL tag.\n\n"
            "### Requirement: [REQ-PROJ-3] Expected fail\nThe system SHALL work.\n",
        )
        # Unmerged change under living_specs/changes/ MUST be excluded
        self.write_text(
            "living_specs/changes/wip/specs/proj/spec.md",
            "# Proj\n\n## ADDED Requirements\n\n### Requirement: [REQ-WIP-999] Draft\nThe system SHALL draft.\n",
        )
        pw_tags = self.write_json(
            "pw_tags.json",
            {
                "suites": [{
                    "title": "proj.spec.ts",
                    "specs": [
                        {
                            "title": "[REQ-PROJ-1-2] sub requirement",
                            "tests": [{"status": "expected", "expectedStatus": "passed", "results": [{"status": "passed"}]}],
                        },
                        {
                            "title": "tagged test",
                            "tags": ["@REQ-PROJ-2"],
                            "tests": [{"status": "expected", "expectedStatus": "passed", "results": [{"status": "passed"}]}],
                        },
                        {
                            "title": "[REQ-PROJ-3] known broken test.fail",
                            "tests": [{"status": "expected", "expectedStatus": "failed", "results": [{"status": "failed"}]}],
                        },
                    ],
                }],
                "stats": {"startTime": iso(now - timedelta(seconds=5)), "duration": 100},
            },
            mtime=now - timedelta(seconds=3),
        )
        rc_t, d_t, _ = run_audit("--mode", "api", "--report", str(pw_tags), "--spec", str(spec_root))
        self.assertEqual(rc_t, 1)
        self.assertEqual(d_t["req_coverage"]["[REQ-PROJ-1]"]["status"], "uncovered")
        self.assertEqual(d_t["req_coverage"]["[REQ-PROJ-2]"]["status"], "covered")
        self.assertEqual(d_t["req_coverage"]["[REQ-PROJ-3]"]["status"], "uncovered")
        self.assertNotIn("[REQ-WIP-999]", d_t["req_coverage"])

        # 13f. Nested <testsuite> under <testsuite> root is parsed recursively
        nested_xml = self.write_text(
            "nested.xml",
            f'<testsuite name="root"><testsuite name="inner" tests="1" timestamp="{local_ts}">'
            f'<testcase name="nested ok"/></testsuite></testsuite>',
            mtime=now,
        )
        rc_nest, d_nest, _ = run_audit("--mode", "api", "--report", str(nested_xml))
        self.assertEqual(rc_nest, 0, msg=d_nest)
        self.assertEqual(d_nest["summary"]["passed"], 1)

        # 13g. Long-running suite (>2m) where browser telemetry finished early still passes R4 mtime check
        pw_long = self.write_json(
            "pw_long.json",
            make_playwright_report([{"title": "long suite"}], start=now - timedelta(minutes=5), duration_ms=295000),
            mtime=now - timedelta(seconds=2),
        )
        tel_early = self.write_json(
            "tel_early.json",
            make_telemetry(
                started=now - timedelta(minutes=5),
                collected=now - timedelta(minutes=4, seconds=30),
            ),
            mtime=now - timedelta(minutes=4, seconds=30),
        )
        rc_long, d_long, _ = run_audit("--mode", "web", "--report", str(pw_long), "--telemetry", str(tel_early))
        self.assertEqual(rc_long, 0, msg=d_long)

    # 14. Final review regressions: Pytest hierarchical REQ prefix isolation, longest-match-wins,
    #     non-capturing (?:...) allow-error, {m,n} quantifier bypass rejection, jest-junit naive UTC
    def test_14_pytest_prefix_noncapturing_quantifier_and_naive_utc(self) -> None:
        now = datetime.now(timezone.utc)

        # 14a. Pytest test_REQ_PROJ_1_2_happy_path & test_REQ_PROJ_1_2fa & test_REQ_PROJ_1_AUTH_flow
        #      must NOT credit shorter [REQ-PROJ-1]
        spec_p = self.write_text(
            "hier_spec.md",
            "# Proj\n\n## Requirements\n\n"
            "### Requirement: [REQ-PROJ-1] Parent\nThe system SHALL parent.\n\n"
            "### Requirement: [REQ-PROJ-1-2] Child numeric\nThe system SHALL child.\n\n"
            "### Requirement: [REQ-PROJ-1-AUTH] Child alpha\nThe system SHALL auth.\n",
        )
        pyt_xml = self.write_text(
            "pyt_hier.xml",
            f'<testsuite name="pytest" tests="3" timestamp="{iso(now)}">'
            f'<testcase classname="test_proj" name="test_REQ_PROJ_1_2_happy_path"/>'
            f'<testcase classname="test_proj" name="test_REQ_PROJ_1_2fa"/>'
            f'<testcase classname="test_proj" name="test_REQ_PROJ_1_AUTH_flow"/>'
            f'</testsuite>',
            mtime=now,
        )
        rc_h, d_h, _ = run_audit("--mode", "api", "--report", str(pyt_xml), "--spec", str(spec_p))
        self.assertEqual(rc_h, 1)
        self.assertEqual(d_h["req_coverage"]["[REQ-PROJ-1]"]["status"], "uncovered")
        self.assertEqual(d_h["req_coverage"]["[REQ-PROJ-1-2]"]["status"], "covered")
        self.assertEqual(d_h["req_coverage"]["[REQ-PROJ-1-AUTH]"]["status"], "covered")

        # 14b. Legitimate non-capturing (?:...) allow-error rules pass; .{42,999} quantifier bypass rejected
        pw_ok = self.write_json(
            "pw_nc.json",
            make_playwright_report([{"title": "ok"}], start=now - timedelta(seconds=5)),
            mtime=now - timedelta(seconds=3),
        )
        tel_nc = self.write_json(
            "tel_nc.json",
            make_telemetry(
                started=now - timedelta(seconds=5),
                collected=now - timedelta(seconds=3),
                http_5xx=[{"url": "http://127.0.0.1:3000/api/v2/projects", "status": 500}],
            ),
            mtime=now - timedelta(seconds=3),
        )
        rc_nc, d_nc, _ = run_audit(
            "--mode", "web", "--report", str(pw_ok), "--telemetry", str(tel_nc),
            "--allow-error", r"(?:/api/v1/projects|/api/v2/projects).*500::intentional v1/v2 fault",
        )
        self.assertEqual(rc_nc, 0, msg=d_nc)
        self.assertEqual(d_nc["exemptions_applied"][0]["matched_count"], 1)

        for quant_bypass in [r".{42,999}::quantifier bypass", r".{38,99}::quantifier bypass2", r"(?P<abcd>.)::named dot"]:
            rc_qb, d_qb, _ = run_audit(
                "--mode", "web", "--report", str(pw_ok), "--telemetry", str(tel_nc),
                "--allow-error", quant_bypass,
            )
            self.assertEqual(rc_qb, 2, msg=f"Expected exit 2 for {quant_bypass!r}, got {rc_qb}: {d_qb}")

        # 14c. jest-junit naive UTC timestamp (no Z suffix) passes in any local timezone
        naive_utc_ts = now.strftime("%Y-%m-%dT%H:%M:%S")
        jest_xml = self.write_text(
            "jest_junit.xml",
            f'<testsuite name="jest" tests="1" timestamp="{naive_utc_ts}" time="0.5"><testcase name="api ok"/></testsuite>',
            mtime=now,
        )
        rc_j, d_j, _ = run_audit("--mode", "api", "--report", str(jest_xml))
        self.assertEqual(rc_j, 0, msg=d_j)

        # 14d. Nested <testsuite> summary attributes without <testcase> do not double-count
        nested_sum = self.write_text(
            "nested_sum.xml",
            f'<testsuite name="outer" tests="1" timestamp="{naive_utc_ts}">'
            f'<testsuite name="inner" tests="1" failures="0"/></testsuite>',
            mtime=now,
        )
        rc_ns, d_ns, _ = run_audit("--mode", "api", "--report", str(nested_sum))
        self.assertEqual(rc_ns, 0, msg=d_ns)
        self.assertEqual(d_ns["summary"]["total_tests"], 1)

    # 15. Final P2 polish: branch-wise allow-error + http sentinel, network_failures URL-first,
    #     CDATA <!DOCTYPE html> non-XXE pass, mixed JUnit suite error attr, uppercase Pytest child isolation
    def test_15_final_p2_polish(self) -> None:
        now = datetime.now(timezone.utc)
        pw_ok = self.write_json(
            "pw15.json",
            make_playwright_report([{"title": "ok"}], start=now - timedelta(seconds=5)),
            mtime=now - timedelta(seconds=3),
        )
        tel_net = self.write_json(
            "tel15.json",
            make_telemetry(
                started=now - timedelta(seconds=5),
                collected=now - timedelta(seconds=3),
                network_failures=[{"url": "http://127.0.0.1:3000/api/projects", "failure": "net::ERR_FAILED"}],
            ),
            mtime=now - timedelta(seconds=3),
        )
        # 15a. network_failures formats URL-first so <url>.*<failure> matches
        rc_net, d_net, _ = run_audit(
            "--mode", "web", "--report", str(pw_ok), "--telemetry", str(tel_net),
            "--allow-error", r"/api/projects.*ERR_FAILED::intentional offline test",
        )
        self.assertEqual(rc_net, 0, msg=d_net)

        # 15b. Broad alternation, bare http, and (?#...) comment bypasses rejected with exit 2
        for bad in [
            r"zzzz|^.{35,99}$::alternation length bypass",
            r"http::bare protocol prefix",
            r"(?#aaaa).+::comment bypass",
        ]:
            rc_b, d_b, _ = run_audit(
                "--mode", "web", "--report", str(pw_ok), "--telemetry", str(tel_net),
                "--allow-error", bad,
            )
            self.assertEqual(rc_b, 2, msg=f"Expected exit 2 for {bad!r}, got {rc_b}: {d_b}")

        # 15c. CDATA <!DOCTYPE html> inside <system-out> is NOT flagged as XXE
        cdata_xml = self.write_text(
            "cdata_html.xml",
            f'<?xml version="1.0"?><testsuite name="web" tests="1" timestamp="{iso(now)}">'
            f'<testcase name="render"><system-out><![CDATA[<!DOCTYPE html><html><body>ok</body></html>]]></system-out></testcase>'
            f'</testsuite>',
            mtime=now,
        )
        rc_cd, d_cd, _ = run_audit("--mode", "api", "--report", str(cdata_xml))
        self.assertEqual(rc_cd, 0, msg=d_cd)

        # 15d. Mixed JUnit report where suite B has errors="3" and no <testcase> fails R3
        mixed_xml = self.write_text(
            "mixed.xml",
            f'<testsuites><testsuite name="a" tests="1" timestamp="{iso(now)}"><testcase name="t1"/></testsuite>'
            f'<testsuite name="b" tests="3" errors="3"/></testsuites>',
            mtime=now,
        )
        rc_mx, d_mx, _ = run_audit("--mode", "api", "--report", str(mixed_xml))
        self.assertEqual(rc_mx, 1)
        self.assertTrue(any("R3_ZERO_UNEXPECTED_AND_FLAKY" in f for f in d_mx["failures"]))

        # 15e. Even when --spec contains ONLY [REQ-PROJ-1], test_REQ_PROJ_1_AUTH_flow does not falsely cover it
        spec_parent = self.write_text(
            "parent_only.md",
            "# Proj\n\n## Requirements\n\n### Requirement: [REQ-PROJ-1] Parent\nThe system SHALL parent.\n",
        )
        pyt_child = self.write_text(
            "pyt_child.xml",
            f'<testsuite name="pytest" tests="1" timestamp="{iso(now)}">'
            f'<testcase name="test_REQ_PROJ_1_AUTH_flow"/></testsuite>',
            mtime=now,
        )
        rc_p, d_p, _ = run_audit("--mode", "api", "--report", str(pyt_child), "--spec", str(spec_parent))
        self.assertEqual(rc_p, 1)
        self.assertEqual(d_p["req_coverage"]["[REQ-PROJ-1]"]["status"], "uncovered")


if __name__ == "__main__":
    unittest.main()
