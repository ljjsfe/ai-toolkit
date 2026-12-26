#!/usr/bin/env python3
"""Tests for spec_check.py; fixtures follow the delta format shown in the spec skill."""
from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import spec_check  # noqa: E402

_MOD_RECEIPTS_TMP: tempfile.TemporaryDirectory[str] | None = None
_MOD_PREV_RECEIPTS_ENV: str | None = None


def setUpModule() -> None:
    global _MOD_RECEIPTS_TMP, _MOD_PREV_RECEIPTS_ENV
    _MOD_PREV_RECEIPTS_ENV = os.environ.get("TOOLKIT_SPEC_RECEIPTS_DIR")
    _MOD_RECEIPTS_TMP = tempfile.TemporaryDirectory(prefix="spec-check-test-receipts-")
    os.environ["TOOLKIT_SPEC_RECEIPTS_DIR"] = _MOD_RECEIPTS_TMP.name


def tearDownModule() -> None:
    global _MOD_RECEIPTS_TMP
    if _MOD_PREV_RECEIPTS_ENV is None:
        os.environ.pop("TOOLKIT_SPEC_RECEIPTS_DIR", None)
    else:
        os.environ["TOOLKIT_SPEC_RECEIPTS_DIR"] = _MOD_PREV_RECEIPTS_ENV
    if _MOD_RECEIPTS_TMP is not None:
        _MOD_RECEIPTS_TMP.cleanup()
        _MOD_RECEIPTS_TMP = None

PROPOSAL = """# Session hardening

## Why
Stolen sessions survive a password change today, which the March incident review showed attackers rely on.

## What changes
- auth-session: revoke other sessions on password change

## Non-goals
- MFA

## Decisions needing sign-off
None
"""

LIVING = """# Auth Session

## Purpose
Manages interactive user session lifecycle, rotation, and revocation across devices.

## Requirements

### Requirement: [REQ-AUTH-002] Idle session expiration
The system SHALL expire an interactive session after 12 hours of inactivity.

#### Scenario: Request within idle window extends activity timestamp
- **WHEN** an authenticated request arrives 11 hours after the prior request
- **THEN** the request succeeds and the idle window resets

#### Scenario: Idle session is rejected
- **WHEN** a request arrives 13 hours after the prior request
- **THEN** it fails with HTTP 401

### Requirement: [REQ-AUTH-003] Legacy query-string session token
The system SHALL accept a session token in the query string.

#### Scenario: Token in query string
- **WHEN** a request carries ?session=abc
- **THEN** it is authenticated

### Requirement: [REQ-AUTH-004] Login rate throttle
The system SHALL reject more than 10 login attempts per minute per account.

#### Scenario: Eleventh attempt
- **WHEN** an account makes an eleventh attempt within a minute
- **THEN** it is rejected with HTTP 429
"""

FULL_MODIFIED = """### Requirement: [REQ-AUTH-002] Idle session expiration
The system SHALL expire an interactive session after 24 hours of inactivity.

#### Scenario: Request within idle window extends activity timestamp
- **WHEN** an authenticated request arrives 23 hours after the prior request
- **THEN** the request succeeds and the idle window resets to 24 hours

#### Scenario: Idle session is rejected
- **WHEN** a request arrives 25 hours after the prior request
- **THEN** it fails with HTTP 401
"""

DELTA = """# Auth Session (Delta)

## ADDED Requirements

### Requirement: [REQ-AUTH-001] Session revocation on password change
The system SHALL revoke every active session of a user other than the initiating session when that user changes their password.

#### Scenario: Concurrent device session is rejected after password change
- **WHEN** an authenticated user changes their password from session A while session B is active
- **THEN** the next request authenticated with session B fails with HTTP 401

## MODIFIED Requirements

{modified}
## REMOVED Requirements

### Requirement: [REQ-AUTH-003] Legacy query-string session token
**Reason**: Query-string tokens leak through referrer headers.

## RENAMED Requirements

- FROM: `### Requirement: [REQ-AUTH-004] Login rate throttle`
- TO: `### Requirement: [REQ-AUTH-004] Credential-stuffing rate limit`
"""


class Fixture:
    def __init__(self, delta: str = DELTA.format(modified=FULL_MODIFIED), proposal: str = PROPOSAL,
                 living: str | None = LIVING, tasks: str | None = None) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.root = root
        self.change = root / "specs" / "changes" / "harden-sessions"
        self.specs = root / "specs"
        (self.change / "specs" / "auth-session").mkdir(parents=True)
        (self.change / "proposal.md").write_text(proposal, encoding="utf-8")
        if tasks is None:
            req_ids = sorted(set(spec_check.REQ_ID_RE.findall(delta)))
            suffix = (" " + " ".join(req_ids)) if req_ids else ""
            tasks = f"- [ ] 1.1 deliver change{suffix}\n"
        (self.change / "tasks.md").write_text(tasks, encoding="utf-8")
        (self.change / "specs" / "auth-session" / "spec.md").write_text(delta, encoding="utf-8")
        self.living = self.specs / "auth-session" / "spec.md"
        if living is not None:
            self.living.parent.mkdir(parents=True, exist_ok=True)
            self.living.write_text(living, encoding="utf-8")

    def __enter__(self) -> "Fixture":
        self._prev_receipts_dir = os.environ.get("TOOLKIT_SPEC_RECEIPTS_DIR")
        os.environ["TOOLKIT_SPEC_RECEIPTS_DIR"] = str(self.root / ".spec-receipts")
        return self

    def __exit__(self, *exc: object) -> None:
        if self._prev_receipts_dir is None:
            os.environ.pop("TOOLKIT_SPEC_RECEIPTS_DIR", None)
        else:
            os.environ["TOOLKIT_SPEC_RECEIPTS_DIR"] = self._prev_receipts_dir
        self.tmp.cleanup()


class ValidateTests(unittest.TestCase):
    def test_skill_example_is_valid(self) -> None:
        with Fixture() as f:
            errors, _ = spec_check.validate_change(f.change)
            self.assertEqual(errors, [])

    def test_format_errors_are_caught(self) -> None:
        bad = """# X (Delta)

## Notes
### Requirement: Stray requirement
The system SHALL do a thing.

## ADDED Requirements

### Requirement: No keyword
The system does a thing.

- **Scenario**: bullet scenario

### Requirement: No then
The system SHALL log in.

#### Scenario: only when
- **WHEN** a user logs in

## MODIFIED Requirements

### Requirement: No keyword
The system SHALL do it.

#### Scenario: s
- **WHEN** a **THEN** b

## RENAMED Requirements

- FROM: `### Requirement: Old`
"""
        with Fixture(delta=bad) as f:
            errors, _ = spec_check.validate_change(f.change)
        text = "\n".join(errors)
        for needle in ("not a delta section", "no SHALL or MUST", "scenario as a bullet",
                       "needs at least one", "needs both WHEN and THEN", "both ADDED and MODIFIED",
                       "no matching TO"):
            self.assertIn(needle, text)

    def test_proposal_rules(self) -> None:
        with Fixture(proposal="# P\n\n## Why\nToo short.\n") as f:
            errors, _ = spec_check.validate_change(f.change)
        text = "\n".join(errors)
        self.assertIn("## Why is", text)
        self.assertIn("## What changes", text)
        self.assertIn("Decisions needing sign-off", text)

    def test_misplaced_delta_file(self) -> None:
        with Fixture() as f:
            (f.change / "specs" / "loose.md").write_text("x", encoding="utf-8")
            errors, _ = spec_check.validate_change(f.change)
        self.assertTrue(any("ignored" in e for e in errors))

    def test_modified_must_use_new_name_after_rename(self) -> None:
        delta = DELTA.format(modified=FULL_MODIFIED.replace("[REQ-AUTH-002] Idle session expiration",
                                                            "[REQ-AUTH-004] Login rate throttle"))
        with Fixture(delta=delta) as f:
            errors, _ = spec_check.validate_change(f.change)
        self.assertTrue(any("old name" in e for e in errors), errors)


class TaskTests(unittest.TestCase):
    def check(self, text: str) -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "tasks.md"
            p.write_text(text, encoding="utf-8")
            return spec_check.check_tasks(p)

    def test_plain_bullets_count_as_zero_tasks(self) -> None:
        errors = self.check("# Tasks\n\n## 1. Revoke\n- 1.1 revoke sessions\n- 1.2 add test\n")
        self.assertEqual(len(errors), 1)
        self.assertIn("tasks.md:4: no task is a checkbox", errors[0])

    def test_bullets_inside_fences_and_comments_are_ignored(self) -> None:
        errors = self.check("<!-- - draft\n- note -->\n```\n- sample output\n```\n")
        self.assertEqual(errors, ["tasks.md: no task is a checkbox, so progress counts 0 tasks and nothing "
                                  'reads as unfinished; write each task as "- [ ] 1.1 <behaviour delivered>"'])

    def test_checkbox_variants_count(self) -> None:
        self.assertEqual(self.check("1. [ ] a\n+ [x] b\n* [~] c\n"), [])

    def test_task_in_wrong_group_and_duplicate_id(self) -> None:
        text = ("## 1. Sessions\n- [ ] 1.1 revoke\n- [ ] 2.1 misplaced\n\n"
                "## 2. Audit\n- [x] 2.1 log revocations\n- [ ] 2.1 again\n\n## Notes\n- [ ] 9.9 unnumbered group\n")
        joined = "\n".join(self.check(text))
        self.assertIn('tasks.md:3: task "2.1" sits under group 1', joined)
        self.assertIn('tasks.md:7: task ID "2.1" is duplicated (first on line 3)', joined)
        self.assertNotIn("9.9", joined)

    def test_numbered_item_without_checkbox_is_flagged(self) -> None:
        errors = self.check("## 1. Sessions\n- [x] 1.1 done\n- 1.2 still required\n2. 1.3 also required\n")
        joined = "\n".join(errors)
        self.assertIn('tasks.md:3: task "1.2" is a list item without a checkbox', joined)
        self.assertIn('tasks.md:4: task "1.3" is a list item without a checkbox', joined)
        self.assertEqual(self.check("## 1. Sessions\n- [x] 1.1 done\n- note: see design.md\n"), [])

    def test_ids_outside_numbered_groups_are_checked_for_duplicates(self) -> None:
        errors = self.check("- [ ] 1.1 first\n\n## Notes\n- [ ] 1.1 again\n")
        self.assertIn('tasks.md:4: task ID "1.1" is duplicated (first on line 1)', "\n".join(errors))

    def test_validate_reports_task_errors(self) -> None:
        with Fixture() as f:
            (f.change / "tasks.md").write_text("- revoke sessions\n", encoding="utf-8")
            errors, _ = spec_check.validate_change(f.change)
        self.assertTrue(any("no task is a checkbox" in e for e in errors), errors)


class PurposeTests(unittest.TestCase):
    def test_placeholder_rules(self) -> None:
        cases = {
            "TBD - created by archiving change x. Update Purpose after archive.": True,
            "TODO write this later": True,
            "todo: fill in": True,
            "tbd.": True,
            "Todo el flujo de sesiones de usuario.": False,
            "The retry budget is TBD pending benchmarks.": False,
            "TODOs are tracked elsewhere; this manages sessions.": False,
            "```\nTBD - example\n```\nManages sessions across devices.": False,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertIs(spec_check.purpose_is_placeholder(text.splitlines()), expected)

    def test_audit_and_validate_reject_placeholder_purpose(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "spec.md"
            p.write_text(LIVING.replace("Manages interactive", "TBD. Manages interactive"), encoding="utf-8")
            self.assertTrue(any("placeholder" in e for e in spec_check.audit_living(p)))
        delta = DELTA.format(modified=FULL_MODIFIED).split("## MODIFIED Requirements")[0].replace(
            "## ADDED", "## Purpose\nTODO\n\n## ADDED")
        with Fixture(delta=delta, living=None) as f:
            errors, _ = spec_check.validate_change(f.change)
        self.assertTrue(any("placeholder" in e for e in errors), errors)


class MergeTests(unittest.TestCase):
    def test_merge_applies_all_four_operations(self) -> None:
        with Fixture() as f:
            spec_check.merge_change(f.change, f.specs, write=True, retire=set())
            text = f.living.read_text(encoding="utf-8")
            self.assertIn("[REQ-AUTH-001] Session revocation", text)
            self.assertIn("24 hours of inactivity", text)
            self.assertIn("Idle session is rejected", text)
            self.assertNotIn("Legacy query-string", text)
            self.assertIn("Credential-stuffing rate limit", text)
            self.assertNotIn("Login rate throttle", text)
            self.assertEqual(spec_check.audit_living(f.living), [])

    def test_partial_modified_block_aborts_and_writes_nothing(self) -> None:
        partial = FULL_MODIFIED.split("#### Scenario: Idle session is rejected")[0]
        with Fixture(delta=DELTA.format(modified=partial)) as f:
            before = f.living.read_text(encoding="utf-8")
            with self.assertRaises(spec_check.MergeError) as cm:
                spec_check.merge_change(f.change, f.specs, write=True, retire=set())
            self.assertIn("Idle session is rejected", str(cm.exception))
            self.assertEqual(f.living.read_text(encoding="utf-8"), before)

    def test_marked_scenario_removal_is_allowed_and_marker_not_merged(self) -> None:
        partial = FULL_MODIFIED.split("#### Scenario: Idle session is rejected")[0].replace(
            "#### Scenario: Request within",
            "<!-- removed scenario: Idle session is rejected — covered by REQ-AUTH-001 now -->\n\n"
            "#### Scenario: Request within")
        with Fixture(delta=DELTA.format(modified=partial)) as f:
            spec_check.merge_change(f.change, f.specs, write=True, retire=set())
            text = f.living.read_text(encoding="utf-8")
        self.assertNotIn("Idle session is rejected", text)
        self.assertNotIn("removed scenario", text)
        self.assertIn("24 hours of inactivity", text)

    def test_removal_marker_needs_reason_and_existing_scenario(self) -> None:
        base = FULL_MODIFIED.split("#### Scenario: Idle session is rejected")[0]
        for marker, msg in (("<!-- removed scenario: Idle session is rejected -->", "reason"),
                            ("<!-- removed scenario: Nope — gone -->", "Nope")):
            with self.subTest(marker=marker):
                delta = DELTA.format(modified=base.replace("#### Scenario: Request", marker + "\n\n#### Scenario: Request"))
                with Fixture(delta=delta) as f:
                    with self.assertRaises(spec_check.MergeError) as cm:
                        spec_check.merge_change(f.change, f.specs, write=False, retire=set())
                self.assertIn(msg, str(cm.exception))

    def test_near_miss_header_aborts(self) -> None:
        delta = DELTA.format(modified=FULL_MODIFIED.replace("Idle session expiration", "idle  Session expiration", 1))
        with Fixture(delta=delta) as f:
            with self.assertRaises(spec_check.MergeError) as cm:
                spec_check.merge_change(f.change, f.specs, write=False, retire=set())
        self.assertIn("match it exactly", str(cm.exception))

    def test_rename_target_collision_aborts(self) -> None:
        living = LIVING.replace("[REQ-AUTH-003] Legacy query-string session token",
                                "[REQ-AUTH-004] Credential-stuffing rate limit")
        delta = DELTA.format(modified=FULL_MODIFIED).split("## REMOVED Requirements")[0] + \
            "## RENAMED Requirements\n\n- FROM: `### Requirement: [REQ-AUTH-004] Login rate throttle`\n" \
            "- TO: `### Requirement: [REQ-AUTH-004] Credential-stuffing rate limit`\n"
        with Fixture(delta=delta, living=living) as f:
            with self.assertRaises(spec_check.MergeError) as cm:
                spec_check.merge_change(f.change, f.specs, write=False, retire=set())
        self.assertIn("already exists", str(cm.exception))

    def test_all_or_nothing_across_capabilities(self) -> None:
        with Fixture() as f:
            other = f.change / "specs" / "billing" / "invoices"
            other.mkdir(parents=True)
            (other / "spec.md").write_text(
                "# Invoices (Delta)\n\n## MODIFIED Requirements\n\n### Requirement: [REQ-BILL-001] Missing\n"
                "The system SHALL x.\n\n#### Scenario: s\n- **WHEN** a\n- **THEN** b\n", encoding="utf-8")
            before = f.living.read_text(encoding="utf-8")
            with self.assertRaises(spec_check.MergeError):
                spec_check.merge_change(f.change, f.specs, write=True, retire=set())
            self.assertEqual(f.living.read_text(encoding="utf-8"), before)

    def test_retiring_a_capability_needs_explicit_flag(self) -> None:
        living = LIVING.split("### Requirement: [REQ-AUTH-003]")[0]
        delta = ("# Auth Session (Delta)\n\n## REMOVED Requirements\n\n"
                 "### Requirement: [REQ-AUTH-002] Idle session expiration\n**Reason**: moved.\n")
        with Fixture(delta=delta, living=living) as f:
            with self.assertRaises(spec_check.MergeError) as cm:
                spec_check.merge_change(f.change, f.specs, write=True, retire=set())
            self.assertIn("--retire auth-session", str(cm.exception))
            spec_check.merge_change(f.change, f.specs, write=True, retire={"auth-session"})
            self.assertFalse(f.living.exists())
            self.assertFalse(f.living.parent.exists())

    def test_p1s3_frontmatter_closing_hashes_and_four_backtick_fences(self) -> None:
        doc_text = (
            "---\n"
            "# yaml comment should not become title\n"
            "owner: platform\n"
            "---\n\n"
            "# Auth Session #\n\n"
            "## Purpose ##\n"
            "Manages sessions.\n\n"
            "## Requirements ##\n\n"
            "### Requirement: [REQ-AUTH-001] Rotate token ###\n"
            "The system SHALL rotate tokens.\n\n"
            "````markdown\n"
            "```bash\n"
            "## ADDED Requirements\n"
            "```\n"
            "````\n\n"
            "<!--\n"
            "#### Scenario: Fake commented scenario\n"
            "no when or then\n"
            "-->\n\n"
            "#### Scenario: Real rotation ####\n"
            "- **WHEN** a user refreshes\n"
            "- **THEN** a new token is issued\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "spec.md"
            p.write_text(doc_text, encoding="utf-8")
            self.assertEqual(spec_check.audit_living(p), [])
            parsed = spec_check.parse_doc(p)
            title = next((ln[2:].strip() for ln in parsed.preamble if ln.startswith("# ")), "")
            self.assertEqual(title, "Auth Session")

    def test_p1s3_audit_checks_normative_when_then_and_req_id(self) -> None:
        bad_living = (
            "# Auth\n\n## Purpose\nManages auth.\n\n## Requirements\n\n"
            "### Requirement: Missing ID and keyword\n"
            "The system checks tokens.\n\n"
            "#### Scenario: Missing then\n"
            "- **WHEN** a token arrives\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "spec.md"
            p.write_text(bad_living, encoding="utf-8")
            joined = "\n".join(spec_check.audit_living(p))
        self.assertIn("SHALL or MUST", joined)
        self.assertIn("WHEN and THEN", joined)
        self.assertIn("REQ-", joined)

    def test_p1s3_removed_requires_reason_and_global_req_id_uniqueness(self) -> None:
        no_reason = DELTA.format(modified=FULL_MODIFIED).replace("**Reason**: Query-string tokens leak through referrer headers.", "Dropped.")
        with Fixture(delta=no_reason) as f:
            errors, _ = spec_check.validate_change(f.change)
        self.assertTrue(any("Reason" in e for e in errors), errors)

        # Duplicate REQ-ID across two capabilities in one change (validate) and against existing living spec (merge)
        with Fixture() as f:
            other = f.change / "specs" / "billing"
            other.mkdir(parents=True)
            (other / "spec.md").write_text(
                "# Billing (Delta)\n\n## Purpose\nBilling.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Colliding ID\nThe system SHALL bill.\n\n"
                "#### Scenario: s\n- **WHEN** billed\n- **THEN** charged\n",
                encoding="utf-8",
            )
            errors, _ = spec_check.validate_change(f.change)
            self.assertTrue(any("REQ-AUTH-001" in e for e in errors), errors)

        # Cross-capability collision with an existing living spec during merge
        with Fixture() as f:
            existing_bill = f.specs / "billing" / "spec.md"
            existing_bill.parent.mkdir(parents=True)
            existing_bill.write_text(
                "# Billing\n\n## Purpose\nBilling.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Existing ID elsewhere\nThe system SHALL bill.\n\n"
                "#### Scenario: s\n- **WHEN** billed\n- **THEN** charged\n",
                encoding="utf-8",
            )
            with self.assertRaises(spec_check.MergeError) as cm:
                spec_check.merge_change(f.change, f.specs, write=False, retire=set())
            self.assertIn("REQ-AUTH-001", str(cm.exception))

    def test_new_capability_needs_purpose(self) -> None:
        delta = DELTA.format(modified=FULL_MODIFIED).split("## MODIFIED Requirements")[0]
        with Fixture(delta=delta, living=None) as f:
            with self.assertRaises(spec_check.MergeError) as cm:
                spec_check.merge_change(f.change, f.specs, write=False, retire=set())
            self.assertIn("## Purpose", str(cm.exception))
            f.change.joinpath("specs/auth-session/spec.md").write_text(
                delta.replace("## ADDED", "## Purpose\nManages sessions across devices.\n\n## ADDED"), encoding="utf-8")
            spec_check.merge_change(f.change, f.specs, write=True, retire=set())
            self.assertEqual(spec_check.audit_living(f.living), [])


class AuditTests(unittest.TestCase):
    def test_audit_flags_changelog_and_delta_leftovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "spec.md"
            p.write_text(LIVING + "\n## ADDED Requirements\n\nAdded in v2.3 by PR #412.\n", encoding="utf-8")
            text = "\n".join(spec_check.audit_living(p))
        self.assertIn("leftover delta header", text)
        self.assertIn("changelog", text)

    def test_dates_inside_scenarios_are_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "spec.md"
            p.write_text(LIVING.replace("arrives 13 hours", "arrives on 2026-01-02, 13 hours"), encoding="utf-8")
            self.assertEqual(spec_check.audit_living(p), [])


class CliTests(unittest.TestCase):
    def test_cli_exit_codes(self) -> None:
        with Fixture() as f, redirect_stdout(io.StringIO()):
            self.assertEqual(spec_check.main(["validate", str(f.change)]), 0)
            self.assertEqual(spec_check.main(["merge", str(f.change), "--specs", str(f.specs)]), 0)
            self.assertEqual(spec_check.main(["audit", str(f.specs)]), 0)
            (f.change / "proposal.md").write_text("# P\n", encoding="utf-8")
            self.assertEqual(spec_check.main(["validate", str(f.change)]), 1)


class ActiveHarnessKernelTests(unittest.TestCase):
    def test_init_specs_and_openspec_layouts_are_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(spec_check.main(["init", "--root", str(root)]), 0)
            self.assertTrue((root / "specs" / "index.md").is_file())
            self.assertTrue((root / "specs" / "changes").is_dir())
            (root / "specs" / "index.md").write_text("# Custom Index\n", encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                self.assertEqual(spec_check.main(["init", "--root", str(root)]), 0)
            self.assertEqual((root / "specs" / "index.md").read_text(encoding="utf-8"), "# Custom Index\n")

            root2 = root / "os_repo"
            root2.mkdir()
            with redirect_stdout(io.StringIO()):
                self.assertEqual(spec_check.main(["init", "--dir", "openspec", "--root", str(root2)]), 0)
            self.assertTrue((root2 / "openspec" / "specs" / "index.md").is_file())
            self.assertTrue((root2 / "openspec" / "changes").is_dir())

    def test_openspec_yaml_phase_skip_specs_and_aihero_tickets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            change = root / "openspec" / "changes" / "refactor-cache"
            (change / "ai-hero" / "tickets").mkdir(parents=True)
            (root / "openspec" / "config.yaml").write_text("schema: spec-driven\ncontext: python\n", encoding="utf-8")
            (change / ".openspec.yaml").write_text(
                "schema: spec-driven\nphase: approved\nskip_specs: true\n", encoding="utf-8"
            )
            (change / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            (change / "ai-hero" / "tickets" / "01-cache.md").write_text(
                "# Ticket 1\n\n- [ ] 1.1 tighten cache eviction helper\n", encoding="utf-8"
            )
            errors, _ = spec_check.validate_change(change)
            self.assertEqual(errors, [])

            # Invalid phase is an error
            (change / ".openspec.yaml").write_text("phase: yolo\nskip_specs: true\n", encoding="utf-8")
            errors, _ = spec_check.validate_change(change)
            self.assertTrue(any("phase" in e for e in errors), errors)

    def test_added_and_modified_require_req_id_as_error(self) -> None:
        no_id_delta = (
            "# Auth (Delta)\n\n## ADDED Requirements\n\n"
            "### Requirement: Missing added ID\nThe system SHALL do A.\n\n"
            "#### Scenario: s1\n- **WHEN** a\n- **THEN** b\n\n"
            "## MODIFIED Requirements\n\n"
            "### Requirement: Missing modified ID\nThe system SHALL do B.\n\n"
            "#### Scenario: s2\n- **WHEN** c\n- **THEN** d\n"
        )
        with Fixture(delta=no_id_delta, tasks="- [ ] 1.1 work\n") as f:
            errors, _ = spec_check.validate_change(f.change)
        joined = "\n".join(errors)
        self.assertIn('ADDED "Missing added ID" has no stable [REQ-...] ID', joined)
        self.assertIn('MODIFIED "Missing modified ID" has no stable [REQ-...] ID', joined)

    def test_bidirectional_req_and_dec_traceability(self) -> None:
        proposal_with_dec = PROPOSAL.replace(
            "## Decisions needing sign-off\nNone",
            "## Decisions needing sign-off\n- [x] [DEC-01] Expire sessions at 24h",
        )
        # Missing REQ-AUTH-002 in tasks + unknown REQ-GHOST-999 + unknown DEC-99
        bad_tasks = (
            "- [ ] 1.1 revoke [REQ-AUTH-001] [REQ-AUTH-003] [REQ-AUTH-004] [DEC-01]\n"
            "- [ ] 1.2 bogus refs [REQ-GHOST-999] [DEC-99]\n"
        )
        with Fixture(proposal=proposal_with_dec, tasks=bad_tasks) as f:
            errors, _ = spec_check.validate_change(f.change)
        joined = "\n".join(errors)
        self.assertIn("REQ-AUTH-002", joined)
        self.assertIn("REQ-GHOST-999", joined)
        self.assertIn("DEC-99", joined)

        # Valid full coverage passes
        good_tasks = (
            "- [ ] 1.1 revoke [REQ-AUTH-001] [REQ-AUTH-002] [DEC-01]\n"
            "- [ ] 1.2 cleanup [REQ-AUTH-003] [REQ-AUTH-004]\n"
        )
        with Fixture(proposal=proposal_with_dec, tasks=good_tasks) as f:
            errors, _ = spec_check.validate_change(f.change)
        self.assertEqual(errors, [])

    def test_require_signoff_blocks_unchecked_decisions(self) -> None:
        prop_open = PROPOSAL.replace(
            "## Decisions needing sign-off\nNone",
            "## Decisions needing sign-off\n- [ ] [DEC-01] Allow 24h idle timeout?",
        )
        with Fixture(proposal=prop_open) as f:
            errors_default, _ = spec_check.validate_change(f.change)
            self.assertEqual(errors_default, [])
            errors_strict, _ = spec_check.validate_change(f.change, require_signoff=True)
            self.assertTrue(any("DEC-01" in e for e in errors_strict), errors_strict)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(spec_check.main(["validate", str(f.change), "--require-signoff"]), 1)

            (f.change / "proposal.md").write_text(prop_open.replace("- [ ] [DEC-01]", "- [x] [DEC-01]"), encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                self.assertEqual(spec_check.main(["validate", str(f.change), "--require-signoff"]), 0)

    def test_repo_root_checks_create_modify_delete_annotations(self) -> None:
        with Fixture() as f:
            (f.root / "src").mkdir(parents=True)
            (f.root / "src" / "existing.py").write_text("x = 1\n", encoding="utf-8")
            (f.root / "src" / "old.py").write_text("y = 2\n", encoding="utf-8")
            (f.change / "design.md").write_text(
                "## File Plan\n"
                "- [Create] `src/new_file.py`\n"
                "- [Modify] `src/existing.py`\n"
                "- [Delete] `src/old.py`\n",
                encoding="utf-8",
            )
            errors, _ = spec_check.validate_change(f.change, repo_root=f.root)
            self.assertEqual(errors, [])

            # Now introduce errors: Create already exists, Modify missing, Delete missing
            (f.change / "design.md").write_text(
                "## File Plan\n"
                "- [Create] `src/existing.py`\n"
                "- [Modify] `src/missing.py`\n"
                "- [Delete] `src/gone.py`\n",
                encoding="utf-8",
            )
            errors, _ = spec_check.validate_change(f.change, repo_root=f.root)
            joined = "\n".join(errors)
            self.assertIn("src/existing.py", joined)
            self.assertIn("src/missing.py", joined)
            self.assertIn("src/gone.py", joined)

    def test_overlap_detects_collisions_across_changes_and_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            # Change A in main worktree
            ch_a = repo / "specs" / "changes" / "change-a"
            (ch_a / "specs" / "auth").mkdir(parents=True)
            (ch_a / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## ADDED Requirements\n\n### Requirement: [REQ-AUTH-010] A\n"
                "The system SHALL a.\n\n#### Scenario: s\n- **WHEN** a\n- **THEN** b\n",
                encoding="utf-8",
            )
            (ch_a / "design.md").write_text("- [Modify] `src/auth.py`\n", encoding="utf-8")

            # Change B in a second git worktree touching same capability, REQ-ID, and file
            wt = Path(tmp) / "wt-b"
            subprocess.run(["git", "worktree", "add", "-b", "feat/b", str(wt)], cwd=repo, check=True, capture_output=True)
            ch_b = wt / "specs" / "changes" / "change-b"
            (ch_b / "specs" / "auth").mkdir(parents=True)
            (ch_b / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## ADDED Requirements\n\n### Requirement: [REQ-AUTH-010] B\n"
                "The system SHALL b.\n\n#### Scenario: s\n- **WHEN** a\n- **THEN** b\n",
                encoding="utf-8",
            )
            (ch_b / "design.md").write_text("- [Modify] `src/auth.py`\n", encoding="utf-8")

            collisions = spec_check.check_overlap(repo / "specs" / "changes")
            joined = "\n".join(collisions)
            self.assertIn("auth", joined)
            self.assertIn("REQ-AUTH-010", joined)
            self.assertIn("src/auth.py", joined)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(spec_check.main(["overlap", str(repo / "specs" / "changes")]), 1)

            # Disjoint change passes
            (ch_b / "specs" / "auth" / "spec.md").unlink()
            (ch_b / "specs" / "auth").rmdir()
            (ch_b / "specs" / "billing").mkdir(parents=True)
            (ch_b / "specs" / "billing" / "spec.md").write_text(
                "# Billing (Delta)\n\n## ADDED Requirements\n\n### Requirement: [REQ-BILL-010] B\n"
                "The system SHALL b.\n\n#### Scenario: s\n- **WHEN** a\n- **THEN** b\n",
                encoding="utf-8",
            )
            (ch_b / "design.md").write_text("- [Modify] `src/billing.py`\n", encoding="utf-8")
            self.assertEqual(spec_check.check_overlap(repo / "specs" / "changes"), [])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(spec_check.main(["overlap", str(repo / "specs" / "changes")]), 0)

    def test_drift_report_detects_unfinished_unasked_and_escalate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            (repo / "src").mkdir()
            (repo / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (repo / "src" / "secret_extra.py").write_text("b = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

            change = repo / "specs" / "changes" / "feat-x"
            (change / "specs" / "auth").mkdir(parents=True)
            (change / "proposal.md").write_text(
                PROPOSAL.replace("None", "- [ ] [DEC-01] Open decision"), encoding="utf-8"
            )
            (change / "design.md").write_text(
                "- [Modify] `src/a.py`\nNote: ESCALATE to security team.\n", encoding="utf-8"
            )
            (change / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## ADDED Requirements\n\n### Requirement: [REQ-AUTH-001] A\n"
                "The system SHALL a.\n\n#### Scenario: s\n- **WHEN** a\n- **THEN** b\n",
                encoding="utf-8",
            )
            (change / "tasks.md").write_text("- [ ] 1.1 do A [REQ-AUTH-001]\n", encoding="utf-8")

            # Modify declared file AND undeclared file
            (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            (repo / "src" / "secret_extra.py").write_text("b = 2\n", encoding="utf-8")

            findings, report = spec_check.drift_report(change, git_base="HEAD", repo_root=repo)
            joined = "\n".join(findings)
            self.assertIn("DEC-01", joined)
            self.assertIn("1.1", joined)
            self.assertIn("REQ-AUTH-001", joined)
            self.assertIn("ESCALATE", joined)
            self.assertIn("UNASKED", joined)
            self.assertIn("src/secret_extra.py", joined)
            self.assertIn("## Drift Report", report)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(spec_check.main(["drift", str(change), "--git-base", "HEAD", "--repo-root", str(repo)]), 1)

            # Resolve all drift items -> clean exit 0
            (change / "proposal.md").write_text(
                PROPOSAL.replace("None", "- [x] [DEC-01] Resolved"), encoding="utf-8"
            )
            (change / "design.md").write_text("- [Modify] `src/a.py`\n", encoding="utf-8")
            (change / "tasks.md").write_text("- [x] 1.1 do A [REQ-AUTH-001]\n", encoding="utf-8")
            (repo / "src" / "secret_extra.py").write_text("b = 1\n", encoding="utf-8")
            findings, _ = spec_check.drift_report(change, git_base="HEAD", repo_root=repo)
            self.assertEqual(findings, [])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(spec_check.main(["drift", str(change), "--git-base", "HEAD", "--repo-root", str(repo)]), 0)

    def test_p1_3_legacy_idless_openspec_modified_and_audit_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            living = root / "openspec" / "specs" / "auth" / "spec.md"
            living.parent.mkdir(parents=True)
            living.write_text(
                "# Auth\n\n## Purpose\nLegacy auth.\n\n## Requirements\n\n"
                "### Requirement: Legacy Session Timeout\n"
                "The system SHALL expire sessions after 60 minutes.\n\n"
                "#### Scenario: Expires\n- **WHEN** idle 61 minutes\n- **THEN** returns 401\n",
                encoding="utf-8",
            )
            ch = root / "openspec" / "changes" / "tighten-timeout"
            (ch / "specs" / "auth").mkdir(parents=True)
            (ch / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            (ch / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## MODIFIED Requirements\n\n"
                "### Requirement: Legacy Session Timeout\n"
                "The system SHALL expire sessions after 30 minutes.\n\n"
                "#### Scenario: Expires\n- **WHEN** idle 31 minutes\n- **THEN** returns 401\n\n"
                "## ADDED Requirements\n\n"
                "### Requirement: New Audit Log [REQ-AUTH-010]\n"
                "The system SHALL log expirations.\n\n"
                "#### Scenario: Logged\n- **WHEN** a session expires\n- **THEN** an audit event is written\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("- [x] 1.1 Update timeout and add audit log [REQ-AUTH-010]\n", encoding="utf-8")

            # MODIFIED legacy ID-less header stays warning (0 errors), merge & audit both succeed!
            errors, warnings = spec_check.validate_change(ch, require_signoff=True, repo_root=root)
            self.assertEqual(errors, [], f"unexpected errors: {errors}")
            self.assertTrue(any("Legacy Session Timeout" in w for w in warnings), warnings)
            spec_check.merge_change(ch, root / "openspec" / "specs", write=True, retire=set())
            self.assertEqual(spec_check.audit_living(living), [])

    def test_p2_1_drift_credits_ticket_header_reqs_and_skips_unasked_without_design(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            (repo / "src").mkdir()
            (repo / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

            ch = repo / "specs" / "changes" / "simple-change"
            (ch / "specs" / "auth").mkdir(parents=True)
            (ch / "ai-hero" / "tickets").mkdir(parents=True)
            (ch / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            (ch / "specs" / "auth" / "spec.md").write_text(
                "# Auth\n\n## ADDED Requirements\n\n### Requirement: [REQ-AUTH-009] Header Traced\n"
                "The system SHALL work.\n\n#### Scenario: ok\n- **WHEN** called\n- **THEN** ok\n",
                encoding="utf-8",
            )
            # Ticket declares [REQ-AUTH-009] in header and checks off its task; optional design.md omitted
            (ch / "ai-hero" / "tickets" / "001-work.md").write_text(
                "# Ticket 001: Implement [REQ-AUTH-009]\n\n- [x] 1.1 Finish implementation\n",
                encoding="utf-8",
            )
            (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")

            findings, report = spec_check.drift_report(ch, git_base="HEAD", repo_root=repo)
            self.assertEqual(findings, [], f"unexpected drift: {findings}")
            self.assertIn("UNASKED", report)

    def test_p2_3_renamed_cross_prefix_requires_only_to_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ch = Path(tmp) / "specs" / "changes" / "rename-req"
            (ch / "specs" / "auth").mkdir(parents=True)
            (ch / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            (ch / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## RENAMED Requirements\n\n"
                "- FROM: `### Requirement: [REQ-OLD-001] Legacy Token`\n"
                "- TO: `### Requirement: [REQ-NEW-001] Session Token`\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("- [x] 1.1 Migrate naming for [REQ-NEW-001]\n", encoding="utf-8")
            errors, _ = spec_check.validate_change(ch, require_signoff=True)
            self.assertEqual(errors, [], f"unexpected errors: {errors}")
            findings, _ = spec_check.drift_report(ch)
            self.assertEqual(findings, [], f"unexpected drift: {findings}")

    def test_r6_parked_draft_phase_and_broad_file_plan_syntax(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            changes_root = root / "specs" / "changes"
            # 1) phase: parked and phase: draft are valid phases and skipped by overlap
            for slug, phase in (("active-a", "implementing"), ("parked-b", "parked"), ("draft-c", "draft")):
                ch = changes_root / slug
                (ch / "specs" / "auth").mkdir(parents=True)
                (ch / ".openspec.yaml").write_text(f"schema: spec-driven\nphase: {phase}\n", encoding="utf-8")
                (ch / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
                (ch / "specs" / "auth" / "spec.md").write_text(
                    "# Auth\n\n## ADDED Requirements\n\n### Requirement: [REQ-AUTH-001] Token\n"
                    "The system SHALL validate tokens.\n\n#### Scenario: ok\n- **WHEN** valid\n- **THEN** ok\n",
                    encoding="utf-8",
                )
                (ch / "tasks.md").write_text("- [ ] 1.1 Wire [REQ-AUTH-001]\n", encoding="utf-8")
                errors, _ = spec_check.validate_change(ch, require_signoff=False)
                self.assertEqual(errors, [], f"phase={phase} failed validate: {errors}")

            collisions = spec_check.check_overlap(changes_root, include_worktrees=False)
            self.assertEqual(collisions, [], f"parked/draft should be skipped by overlap: {collisions}")

            # 2) Broadened File Plan syntax + dotfile preservation + table description non-capture
            ch = changes_root / "active-a"
            (ch / "design.md").write_text(
                "# Design\n\n## File Plan\n"
                "- **[Modify]** `src/a.py`\n"
                "- `[Create]` `app/(auth)/page.tsx`\n"
                "| [Create] | `src/routes/+page.svelte` | Create landing route |\n"
                "| `src/b.py` | [Modify] | Update handler |\n"
                "- `src/c.py` — [Modify]\n"
                "- `Dockerfile` — [Create]\n"
                "- [Modify] .github/workflows/ci.yml\n",
                encoding="utf-8",
            )
            ops = {(op, path) for _, op, path in spec_check._extract_file_ops(ch)}
            self.assertEqual(
                ops,
                {
                    ("modify", "src/a.py"),
                    ("create", "app/(auth)/page.tsx"),
                    ("create", "src/routes/+page.svelte"),
                    ("modify", "src/b.py"),
                    ("modify", "src/c.py"),
                    ("create", "Dockerfile"),
                    ("modify", ".github/workflows/ci.yml"),
                },
            )

            # 3) Carbon P1-4: Task ID `1.1 [Modify] src/a.py` must NOT extract `1.1`; inline `<!--` & `- [~] [DEC-01]` caught!
            (ch / "tasks.md").write_text("- [ ] 1.1 [Modify] `src/a.py` — update logic [REQ-AUTH-001]\n", encoding="utf-8")
            (ch / "design.md").unlink()
            task_ops = {(op, path) for _, op, path in spec_check._extract_file_ops(ch)}
            self.assertEqual(task_ops, {("modify", "src/a.py")})

            (ch / "proposal.md").write_text(
                "# Feature\n\n## Why\nExplain inline `<!--` comment handling cleanly across markdown parsing paths.\n\n"
                "## What changes\n- auth: harden parser\n\n## Non-goals\n- UI\n\n"
                "## Decisions needing sign-off\n- [~] [DEC-01] Still in progress\n",
                encoding="utf-8",
            )
            errs, _ = spec_check.validate_change(ch, require_signoff=True)
            self.assertTrue(any("DEC-01" in e for e in errs), errs)

    def test_r9_checkboxless_signoff_and_merge_preserves_frontmatter_preamble(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ch = root / "specs" / "changes" / "signoff-merge"
            (ch / "specs" / "billing").mkdir(parents=True)
            (ch / "specs" / "billing" / "spec.md").write_text(
                "# Billing (Delta)\n\n## ADDED Requirements\n\n### Requirement: [REQ-BILL-002] Export\n"
                "The system SHALL export CSV.\n\n#### Scenario: export ok\n- **WHEN** requested\n- **THEN** returns CSV\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("- [x] 1.1 Implement [REQ-BILL-002]\n", encoding="utf-8")

            # Opus P1 #4: checkboxless bullet under Decisions needing sign-off MUST fail --require-signoff
            (ch / "proposal.md").write_text(
                "# Export\n\n## Why\nExport invoices cleanly for finance teams so monthly close does not require manual DB dumps.\n\n"
                "## What changes\n- billing: add CSV export\n\n## Non-goals\n- PDF\n\n"
                "## Decisions needing sign-off\n- [DEC-01] Choose CSV or XLSX (undecided)\n",
                encoding="utf-8",
            )
            errs, _ = spec_check.validate_change(ch, require_signoff=True)
            self.assertTrue(any("non-checkbox decision item" in e and "DEC-01" in e for e in errs), errs)

            # `- None` continues to pass
            (ch / "proposal.md").write_text(
                "# Export\n\n## Why\nExport invoices cleanly for finance teams so monthly close does not require manual DB dumps.\n\n"
                "## What changes\n- billing: add CSV export\n\n## Non-goals\n- PDF\n\n"
                "## Decisions needing sign-off\n- None\n",
                encoding="utf-8",
            )
            errs_none, _ = spec_check.validate_change(ch, require_signoff=True)
            self.assertEqual(errs_none, [], errs_none)

            # Opus P1 #5: merge --write preserves YAML frontmatter, title preamble, Purpose, and Requirements intro
            living_dir = root / "specs" / "billing"
            living_dir.mkdir(parents=True)
            living_spec = living_dir / "spec.md"
            living_spec.write_text(
                "---\nowner: billing-team\nstatus: living\n---\n\n"
                "# Billing Specification\n\n"
                "Top-level preamble note that must survive merge.\n\n"
                "## Purpose\n"
                "Billing owns invoicing and quota enforcement.\n\n"
                "## Requirements\n\n"
                "Requirements section intro paragraph.\n\n"
                "### Requirement: [REQ-BILL-001] Quota\n"
                "The system SHALL enforce quota.\n\n"
                "#### Scenario: over limit\n"
                "- **WHEN** usage exceeds quota\n"
                "- **THEN** returns 429\n",
                encoding="utf-8",
            )
            spec_check.merge_change(ch, root / "specs", write=True, retire=set())
            merged = living_spec.read_text(encoding="utf-8")
            self.assertTrue(merged.startswith("---\nowner: billing-team\nstatus: living\n---\n"), merged)
            self.assertIn("Top-level preamble note that must survive merge.", merged)
            self.assertIn("Billing owns invoicing and quota enforcement.", merged)
            self.assertIn("Requirements section intro paragraph.", merged)
            self.assertIn("### Requirement: [REQ-BILL-001] Quota", merged)
            self.assertIn("### Requirement: [REQ-BILL-002] Export", merged)

    def test_r10_merge_requires_signoff_and_unicode_file_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            (repo / "src").mkdir()
            (repo / "docs").mkdir()
            (repo / "src" / "计费模块.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "seed"], cwd=repo, check=True, capture_output=True)

            # 1) Opus P1-1: merge --write MUST fail on unchecked [DEC-01] and NOT write to living specs
            ch = repo / "specs" / "changes" / "zh-billing"
            (ch / "specs" / "billing").mkdir(parents=True)
            (ch / "proposal.md").write_text(
                "# Zh Billing\n\n## Why\nAdd Chinese billing settlement logic with clear audit trail and settlement docs.\n\n"
                "## What changes\n- billing: settlement\n\n## Non-goals\n- UI\n\n"
                "## Decisions needing sign-off\n- [ ] [DEC-01] Choose settlement precision\n",
                encoding="utf-8",
            )
            (ch / "specs" / "billing" / "spec.md").write_text(
                "# Billing (Delta)\n\n## Purpose\nHandle billing settlement.\n\n## ADDED Requirements\n\n### Requirement: [REQ-BILL-010] Settlement\n"
                "The system SHALL settle in cents.\n\n#### Scenario: ok\n- **WHEN** settled\n- **THEN** exact cents\n",
                encoding="utf-8",
            )
            (ch / "design.md").write_text(
                "# Design\n\n## File Plan\n"
                "- [Create] `docs/支付对账说明.md`\n"
                "- [Modify] `src/计费模块.py`\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("- [x] 1.1 Implement [REQ-BILL-010]\n", encoding="utf-8")
            with self.assertRaises(spec_check.MergeError):
                spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertFalse((repo / "specs" / "billing" / "spec.md").exists())

            # 2) Carbon P1-1: Unicode/Chinese File Plan validates cleanly with --repo-root and passes drift --git-base
            (ch / "proposal.md").write_text(
                (ch / "proposal.md").read_text(encoding="utf-8").replace("- [ ] [DEC-01]", "- [x] [DEC-01]"),
                encoding="utf-8",
            )
            errs, _ = spec_check.validate_change(ch, require_signoff=True, repo_root=repo)
            self.assertEqual(errs, [], f"unicode file plan failed validate: {errs}")
            (repo / "src" / "计费模块.py").write_text("x = 2\n", encoding="utf-8")
            (repo / "docs" / "支付对账说明.md").write_text("# 支付对账说明\n", encoding="utf-8")
            findings, _ = spec_check.drift_report(ch, git_base="HEAD", repo_root=repo)
            self.assertEqual(findings, [], f"unicode drift failed: {findings}")
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertTrue((repo / "specs" / "billing" / "spec.md").exists())

    def test_status_json_unmanaged_managed_emergency_and_worktrees(self) -> None:
        import json as _json
        with tempfile.TemporaryDirectory() as tmp:
            # 1) Unmanaged directory -> managed=False, clean exit 0
            plain = Path(tmp) / "plain"
            plain.mkdir()
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = spec_check.main(["status", "--root", str(plain), "--json"])
            self.assertEqual(rc, 0)
            payload = _json.loads(buf.getvalue())
            self.assertFalse(payload["managed"])
            self.assertFalse(payload["emergency_active"])
            self.assertEqual(payload["active_changes"], [])
            self.assertEqual(payload["overlaps"], [])

            # 2) Managed git repo with active change, open [DEC-01], partial tasks, emergency flag, and nested cwd
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            spec_check.init_specs(repo, dir_name="specs")
            ch = repo / "specs" / "changes" / "add-hud"
            (ch / "specs" / "hud").mkdir(parents=True)
            (ch / ".openspec.yaml").write_text("phase: implementing\nskip_specs: false\n", encoding="utf-8")
            (ch / "proposal.md").write_text(
                PROPOSAL.replace("None", "- [ ] [DEC-01] Pick HUD height"), encoding="utf-8"
            )
            (ch / "specs" / "hud" / "spec.md").write_text(
                "# HUD (Delta)\n\n## Purpose\nShow status.\n\n## ADDED Requirements\n\n### Requirement: [REQ-HUD-001] Bar\n"
                "The system SHALL render bar.\n\n#### Scenario: ok\n- **WHEN** opened\n- **THEN** shows bar\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text(
                "- [x] 1.1 Add status JSON [REQ-HUD-001]\n- [ ] 1.2 Render bar [REQ-HUD-001]\n",
                encoding="utf-8",
            )
            em = repo / ".harness" / "emergency"
            em.mkdir(parents=True)
            # Uncommitted or missing-expires_at emergency file MUST NOT activate emergency status (Carbon P2-2)
            (em / "001.md").write_text("---\nstatus: active\n---\nHotfix\n", encoding="utf-8")
            self.assertFalse(spec_check.repo_status(repo, include_worktrees=False)["emergency_active"])
            from datetime import datetime, timedelta, timezone
            exp_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            (em / "001.md").write_text(f"---\nstatus: active\nexpires_at: {exp_iso}\n---\nHotfix\n", encoding="utf-8")
            self.assertFalse(spec_check.repo_status(repo, include_worktrees=False)["emergency_active"])
            subprocess.run(["git", "add", str(em / "001.md")], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "human emergency"], cwd=repo, check=True, capture_output=True)

            # Also run from a nested subdirectory to verify git toplevel resolution
            sub = repo / "src" / "nested"
            sub.mkdir(parents=True)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = spec_check.main(["status", "--root", str(sub), "--json"])
            self.assertEqual(rc, 0)
            st = _json.loads(buf.getvalue())
            self.assertTrue(st["managed"])
            self.assertEqual(st["managed_dir"], "specs")
            self.assertTrue(st["emergency_active"])
            self.assertEqual(len(st["active_changes"]), 1)
            item = st["active_changes"][0]
            self.assertEqual(item["slug"], "add-hud")
            self.assertIsNone(item["worktree"])
            self.assertEqual(item["phase"], "implementing")
            self.assertFalse(item["skip_specs"])
            self.assertEqual(item["open_decisions"], 1)
            self.assertEqual(item["tasks_done"], 1)
            self.assertEqual(item["tasks_total"], 2)
            self.assertTrue(item["validate_ok"])
            self.assertEqual(item["error_count"], 0)
            self.assertEqual(st["overlaps"], [])

            # Non-existent root returns exit 2
            self.assertEqual(spec_check.main(["status", "--root", str(Path(tmp) / "nope"), "--json"]), 2)

    def test_dec01_controlled_file_plan_wildcards_and_overlap(self) -> None:
        # 1) Valid exact paths & depth >= 2 narrow globs pass validation
        with Fixture() as f:
            (f.change / "design.md").write_text(
                "# Design\n\nUse **[Modify]** in File Plan entries below.\n\n## File Plan\n"
                "- [Modify] `src/orders/*.py`\n"
                "- [Create] `pkg/sub/**`\n"
                "- [Modify] `src/billing/**/*.py`\n"
                "- [Modify] `app/(auth)/[id]/*.tsx`\n"
                "- [Create] `migrations/001_orders.sql`\n"
                "- [Modify] `Dockerfile`\n"
                "- [Modify] `.github/workflows/ci.yml`\n",
                encoding="utf-8",
            )
            errors, _ = spec_check.validate_change(f.change)
            self.assertEqual(errors, [], f"unexpected errors: {errors}")

            # Pattern matching & structural boundary wildcard refusal
            declared = {p for _, _, p in spec_check._extract_file_ops(f.change)}
            self.assertTrue(spec_check.file_plan_matches("src/orders/cart.py", declared))
            self.assertFalse(spec_check.file_plan_matches("src/orders/sub/cart.py", declared))
            self.assertFalse(spec_check.file_plan_matches("src/orders/cart.ts", declared))
            self.assertTrue(spec_check.file_plan_matches("pkg/sub/a.py", declared))
            self.assertTrue(spec_check.file_plan_matches("pkg/sub/deep/b.py", declared))
            self.assertTrue(spec_check.file_plan_matches("src/billing/a.py", declared))
            self.assertTrue(spec_check.file_plan_matches("src/billing/sub/a.py", declared))
            self.assertTrue(spec_check.file_plan_matches("app/(auth)/[id]/page.tsx", declared))
            self.assertTrue(spec_check.file_plan_matches("migrations/001_orders.sql", declared))
            # Structural boundary file MUST NOT match a wildcard like pkg/sub/**
            self.assertFalse(spec_check.file_plan_matches("pkg/sub/migrations/002.sql", declared))
            self.assertFalse(spec_check.file_plan_matches("pkg/sub/schema.sql", declared))
            self.assertFalse(spec_check.file_plan_matches("pkg/sub/Dockerfile", declared))

        # 2) Broad top-level/single-segment wildcards & structural boundary wildcards MUST fail validate
        bad_patterns = (
            "*", "**", "*.py", "src/*", "src/**", "app/**", "lib/**", "packages/**", "src/orders*/*",
            "migrations/*.sql", "db/migrations/**", "src/orders/*.sql", "db/schema.*",
            "infra/prod/*.tf", "services/api/Dockerfile*", ".github/workflows/*",
        )
        for pat in bad_patterns:
            with self.subTest(pattern=pat), Fixture() as f:
                (f.change / "design.md").write_text(f"## File Plan\n- [Modify] `{pat}`\n", encoding="utf-8")
                errors, _ = spec_check.validate_change(f.change)
                self.assertTrue(any(pat in e for e in errors), f"{pat} should be rejected, got: {errors}")

        # 3) Bidirectional overlap detection across exact paths and narrow globs
        with tempfile.TemporaryDirectory() as tmp:
            changes_root = Path(tmp) / "specs" / "changes"
            ch_a = changes_root / "change-a"
            ch_b = changes_root / "change-b"
            (ch_a / "specs" / "orders").mkdir(parents=True)
            (ch_b / "specs" / "billing").mkdir(parents=True)
            (ch_a / "design.md").write_text("- [Modify] `src/orders/*.py`\n- [Modify] `pkg/sub/**`\n", encoding="utf-8")
            (ch_b / "design.md").write_text("- [Modify] `src/orders/cart.py`\n- [Modify] `pkg/sub/nested/*.py`\n", encoding="utf-8")
            collisions = spec_check.check_overlap(changes_root, include_worktrees=False)
            joined = "\n".join(collisions)
            self.assertIn("src/orders/*.py", joined)
            self.assertIn("src/orders/cart.py", joined)
            self.assertIn("pkg/sub/**", joined)
            self.assertIn("pkg/sub/nested/*.py", joined)

            # Disjoint globs (different extensions or sibling subdirs) MUST NOT collide
            (ch_a / "design.md").write_text("- [Modify] `src/orders/*.py`\n- [Modify] `pkg/a/**`\n", encoding="utf-8")
            (ch_b / "design.md").write_text("- [Modify] `src/orders/*.ts`\n- [Modify] `src/orders/sub/**`\n- [Modify] `pkg/b/**`\n", encoding="utf-8")
            self.assertEqual(spec_check.check_overlap(changes_root, include_worktrees=False), [])

    def test_dec03_capacity_limits_age_drain_only_and_legacy_unscoped(self) -> None:
        from datetime import date

        def _make_delta(cap_prefix: str, count: int, with_purpose: bool = True) -> str:
            parts = [f"# {cap_prefix} (Delta)", ""]
            if with_purpose:
                parts += ["## Purpose", f"Handles {cap_prefix} behaviour.", ""]
            parts += ["## ADDED Requirements", ""]
            for i in range(1, count + 1):
                parts += [
                    f"### Requirement: [REQ-{cap_prefix.upper()}-{i:03d}] Rule {i}",
                    f"The system SHALL enforce rule {i}.",
                    "",
                    f"#### Scenario: s{i}",
                    f"- **WHEN** event {i} occurs",
                    f"- **THEN** rule {i} applies",
                    "",
                ]
            return "\n".join(parts)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ch = root / "specs" / "changes" / "big-orders"
            (ch / "specs" / "orders").mkdir(parents=True)
            (ch / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            # 11 reqs (>10 soft, <=24 hard) + age 8d (>7d soft, <=14d hard) -> soft warnings only, 0 errors
            (ch / "specs" / "orders" / "spec.md").write_text(_make_delta("ord", 11), encoding="utf-8")
            (ch / "tasks.md").write_text(
                "- [x] 1.1 deliver " + " ".join(f"[REQ-ORD-{i:03d}]" for i in range(1, 12)) + "\n",
                encoding="utf-8",
            )
            (ch / ".openspec.yaml").write_text("phase: implementing\ncreated: 2026-12-14\n", encoding="utf-8")
            errs, warns = spec_check.validate_change(ch, today=date(2026, 12, 22))
            self.assertEqual(errs, [], errs)
            self.assertTrue(any("11" in w for w in warns), warns)
            self.assertTrue(any("8" in w or "7" in w for w in warns), warns)

            # 25 reqs (>24 hard) on new package -> hard ERROR
            (ch / "specs" / "orders" / "spec.md").write_text(_make_delta("ord", 25), encoding="utf-8")
            (ch / "tasks.md").write_text(
                "- [x] 1.1 deliver " + " ".join(f"[REQ-ORD-{i:03d}]" for i in range(1, 26)) + "\n",
                encoding="utf-8",
            )
            errs, _ = spec_check.validate_change(ch, today=date(2026, 12, 22))
            self.assertTrue(any("24" in e and "25" in e for e in errs), errs)

            # Human max_deltas: 30 override allows 25 reqs with soft warning
            (ch / ".openspec.yaml").write_text("phase: implementing\nmax_deltas: 30\n", encoding="utf-8")
            errs, warns = spec_check.validate_change(ch, today=date(2026, 12, 22))
            self.assertEqual(errs, [], errs)
            self.assertTrue(any("25" in w for w in warns), warns)

            # Invalid max_deltas value -> error
            (ch / ".openspec.yaml").write_text("max_deltas: nope\n", encoding="utf-8")
            errs, _ = spec_check.validate_change(ch, today=date(2026, 12, 22))
            self.assertTrue(any("max_deltas" in e for e in errs), errs)

            # 5 capabilities (>4 hard) on new package -> hard ERROR
            (ch / ".openspec.yaml").write_text("phase: planning\n", encoding="utf-8")
            (ch / "specs" / "orders" / "spec.md").write_text(_make_delta("ord", 1), encoding="utf-8")
            all_ids = ["[REQ-ORD-001]"]
            for idx, cname in enumerate(("billing", "auth", "shipping", "ledger"), 1):
                (ch / "specs" / cname).mkdir(parents=True, exist_ok=True)
                (ch / "specs" / cname / "spec.md").write_text(_make_delta(f"c{idx}", 1), encoding="utf-8")
                all_ids.append(f"[REQ-C{idx}-001]")
            (ch / "tasks.md").write_text("- [x] 1.1 deliver " + " ".join(all_ids) + "\n", encoding="utf-8")
            errs, _ = spec_check.validate_change(ch, today=date(2026, 12, 22))
            self.assertTrue(any("5" in e and "4" in e for e in errs), errs)

            # legacy_unscoped: true downgrades over-limit caps & reqs to [DRAIN-ONLY] warning; merge_change succeeds!
            (ch / ".openspec.yaml").write_text("legacy_unscoped: true\ncreated: 2026-12-01\n", encoding="utf-8")
            errs, warns = spec_check.validate_change(ch, require_signoff=True, today=date(2026, 12, 22))
            self.assertEqual(errs, [], errs)
            self.assertTrue(any("[DRAIN-ONLY]" in w for w in warns), warns)
            report = spec_check.merge_change(ch, root / "specs", write=True, retire=set())
            self.assertTrue(any("[DRAIN-ONLY]" in ln for ln in report), report)

            # Grandfathered helper checks (no magic dates, blocks agent-written meta)
            self.assertTrue(spec_check.is_grandfathered_change(ch, root, meta_written_by_agent=False))
            self.assertFalse(spec_check.is_grandfathered_change(ch, root, meta_written_by_agent=True))

            # Non-legacy package open > 14 days enters [DRAIN-ONLY] warning without blocking fixes/archive
            ch_old = root / "specs" / "changes" / "old-orders"
            (ch_old / "specs" / "refunds").mkdir(parents=True)
            (ch_old / ".openspec.yaml").write_text("created: 2026-12-01\n", encoding="utf-8")
            (ch_old / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            (ch_old / "specs" / "refunds" / "spec.md").write_text(_make_delta("ref", 1), encoding="utf-8")
            (ch_old / "tasks.md").write_text("- [x] 1.1 deliver [REQ-REF-001]\n", encoding="utf-8")
            errs_old, warns_old = spec_check.validate_change(ch_old, today=date(2026, 12, 22))
            self.assertEqual(errs_old, [], errs_old)
            self.assertTrue(any("[DRAIN-ONLY]" in w for w in warns_old), warns_old)

    def test_h3_repo_root_no_self_lock_during_implementation(self) -> None:
        with Fixture() as f:
            (f.root / "src" / "orders").mkdir(parents=True)
            (f.root / "src" / "orders" / "created_file.py").write_text("x = 1\n", encoding="utf-8")
            (f.root / "src" / "orders" / "existing.py").write_text("y = 2\n", encoding="utf-8")
            (f.change / "design.md").write_text(
                "## File Plan\n"
                "- [Create] `src/orders/created_file.py`\n"
                "- [Delete] `src/orders/already_deleted.py`\n"
                "- [Modify] `src/orders/existing.py`\n"
                "- [Modify] `src/orders/*.py`\n",
                encoding="utf-8",
            )
            # Pre-implementation (tasks_done == 0, phase planning): [Create] existing and [Delete] missing fail
            errs_pre, _ = spec_check.validate_change(f.change, repo_root=f.root)
            joined_pre = "\n".join(errs_pre)
            self.assertIn("src/orders/created_file.py", joined_pre)
            self.assertIn("src/orders/already_deleted.py", joined_pre)
            self.assertNotIn("src/orders/*.py", joined_pre)

            # Once phase enters implementing (or verified): no self-lock on Create/Delete
            (f.change / ".openspec.yaml").write_text("phase: implementing\n", encoding="utf-8")
            errs_impl, _ = spec_check.validate_change(f.change, repo_root=f.root)
            self.assertEqual(errs_impl, [], errs_impl)

            # Or once tasks_done > 0 (even without phase: implementing): no self-lock on Create/Delete
            (f.change / ".openspec.yaml").unlink()
            (f.change / "tasks.md").write_text(
                (f.change / "tasks.md").read_text(encoding="utf-8").replace("- [ ]", "- [x]"),
                encoding="utf-8",
            )
            errs_done, _ = spec_check.validate_change(f.change, repo_root=f.root)
            self.assertEqual(errs_done, [], errs_done)

    def test_h4_early_living_spec_collision_and_purpose_warning(self) -> None:
        # Target living spec already exists with [REQ-AUTH-002] Idle session expiration
        delta_purpose_and_collide = (
            "# Auth Session (Delta)\n\n"
            "## Purpose\nRedundant purpose on existing capability.\n\n"
            "## ADDED Requirements\n\n"
            "### Requirement: [REQ-AUTH-002] Duplicate ID against living\n"
            "The system SHALL collide by ID.\n\n"
            "#### Scenario: s1\n- **WHEN** called\n- **THEN** collides\n\n"
            "### Requirement: [REQ-AUTH-099] Idle session expiration\n"
            "The system SHALL collide by name.\n\n"
            "#### Scenario: s2\n- **WHEN** called\n- **THEN** collides\n"
        )
        with Fixture(delta=delta_purpose_and_collide) as f:
            errs, warns = spec_check.validate_change(f.change)
        self.assertTrue(any("## Purpose" in w for w in warns), warns)
        joined_errs = "\n".join(errs)
        self.assertIn("REQ-AUTH-002", joined_errs)
        self.assertIn("Idle session expiration", joined_errs)

    def test_drift_missing_file_plan_and_wildcard_matching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            (repo / "src" / "orders").mkdir(parents=True)
            (repo / "src" / "orders" / "cart.py").write_text("a = 1\n", encoding="utf-8")
            (repo / "src" / "orders" / "pricing.py").write_text("b = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

            ch = repo / "specs" / "changes" / "order-updates"
            (ch / "specs" / "orders").mkdir(parents=True)
            (ch / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            (ch / "specs" / "orders" / "spec.md").write_text(
                "# Orders (Delta)\n\n## Purpose\nManage orders.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-ORD-001] Pricing\nThe system SHALL price orders.\n\n"
                "#### Scenario: ok\n- **WHEN** priced\n- **THEN** returns total\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("- [x] 1.1 implement [REQ-ORD-001]\n", encoding="utf-8")

            # Two changed prod files with NO File Plan -> MISSING_FILE_PLAN
            (repo / "src" / "orders" / "cart.py").write_text("a = 2\n", encoding="utf-8")
            (repo / "src" / "orders" / "pricing.py").write_text("b = 2\n", encoding="utf-8")
            findings, _ = spec_check.drift_report(ch, git_base="HEAD", repo_root=repo)
            self.assertTrue(any("MISSING_FILE_PLAN" in item for item in findings), findings)

            # Adding narrow glob `src/orders/*.py` clears MISSING_FILE_PLAN and covers both files
            (ch / "design.md").write_text("## File Plan\n- [Modify] `src/orders/*.py`\n", encoding="utf-8")
            findings_glob, _ = spec_check.drift_report(ch, git_base="HEAD", repo_root=repo)
            self.assertEqual(findings_glob, [], findings_glob)

            # Structural boundary under src/orders/migrations/001.sql MUST STILL trigger UNASKED even with src/orders/**
            (ch / "design.md").write_text("## File Plan\n- [Modify] `src/orders/**`\n", encoding="utf-8")
            (repo / "src" / "orders" / "migrations").mkdir(parents=True)
            (repo / "src" / "orders" / "migrations" / "001.sql").write_text("SELECT 1;\n", encoding="utf-8")
            findings_struct, _ = spec_check.drift_report(ch, git_base="HEAD", repo_root=repo)
            self.assertTrue(any("UNASKED" in item and "001.sql" in item for item in findings_struct), findings_struct)

    def test_status_json_includes_capacity_age_ready_and_split_hint(self) -> None:
        from datetime import date
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            spec_check.init_specs(repo, dir_name="specs")
            ch = repo / "specs" / "changes" / "orders-v2"
            (ch / "specs" / "orders").mkdir(parents=True)
            (ch / ".openspec.yaml").write_text("phase: verified\ncreated: 2026-12-01\n", encoding="utf-8")
            (ch / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            (ch / "design.md").write_text("## File Plan\n- [Modify] `src/orders/*.py`\n", encoding="utf-8")
            (ch / "specs" / "orders" / "spec.md").write_text(
                "# Orders (Delta)\n\n## Purpose\nOrders.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-ORD-001] Create order\nThe system SHALL create orders.\n\n"
                "#### Scenario: ok\n- **WHEN** submitted\n- **THEN** created\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("- [x] 1.1 build [REQ-ORD-001]\n", encoding="utf-8")

            st = spec_check.repo_status(repo, include_worktrees=False, today=date(2026, 12, 22))
            item = st["active_changes"][0]
            self.assertEqual(item["reqs"], 1)
            self.assertEqual(item["caps"], 1)
            self.assertEqual(item["declared_files"], 1)
            self.assertEqual(item["age_days"], 21)
            self.assertTrue(item["ready_to_archive"])
            self.assertIsNotNone(item["split_hint"])
            self.assertIn("DRAIN-ONLY", str(item["split_hint"]))

    def test_redteam_p1_structural_dockerfile_globs_table_parser_and_post_merge_h4(self) -> None:
        # 1) P1-1: Dockerfile-prod is structural; *.sql* / *.tf* / schema*.prisma / *Dockerfile* rejected;
        #    overlap does NOT falsely collide glob vs exact structural boundary
        self.assertTrue(spec_check.is_structural_boundary("pkg/sub/Dockerfile-prod"))
        self.assertTrue(spec_check.is_structural_boundary("pkg/sub/Dockerfile_ci"))
        self.assertFalse(spec_check.file_plan_matches("pkg/sub/Dockerfile-prod", {"pkg/sub/**"}))
        for bad_pat in ("src/db/*.sql*", "infra/aws/*.tf*", "src/db/schema*.prisma", "deploy/app/*Dockerfile*"):
            self.assertIsNotNone(spec_check.validate_file_plan_pattern(bad_pat), bad_pat)
        self.assertFalse(spec_check.file_plan_patterns_overlap("src/orders/**", "src/orders/schema.sql"))
        self.assertFalse(spec_check.file_plan_patterns_overlap("src/orders/migrations/001.sql", "src/orders/**"))
        self.assertTrue(spec_check.file_plan_patterns_overlap("src/orders/**", "src/orders/cart.py"))

        # 2) P1-2: Bold **[Modify] src/a.py**, Markdown suffix tables with prose, italics, and backslashes
        with Fixture() as f:
            (f.root / "README.md").write_text("# hi\n", encoding="utf-8")
            (f.change / "design.md").write_text(
                "## File Plan\n"
                "| File | Action | Notes |\n"
                "|---|---|---|\n"
                "| `src/orders/pay.py` | [Modify] | e.g. retry logic |\n"
                "| `src/orders/cart.py` | [Modify] | I/O timeout |\n"
                "| [Create] | `src/routes/+page.svelte` | Create landing route |\n"
                "- **[Modify] src/orders/bold.py**\n"
                "- *[Modify]* `src/orders/refund.py`\n"
                "- [Modify] *src/orders/invoice.py*\n"
                "- `src/orders/suffix.py` — [Modify] — e.g. helper\n",
                encoding="utf-8",
            )
            ops = {(op, p) for _, op, p in spec_check._extract_file_ops(f.change)}
            self.assertEqual(
                ops,
                {
                    ("modify", "src/orders/pay.py"),
                    ("modify", "src/orders/cart.py"),
                    ("create", "src/routes/+page.svelte"),
                    ("modify", "src/orders/bold.py"),
                    ("modify", "src/orders/refund.py"),
                    ("modify", "src/orders/invoice.py"),
                    ("modify", "src/orders/suffix.py"),
                },
            )
            errs, _ = spec_check.validate_change(f.change)
            self.assertEqual(errs, [], errs)

            # Backslash traversal normalizes to README.md and is caught by --repo-root [Create] already exists
            (f.change / "design.md").write_text("- [Create] `a\\b\\..\\..\\README.md`\n", encoding="utf-8")
            errs_bs, _ = spec_check.validate_change(f.change, repo_root=f.root)
            self.assertTrue(any("README.md" in e and "already exists" in e for e in errs_bs), errs_bs)

        # 3) Opus P1 #5: Post-merge, pre-archive validate_change MUST NOT deadlock with H4 ADDED collision error
        with Fixture() as f:
            spec_check.merge_change(f.change, f.specs, write=True, retire=set())
            errs_after, warns_after = spec_check.validate_change(f.change)
            self.assertEqual(errs_after, [], f"post-merge validate deadlocked: {errs_after}")
            self.assertTrue(any("already merged" in w for w in warns_after), warns_after)
            # Idempotent re-merge dry-run succeeds cleanly with receipt, while missing receipt aborts (no double-merge)
            dry_report = spec_check.merge_change(f.change, f.specs, write=False, retire=set())
            self.assertTrue(any("dry run" in ln for ln in dry_report), dry_report)
            spec_check._delete_merge_receipt(f.change, f.specs / "auth-session" / "spec.md")
            with self.assertRaises(spec_check.MergeError):
                spec_check.merge_change(f.change, f.specs, write=False, retire=set())

        # 4) Opus P2 #5: status sees root-level changes/<slug>/ alongside specs/
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            (root / "specs" / "billing").mkdir(parents=True)
            (root / "specs" / "billing" / "spec.md").write_text(LIVING, encoding="utf-8")
            ch = root / "changes" / "root-change"
            (ch / "specs" / "orders").mkdir(parents=True)
            (ch / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            (ch / "specs" / "orders" / "spec.md").write_text(
                "# Orders\n\n## Purpose\nOrders.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-ORD-001] Order\nThe system SHALL work.\n\n"
                "#### Scenario: s\n- **WHEN** a\n- **THEN** b\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("- [ ] 1.1 do [REQ-ORD-001]\n", encoding="utf-8")
            st = spec_check.repo_status(root, include_worktrees=False)
            self.assertTrue(st["managed"])
            self.assertEqual([c["slug"] for c in st["active_changes"]], ["root-change"])

    def test_round2_redteam_p0_p1_p2_lifecycle_drift_status_and_fileplan(self) -> None:
        from datetime import date
        import os
        import unicodedata

        # 1) Opus P1-4: MODIFIED block with removal marker BEFORE scenarios + ADDED -> post-merge validate passes
        with Fixture() as f:
            (f.change / "specs" / "auth-session" / "spec.md").write_text(
                "# Auth Session (Delta)\n\n"
                "## ADDED Requirements\n\n"
                "### Requirement: [REQ-AUTH-009] Added Rule\n"
                "The system SHALL enforce added rule.\n\n"
                "#### Scenario: ok\n- **WHEN** called\n- **THEN** allowed\n\n"
                "## MODIFIED Requirements\n\n"
                "### Requirement: [REQ-AUTH-002] Idle session expiration\n"
                "The system SHALL expire an interactive session after 6 hours of inactivity.\n\n"
                "<!-- removed scenario: Idle session is rejected — replaced by sliding window -->\n\n"
                "#### Scenario: Request within idle window extends activity timestamp\n"
                "- **WHEN** an authenticated request arrives within window\n"
                "- **THEN** the request succeeds\n",
                encoding="utf-8",
            )
            (f.change / "tasks.md").write_text(
                "- [x] 1.1 deliver [REQ-AUTH-002] [REQ-AUTH-009]\n", encoding="utf-8"
            )
            spec_check.merge_change(f.change, f.specs, write=True, retire=set())
            errs, warns = spec_check.validate_change(f.change)
            self.assertEqual(errs, [], f"P1-4 deadlock: {errs}")
            self.assertTrue(any("already merged" in w for w in warns), warns)

        # 2) Carbon P0-5 + Opus P1-5 + Carbon P2-4: post-merge typo fix (statement & scenario body) + idempotent re-merge
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            (repo / "specs" / "orders").mkdir(parents=True)
            (repo / "specs" / "orders" / "spec.md").write_text(
                "# Orders\n\n## Purpose\nManage orders.\n\n## Requirements\n\n"
                "### Requirement: [REQ-ORD-000] Base\nThe system SHALL store orders.\n\n"
                "#### Scenario: base\n- **WHEN** saved\n- **THEN** persisted\n",
                encoding="utf-8",
            )
            (repo / "src" / "orders").mkdir(parents=True)
            (repo / "src" / "orders" / "cart.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests" / "test_cart.py").write_text("assert True\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            ch = repo / "specs" / "changes" / "orders-v2"
            (ch / "specs" / "orders").mkdir(parents=True)
            (ch / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            delta = ch / "specs" / "orders" / "spec.md"
            delta.write_text(
                "# Orders (Delta)\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-ORD-001] Cart\nThe system SHALL compute cart total.\n\n"
                "#### Scenario: sum\n- **WHEN** two items exist\n- **THEN** returns sum\n\n"
                "### Requirement: [REQ-ORD-002] Tax\nThe system SHALL apply tax rate.\n\n"
                "#### Scenario: taxable\n- **WHEN** taxable\n- **THEN** adds 10%\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text(
                "## File Plan\n- [Modify] `src/orders/cart.py`\n\n"
                "- [x] 1.1 implement [REQ-ORD-001] [REQ-ORD-002]\n",
                encoding="utf-8",
            )
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())

            # Edit statement typo after merge -> validate passes with resync warning & merge --write resyncs cleanly
            delta.write_text(delta.read_text(encoding="utf-8").replace("apply tax rate", "apply local tax rate"), encoding="utf-8")
            errs, warns = spec_check.validate_change(ch, require_signoff=True, repo_root=repo)
            self.assertEqual(errs, [], f"P0-5 statement typo deadlocked: {errs}")
            self.assertTrue(any("resync" in w for w in warns), warns)
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertIn("apply local tax rate", (repo / "specs" / "orders" / "spec.md").read_text(encoding="utf-8"))

            # Edit scenario WHEN/THEN body -> validate must NOT falsely say "already merged", and merge --write updates living spec!
            delta.write_text(delta.read_text(encoding="utf-8").replace("adds 10%", "adds 12%"), encoding="utf-8")
            errs_sc, warns_sc = spec_check.validate_change(ch, require_signoff=True, repo_root=repo)
            self.assertEqual(errs_sc, [], errs_sc)
            self.assertFalse(any("already merged" in w for w in warns_sc), warns_sc)
            self.assertTrue(any("resync" in w for w in warns_sc), warns_sc)
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertIn("adds 12%", (repo / "specs" / "orders" / "spec.md").read_text(encoding="utf-8"))

            # 3) Opus P1-6 + Carbon P1-3: drift --git-base excludes tests, docs, companion configs, changes/, .harness/
            (repo / "src" / "orders" / "cart.py").write_text("x = 2\n", encoding="utf-8")
            (repo / "tests" / "test_cart.py").write_text("assert 2 == 2\n", encoding="utf-8")
            (repo / "docs").mkdir()
            (repo / "docs" / "notes.md").write_text("hi\n", encoding="utf-8")
            (repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
            (repo / "changes" / "archive" / "old").mkdir(parents=True)
            (repo / "changes" / "archive" / "old" / "proposal.md").write_text("old\n", encoding="utf-8")
            findings_clean, _ = spec_check.drift_report(ch, git_base="HEAD", repo_root=repo)
            self.assertEqual(findings_clean, [], f"TDD test/doc files caused UNASKED: {findings_clean}")

            # Undeclared prod file or *.tf.json STILL triggers UNASKED
            (repo / "infra").mkdir()
            (repo / "infra" / "main.tf.json").write_text("{}\n", encoding="utf-8")
            findings_tf, _ = spec_check.drift_report(ch, git_base="HEAD", repo_root=repo)
            self.assertTrue(any("UNASKED" in x and "infra/main.tf.json" in x for x in findings_tf), findings_tf)
            self.assertTrue(spec_check.is_structural_boundary("infra/main.tf.json"))
            self.assertIsNotNone(spec_check.validate_file_plan_pattern("infra/*.tf.json"))

        # 4) Carbon P1-5 + Opus P2: empty specs/ + root changes/<slug>, multi-root openspec + root changes overlap
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            (root / "specs").mkdir(parents=True)
            ch_root = root / "changes" / "root-a"
            ch_root.mkdir(parents=True)
            (ch_root / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            (ch_root / "tasks.md").write_text("- [ ] 1.1 do\n\n## File Plan\n- [Modify] `src/shared.py`\n", encoding="utf-8")
            st1 = spec_check.repo_status(root, include_worktrees=False)
            self.assertTrue(st1["managed"])
            self.assertEqual([c["slug"] for c in st1["active_changes"]], ["root-a"])

            # Adding openspec/changes/os-b touching same file must show BOTH changes and report cross-root overlap!
            ch_os = root / "openspec" / "changes" / "os-b"
            ch_os.mkdir(parents=True)
            (ch_os / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            (ch_os / "tasks.md").write_text("- [ ] 1.1 do\n\n## File Plan\n- [Modify] `src/shared.py`\n", encoding="utf-8")
            st2 = spec_check.repo_status(root, include_worktrees=False)
            self.assertEqual({c["slug"] for c in st2["active_changes"]}, {"root-a", "os-b"})
            self.assertTrue(any("src/shared.py" in ov for ov in st2["overlaps"]), st2["overlaps"])

        # 5) Opus P2: File Plan multi-path per line, Markdown links, unbracketed table op, NFD paths, git age fallback
        with Fixture() as f:
            nfd_path = unicodedata.normalize("NFD", "src/café/order.py")
            nfc_path = unicodedata.normalize("NFC", "src/café/order.py")
            (f.change / "design.md").write_text(
                "## File Plan\n"
                "- [Modify] `src/a.py`, `src/b.py`, `src/c.py`\n"
                "- [Create] [auth module](src/auth/login.py)\n"
                f"- [Modify] `{nfd_path}`\n"
                "| File | Op | Note |\n|---|---|---|\n"
                "| `src/table_plain.py` | Modify | plain op |\n",
                encoding="utf-8",
            )
            ops = {(op, p) for _, op, p in spec_check._extract_file_ops(f.change)}
            for expected in (
                ("modify", "src/a.py"),
                ("modify", "src/b.py"),
                ("modify", "src/c.py"),
                ("create", "src/auth/login.py"),
                ("modify", nfc_path),
                ("modify", "src/table_plain.py"),
            ):
                self.assertIn(expected, ops, ops)
            self.assertTrue(spec_check.file_plan_matches(nfd_path, {nfc_path}))

        # Omitted created: falls back to git commit date so 14-day ratchet cannot be evaded
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            ch = repo / "specs" / "changes" / "old-no-created"
            (ch / "specs" / "auth").mkdir(parents=True)
            (ch / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            (ch / "specs" / "auth" / "spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] A\nThe system SHALL a.\n\n#### Scenario: s\n- **WHEN** a\n- **THEN** b\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("- [ ] 1.1 do [REQ-AUTH-001]\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            env_old = dict(os.environ, GIT_AUTHOR_DATE="2026-11-01T00:00:00Z", GIT_COMMITTER_DATE="2026-11-01T00:00:00Z")
            subprocess.run(["git", "commit", "-m", "old change"], cwd=repo, check=True, capture_output=True, env=env_old)
            cap_st = spec_check.change_capacity_status(ch, today=date(2026, 12, 22))
            self.assertIsNotNone(cap_st["age_days"])
            self.assertGreater(cap_st["age_days"], 14)
            self.assertTrue(cap_st["ratchet_locked"])

    def test_round3_opus_merge_receipts_preserve_human_edits_and_catch_orphans(self) -> None:
        # 1) Opus P0-4 (case 1): Pre-merge uncommitted human scenario in living spec MUST abort merge & preserve scenario!
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            living = repo / "specs" / "auth" / "spec.md"
            living.parent.mkdir(parents=True)
            living.write_text(
                "# Auth\n\n## Purpose\nHandle authentication.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log users in.\n\n"
                "#### Scenario: valid password\n- **WHEN** password matches\n- **THEN** session starts\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            # Human adds an uncommitted scenario to REQ-AUTH-001 BEFORE first merge
            human_scenario = (
                "\n#### Scenario: human mfa check\n- **WHEN** MFA is enabled\n- **THEN** prompt for OTP\n"
            )
            living.write_text(living.read_text(encoding="utf-8") + human_scenario, encoding="utf-8")

            ch = repo / "specs" / "changes" / "mod-login"
            (ch / "specs" / "auth").mkdir(parents=True)
            (ch / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            (ch / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## MODIFIED Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log users in with rate limits.\n\n"
                "#### Scenario: valid password\n- **WHEN** password matches\n- **THEN** session starts\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("- [x] 1.1 deliver [REQ-AUTH-001]\n", encoding="utf-8")
            with self.assertRaises(spec_check.MergeError) as ctx:
                spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertIn("drops scenario(s)", str(ctx.exception))
            self.assertIn("human mfa check", living.read_text(encoding="utf-8"))

        # 2) Opus P0-4 (cases 2 & 3) + P1-2 (committed merge + unrelated human req) + P1-3 (orphaned ADDED)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            living = repo / "specs" / "orders" / "spec.md"
            living.parent.mkdir(parents=True)
            living.write_text(
                "# Orders\n\n## Purpose\nManage orders.\n\n## Requirements\n\n"
                "### Requirement: [REQ-ORD-000] Base\nThe system SHALL store orders.\n\n"
                "#### Scenario: base\n- **WHEN** saved\n- **THEN** persisted\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            ch = repo / "specs" / "changes" / "orders-v3"
            (ch / "specs" / "orders").mkdir(parents=True)
            (ch / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            delta = ch / "specs" / "orders" / "spec.md"
            delta.write_text(
                "# Orders (Delta)\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-ORD-001] Cart\nThe system SHALL compute cart total.\n\n"
                "#### Scenario: sum\n- **WHEN** two items exist\n- **THEN** returns sum\n\n"
                "### Requirement: [REQ-ORD-002] Tax\nThe system SHALL apply tax rate.\n\n"
                "#### Scenario: taxable\n- **WHEN** taxable\n- **THEN** adds 10%\n",
                encoding="utf-8",
            )
            tasks = ch / "tasks.md"
            tasks.write_text("- [x] 1.1 deliver [REQ-ORD-001] [REQ-ORD-002]\n", encoding="utf-8")
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())

            # P1-2 case 1: Commit the merge result, then edit delta typo -> validate & re-merge MUST succeed!
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "merged orders-v3"], cwd=repo, check=True, capture_output=True)
            delta.write_text(delta.read_text(encoding="utf-8").replace("apply tax rate", "apply regional tax rate"), encoding="utf-8")
            errs_cm, warns_cm = spec_check.validate_change(ch, require_signoff=True, repo_root=repo)
            self.assertEqual(errs_cm, [], f"P1-2 committed merge deadlocked: {errs_cm}")
            self.assertTrue(any("resync" in w for w in warns_cm), warns_cm)
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertIn("apply regional tax rate", living.read_text(encoding="utf-8"))

            # P0-4 case 2 + P1-2 case 2: Human edits ## Purpose AND adds unrelated [REQ-HUM-999] in living spec
            living.write_text(
                living.read_text(encoding="utf-8").replace("Manage orders.", "Manage retail and wholesale orders.")
                + "\n### Requirement: [REQ-HUM-999] Human Rule\nThe system SHALL keep human rule.\n\n"
                "#### Scenario: human\n- **WHEN** checked\n- **THEN** kept\n",
                encoding="utf-8",
            )
            delta.write_text(delta.read_text(encoding="utf-8").replace("adds 10%", "adds 11%"), encoding="utf-8")
            errs_hyb, _ = spec_check.validate_change(ch, require_signoff=True, repo_root=repo)
            self.assertEqual(errs_hyb, [], f"P1-2 unrelated human req deadlocked: {errs_hyb}")
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            liv_txt = living.read_text(encoding="utf-8")
            self.assertIn("Manage retail and wholesale orders.", liv_txt)
            self.assertIn("[REQ-HUM-999] Human Rule", liv_txt)
            self.assertIn("adds 11%", liv_txt)

            # P1-3: Remove ADDED [REQ-ORD-002] from delta after merge -> validate MUST ERROR (not say already merged),
            # then merge --write resyncs & deletes orphan from living spec, then validate passes!
            delta.write_text(
                "# Orders (Delta)\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-ORD-001] Cart\nThe system SHALL compute cart total.\n\n"
                "#### Scenario: sum\n- **WHEN** two items exist\n- **THEN** returns sum\n",
                encoding="utf-8",
            )
            tasks.write_text("- [x] 1.1 deliver [REQ-ORD-001]\n", encoding="utf-8")
            errs_orp, warns_orp = spec_check.validate_change(ch, require_signoff=True, repo_root=repo)
            self.assertTrue(any("REQ-ORD-002" in e and "retains" in e for e in errs_orp), errs_orp)
            self.assertFalse(any("already merged" in w for w in warns_orp), warns_orp)
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertNotIn("REQ-ORD-002", living.read_text(encoding="utf-8"))
            self.assertIn("REQ-HUM-999", living.read_text(encoding="utf-8"))
            errs_after_orp, warns_after_orp = spec_check.validate_change(ch, require_signoff=True, repo_root=repo)
            self.assertEqual(errs_after_orp, [], errs_after_orp)
            self.assertTrue(any("already merged" in w for w in warns_after_orp), warns_after_orp)

            # P0-4 case 3: If human edits a block THAT OUR MERGE WROTE ([REQ-ORD-001]), re-merge MUST abort & preserve!
            living.write_text(
                living.read_text(encoding="utf-8").replace("compute cart total", "compute cart total with coupons"),
                encoding="utf-8",
            )
            delta.write_text(delta.read_text(encoding="utf-8").replace("returns sum", "returns exact sum"), encoding="utf-8")
            with self.assertRaises(spec_check.MergeError):
                spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertIn("with coupons", living.read_text(encoding="utf-8"))

        # 3) Opus P2 non-git repo: receipt fallback enables post-merge typo resync cleanly even without .git
        with Fixture() as f:
            spec_check.merge_change(f.change, f.specs, write=True, retire=set())
            delta_f = f.change / "specs" / "auth-session" / "spec.md"
            delta_f.write_text(delta_f.read_text(encoding="utf-8").replace("24 hours of inactivity", "18 hours of inactivity"), encoding="utf-8")
            errs_ng, warns_ng = spec_check.validate_change(f.change)
            self.assertEqual(errs_ng, [], errs_ng)
            self.assertTrue(any("resync" in w for w in warns_ng), warns_ng)
            spec_check.merge_change(f.change, f.specs, write=True, retire=set())
            self.assertIn("18 hours of inactivity", (f.specs / "auth-session" / "spec.md").read_text(encoding="utf-8"))

    def test_round4_brownfield_hwm_dirty_first_merge_orphan_cap_and_focused_drift(self) -> None:
        import shutil
        from datetime import date

        # 1) Carbon P0-3A: Uncommitted human body edit to existing scenario in living spec MUST abort first merge!
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            living = repo / "specs" / "auth" / "spec.md"
            living.parent.mkdir(parents=True)
            living.write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log users in.\n\n"
                "#### Scenario: valid login\n- **WHEN** valid credentials arrive\n- **THEN** return 200\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            # Human edits existing scenario body without adding a new scenario title
            living.write_text(
                living.read_text(encoding="utf-8").replace("return 200", "return 200 and emit human audit event"),
                encoding="utf-8",
            )
            ch = repo / "specs" / "changes" / "upd-login"
            (ch / "specs" / "auth").mkdir(parents=True)
            (ch / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            (ch / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## MODIFIED Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log users in with throttling.\n\n"
                "#### Scenario: valid login\n- **WHEN** valid credentials arrive\n- **THEN** return 200\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("- [x] 1.1 deliver [REQ-AUTH-001]\n", encoding="utf-8")
            with self.assertRaises(spec_check.MergeError) as ctx:
                spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertIn("uncommitted local edits", str(ctx.exception))
            self.assertIn("emit human audit event", living.read_text(encoding="utf-8"))

        # 2) Carbon P0-3B: Deleting an entire capability delta after merge -> validate errors & re-merge rolls it back!
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            ch = repo / "specs" / "changes" / "multi-cap"
            (ch / "specs" / "auth").mkdir(parents=True)
            (ch / "specs" / "billing").mkdir(parents=True)
            (ch / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            (ch / "specs" / "auth" / "spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] A\nThe system SHALL a.\n\n#### Scenario: s\n- **WHEN** a\n- **THEN** b\n",
                encoding="utf-8",
            )
            (ch / "specs" / "billing" / "spec.md").write_text(
                "# Billing\n\n## Purpose\nBilling.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-BIL-001] B\nThe system SHALL b.\n\n#### Scenario: s\n- **WHEN** a\n- **THEN** b\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("- [x] 1.1 deliver [REQ-AUTH-001] [REQ-BIL-001]\n", encoding="utf-8")
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertTrue((repo / "specs" / "billing" / "spec.md").is_file())

            # Remove billing delta completely
            shutil.rmtree(ch / "specs" / "billing")
            (ch / "tasks.md").write_text("- [x] 1.1 deliver [REQ-AUTH-001]\n", encoding="utf-8")
            errs_oc, _ = spec_check.validate_change(ch, require_signoff=True)
            self.assertTrue(any("billing" in e and "removed" in e for e in errs_oc), errs_oc)
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertFalse((repo / "specs" / "billing" / "spec.md").exists())
            errs_clean, _ = spec_check.validate_change(ch, require_signoff=True)
            self.assertEqual(errs_clean, [], errs_clean)

        # 3) Carbon Design #2, #3, #5 + Opus P1-1: Brownfield 30-req/5-cap committed package auto-[DRAIN-ONLY],
        #    1-for-1 ID swap blocked, [NO-FILE-PLAN] warnings everywhere, 3-layer focused drift, and test artifacts ignored!
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            (repo / "src" / "invoices").mkdir(parents=True)
            (repo / "src" / "invoices" / "tax.py").write_text("x = 1\n", encoding="utf-8")
            ch = repo / "specs" / "changes" / "brownfield-big"
            ch.mkdir(parents=True)
            (ch / "proposal.md").write_text(PROPOSAL, encoding="utf-8")
            caps = ("invoices", "billing", "ledger", "payouts", "reports")
            task_lines: list[str] = []
            idx_t = 1
            for cap_i, cap_name in enumerate(caps, 1):
                cdir = ch / "specs" / cap_name
                cdir.mkdir(parents=True)
                pref = cap_name[:3].upper()
                body = [f"# {cap_name.title()} (Delta)", "", "## Purpose", f"Handles {cap_name}.", "", "## ADDED Requirements", ""]
                for r_i in range(1, 7):  # 5 caps x 6 reqs = 30 reqs (>24 hard, 5 caps >4 hard)
                    rid = f"[REQ-{pref}-{r_i:03d}]"
                    body += [
                        f"### Requirement: {rid} Rule {r_i}",
                        f"The system SHALL handle {cap_name} rule {r_i}.",
                        "",
                        f"#### Scenario: s{r_i}",
                        f"- **WHEN** {cap_name} {r_i} runs",
                        f"- **THEN** succeeds",
                        "",
                    ]
                    done_mark = "x" if r_i <= 2 else " "
                    task_lines.append(f"- [{done_mark}] 1.{idx_t} implement {cap_name} {rid}")
                    idx_t += 1
                (cdir / "spec.md").write_text("\n".join(body), encoding="utf-8")
            (ch / "tasks.md").write_text("\n".join(task_lines) + "\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "historical big change"], cwd=repo, check=True, capture_output=True)

            # Auto-[DRAIN-ONLY] (no legacy_unscoped needed!) + explicit [NO-FILE-PLAN] warning
            errs_bf, warns_bf = spec_check.validate_change(ch, require_signoff=True, today=date(2026, 12, 22))
            self.assertEqual(errs_bf, [], f"brownfield committed 30-req change deadlocked: {errs_bf}")
            self.assertTrue(any("[DRAIN-ONLY]" in w for w in warns_bf), warns_bf)
            self.assertTrue(any("[NO-FILE-PLAN]" in w for w in warns_bf), warns_bf)
            st_bf = spec_check.repo_status(repo, include_worktrees=False, today=date(2026, 12, 22))
            self.assertEqual(st_bf["active_changes"][0]["file_plan_mode"], "disabled_legacy")

            # 3-layer diff-focused drift folds unrelated backlog; --full expands all
            (repo / "src" / "invoices" / "tax.py").write_text("x = 2\n", encoding="utf-8")
            # Test artifacts must NOT appear as UNASKED or production source
            for art in (".coverage", ".coverage.123", "coverage.xml", "junit.xml", "results.txt", ".DS_Store"):
                self.assertFalse(spec_check.is_production_source(art), art)
                (repo / art).write_text("tmp\n", encoding="utf-8")
            df_foc, rep_foc = spec_check.drift_report(ch, repo_root=repo, git_base="HEAD", full=False)
            self.assertIn("Scope check: DEGRADED", rep_foc)
            self.assertIn("### Active Focus Gaps", rep_foc)
            self.assertIn("REQ-INV-003", rep_foc)
            self.assertIn("BACKLOG_SUMMARY:", rep_foc)
            self.assertNotIn("UNASKED:", rep_foc)
            _, rep_full = spec_check.drift_report(ch, repo_root=repo, git_base="HEAD", full=True)
            self.assertNotIn("BACKLOG_SUMMARY:", rep_full)
            self.assertIn("REQ-REP-006", rep_full)

            # 1-for-1 ID swap (30 -> 30 replacing REQ-INV-006 with REQ-INV-999) MUST fail validate!
            inv_sp = ch / "specs" / "invoices" / "spec.md"
            orig_inv = inv_sp.read_text(encoding="utf-8")
            orig_tasks = (ch / "tasks.md").read_text(encoding="utf-8")
            inv_sp.write_text(orig_inv.replace("[REQ-INV-006]", "[REQ-INV-999]"), encoding="utf-8")
            (ch / "tasks.md").write_text(orig_tasks.replace("[REQ-INV-006]", "[REQ-INV-999]"), encoding="utf-8")
            errs_swap, _ = spec_check.validate_change(ch, require_signoff=True, today=date(2026, 12, 22))
            self.assertTrue(any("REQ-INV-999" in e and "ratchet exceeded" in e for e in errs_swap), errs_swap)
            inv_sp.write_text(orig_inv, encoding="utf-8")
            (ch / "tasks.md").write_text(orig_tasks, encoding="utf-8")

            # ESCALATE in tasks.md aborts merge_change with MergeError; phase=verified rejects uncovered REQs
            (ch / "tasks.md").write_text(orig_tasks + "\n- ESCALATE: blocker\n", encoding="utf-8")
            with self.assertRaises(spec_check.MergeError) as ctx_esc:
                spec_check.merge_change(ch, repo / "specs", write=False, retire=set())
            self.assertIn("ESCALATE", str(ctx_esc.exception))
            (ch / "tasks.md").write_text(orig_tasks, encoding="utf-8")
            (ch / ".openspec.yaml").write_text("phase: verified\n", encoding="utf-8")
            errs_ver, _ = spec_check.validate_change(ch, require_signoff=True, today=date(2026, 12, 22))
            self.assertTrue(any("phase=verified" in e for e in errs_ver), errs_ver)

    def test_round5_monorepo_parallel_merge_drift_and_learnings_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            top = Path(tmp) / "mono"
            pkg = top / "packages" / "api"
            (pkg / "specs" / "orders").mkdir(parents=True)
            (pkg / "specs" / "orders" / "spec.md").write_text(
                "# Orders\n\n## Purpose\nManage orders.\n\n## Requirements\n\n"
                "### Requirement: [REQ-ORD-001] Create\nThe system SHALL create orders.\n\n"
                "#### Scenario: ok\n- **WHEN** valid\n- **THEN** 201\n",
                encoding="utf-8",
            )
            (pkg / "src" / "orders").mkdir(parents=True)
            (pkg / "src" / "orders" / "api.py").write_text("x = 1\n", encoding="utf-8")
            (pkg / "src" / "billing").mkdir(parents=True)
            (pkg / "src" / "billing" / "inv.py").write_text("y = 1\n", encoding="utf-8")
            (pkg / "src" / "hotfix.py").write_text("h = 1\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=top, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=top, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=top, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=top, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init mono"], cwd=top, check=True, capture_output=True)

            # Two parallel approved changes inside monorepo sub-package `packages/api/`
            ch_a = pkg / "specs" / "changes" / "add-orders"
            (ch_a / "specs" / "orders").mkdir(parents=True)
            (ch_a / "proposal.md").write_text(
                "# Orders v2\n\n## Why\nAdd order cancellation endpoint so customers can cancel pending orders cleanly.\n\n"
                "## What Changes\n- Cancel orders.\n\n## Impact\n- orders\n\n"
                "## Decisions needing sign-off\n- [x] [DEC-01] Approved\n",
                encoding="utf-8",
            )
            (ch_a / "specs" / "orders" / "spec.md").write_text(
                "# Orders (Delta)\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-ORD-002] Cancel\nThe system SHALL cancel orders.\n\n"
                "#### Scenario: cancel\n- **WHEN** cancelled\n- **THEN** 200\n",
                encoding="utf-8",
            )
            (ch_a / "tasks.md").write_text(
                "## File Plan\n- [Modify] `src/orders/api.py`\n\n- [x] 1.1 cancel [REQ-ORD-002]\n",
                encoding="utf-8",
            )
            (ch_a / "learnings.md").write_text("- cue: monorepo\n  lesson: normalize prefix\n  evidence: test\n", encoding="utf-8")

            ch_b = pkg / "specs" / "changes" / "add-billing"
            (ch_b / "specs" / "billing").mkdir(parents=True)
            (ch_b / "proposal.md").write_text(
                "# Billing\n\n## Why\nAdd billing export support for finance.\n\n"
                "## What Changes\n- Billing.\n\n## Impact\n- billing\n\n"
                "## Decisions needing sign-off\n- [x] [DEC-01] Approved\n",
                encoding="utf-8",
            )
            (ch_b / "tasks.md").write_text(
                "## File Plan\n- [Modify] `src/billing/inv.py`\n\n- [ ] 1.1 billing\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=top, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add changes"], cwd=top, check=True, capture_output=True)

            # Commit 1: declared file + sibling change file + unrelated hotfix
            (pkg / "src" / "orders" / "api.py").write_text("x = 2\n", encoding="utf-8")
            (pkg / "src" / "billing" / "inv.py").write_text("y = 2\n", encoding="utf-8")
            (pkg / "src" / "hotfix.py").write_text("h = 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=top, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "impl + hotfix"], cwd=top, check=True, capture_output=True)
            # Commit 2: follow-up commit so HEAD~1 alone would miss `src/hotfix.py` (Carbon P1-3)
            (pkg / "src" / "orders" / "api.py").write_text("x = 3\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=top, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "followup api"], cwd=top, check=True, capture_output=True)

            # Drift strips `packages/api/` prefix and detects `src/hotfix.py` from change-start baseline!
            findings, rep = spec_check.drift_report(ch_a, specs_root=pkg / "specs", repo_root=pkg, auto_git=True)
            unasked = [f for f in findings if f.startswith("UNASKED:")]
            self.assertFalse(any("src/orders/api.py" in f for f in unasked), rep)
            self.assertTrue(any("src/hotfix.py" in f for f in unasked), rep)

            # Default merge succeeds (excludes sibling `add-billing`, warns on `src/hotfix.py` & `learnings.md`)
            lines_m = spec_check.merge_change(ch_a, pkg / "specs", write=False, retire=set())
            self.assertFalse(any("src/billing/inv.py" in ln for ln in lines_m), lines_m)
            self.assertTrue(any("[DRIFT]" in ln and "src/hotfix.py" in ln for ln in lines_m), lines_m)
            self.assertTrue(any("[LEARNINGS]" in ln for ln in lines_m), lines_m)

            # `--strict-drift` turns `src/hotfix.py` into a hard MergeError
            with self.assertRaises(spec_check.MergeError) as ctx_s:
                spec_check.merge_change(ch_a, pkg / "specs", write=False, retire=set(), strict_drift=True)
            self.assertIn("src/hotfix.py", str(ctx_s.exception))

    def test_round6_ephemeral_src_build_drift_folding_and_missing_proposal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "specs" / "orders").mkdir(parents=True)
            (repo / "src" / "build" / "migrations").mkdir(parents=True)
            (repo / "src" / "build" / "compiler.py").write_text("c = 1\n", encoding="utf-8")
            (repo / "src" / "build" / "migrations" / "1.sql").write_text("SELECT 1;\n", encoding="utf-8")
            (repo / "build").mkdir(parents=True)
            (repo / "build" / "tool.py").write_text("t = 1\n", encoding="utf-8")
            (repo / "src" / "invoices").mkdir(parents=True)
            (repo / "src" / "invoices" / "tax.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "src" / "sneak.py").write_text("s = 1\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            # 1) Opus P1-1: `src/build/compiler.py`, `src/build/migrations/1.sql`, and git-tracked `build/tool.py` are NOT ephemeral!
            self.assertFalse(spec_check.is_ephemeral_artifact("src/build/compiler.py", repo_root=repo))
            self.assertTrue(spec_check.is_production_source("src/build/compiler.py", repo_root=repo))
            self.assertFalse(spec_check.is_ephemeral_artifact("src/build/migrations/1.sql", repo_root=repo))
            self.assertFalse(spec_check.is_ephemeral_artifact("build/tool.py", repo_root=repo))
            self.assertTrue(spec_check.is_production_source("build/tool.py", repo_root=repo))
            self.assertTrue(spec_check.is_ephemeral_artifact("dist/bundle.js", repo_root=repo))
            self.assertTrue(spec_check.is_ephemeral_artifact("packages/web/dist/app.js", repo_root=repo))

            # 2) Carbon P1-2 / Opus P2-1: Large 30-req brownfield change auto-folds unrelated backlog WITHOUT passing --git-base!
            ch = repo / "specs" / "changes" / "mega-30"
            ch.mkdir(parents=True)
            (ch / "proposal.md").write_text(
                "# Mega 30\n\n## Why\nLegacy brownfield migration across invoices, billing, reporting, and shipping services.\n\n"
                "## What Changes\n- Drain legacy.\n\n## Impact\n- all\n\n## Decisions needing sign-off\n- [x] [DEC-01] ok\n",
                encoding="utf-8",
            )
            task_lines = []
            for cap, pref in (("invoices", "INV"), ("billing", "BIL"), ("reporting", "REP"), ("shipping", "SHP"), ("ledger", "LED")):
                (ch / "specs" / cap).mkdir(parents=True)
                blocks = [f"# {cap.title()} (Delta)\n\n## Purpose\nManage {cap}.\n\n## ADDED Requirements\n"]
                for i in range(1, 7):
                    rid = f"REQ-{pref}-{i:03d}"
                    blocks.append(f"### Requirement: [{rid}] {cap} {i}\nThe system SHALL handle {cap} {i}.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n")
                    task_lines.append(f"- [ ] {i}.1 deliver [{rid}]")
                (ch / "specs" / cap / "spec.md").write_text("\n".join(blocks), encoding="utf-8")
            (ch / "tasks.md").write_text("\n".join(task_lines) + "\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add mega-30"], cwd=repo, check=True, capture_output=True)
            (repo / "src" / "invoices" / "tax.py").write_text("x = 2\n", encoding="utf-8")
            _, rep_auto = spec_check.drift_report(ch, specs_root=repo / "specs", repo_root=repo, auto_git=True, full=False)
            _, rep_full = spec_check.drift_report(ch, specs_root=repo / "specs", repo_root=repo, auto_git=True, full=True)
            self.assertIn("BACKLOG_SUMMARY:", rep_auto, rep_auto)
            self.assertIn("REQ-INV-001", rep_auto)
            self.assertNotIn("REQ-LED-006", rep_auto)
            self.assertLess(len(rep_auto.splitlines()), len(rep_full.splitlines()))

            # 3) Carbon P1-3 / Opus P2-2: Dir without `proposal.md` MUST NOT pollute `_approved_sibling_declared_files`!
            half = repo / "specs" / "changes" / "half-baked"
            half.mkdir(parents=True)
            (half / "tasks.md").write_text("## File Plan\n- [Modify] `src/sneak.py`\n\n- [ ] 1.1 sneak\n", encoding="utf-8")
            self.assertNotIn("src/sneak.py", spec_check._approved_sibling_declared_files(ch, repo))

    def test_round7_carbon_p0_modified_resync_preserves_human_edits_and_env_example(self) -> None:
        # Carbon P2-2 & 83675be P1-2/P2-2: .env.example, lockfiles, snapshots, and non-source fixtures are non-prod; src/fixtures/*.py IS prod
        for fn in (
            ".env.example", ".env.sample", ".env.template", "composer.lock", "flake.lock",
            "Package.resolved", "packages.lock.json", "gradle.lockfile", "npm-shrinkwrap.json",
            "go.work.sum", ".terraform.lock.hcl", "src/snapshots/app__a.snap",
            "fixtures/seed.py", "tests/fixtures/seed.py",
        ):
            self.assertFalse(spec_check.is_production_source(fn, allow_companion_configs=True), fn)
        self.assertTrue(spec_check.is_production_source("src/fixtures/helper.py"))
        self.assertTrue(spec_check.is_production_source("packages/api/src/fixtures/helper.py"))

        # Carbon P0-1: MODIFIED delta merged once (receipt exists), then human edits living spec -> 2nd merge MUST abort & preserve!
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "specs" / "auth").mkdir(parents=True)
            living = repo / "specs" / "auth" / "spec.md"
            living.write_text(
                "# Auth\n\n## Purpose\nAuth cap.\n\n## Requirements\n\n"
                "### Requirement: [REQ-A-001] Login\nThe system SHALL login.\n\n"
                "#### Scenario: S\n- **WHEN** login\n- **THEN** token\n",
                encoding="utf-8",
            )
            ch = repo / "specs" / "changes" / "c1"
            (ch / "specs" / "auth").mkdir(parents=True)
            (ch / "proposal.md").write_text(
                "# P\n\n## Why\n" + "A" * 60 + "\n\n## What changes\n- X\n\n## Non-goals\n- Y\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok.\n",
                encoding="utf-8",
            )
            (ch / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## MODIFIED Requirements\n\n"
                "### Requirement: [REQ-A-001] Login\nThe system SHALL login v2 `[DEC-01]`.\n\n"
                "#### Scenario: S\n- **WHEN** login\n- **THEN** v2 token\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("# Tasks\n\n## 1. S\n- [x] 1.1 S [REQ-A-001] [DEC-01]\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertIn("v2 token", living.read_text(encoding="utf-8"))
            # Human edits merged block directly (both uncommitted and committed must be protected!)
            living.write_text(living.read_text(encoding="utf-8").replace("v2 token", "HUMAN_DIRECT_FIX"), encoding="utf-8")
            with self.assertRaises(spec_check.MergeError) as ctx_h:
                spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertIn("human edits", str(ctx_h.exception))
            self.assertIn("HUMAN_DIRECT_FIX", living.read_text(encoding="utf-8"))

    def test_round8_archive_root_restore_slug_reuse_and_drift_folding(self) -> None:
        import shutil

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "specs" / "auth").mkdir(parents=True)
            living = repo / "specs" / "auth" / "spec.md"
            living.write_text(
                "# Auth\n\n## Purpose\nAuth cap.\n\n## Requirements\n\n"
                "### Requirement: [REQ-A-001] Login\nThe system SHALL login.\n\n"
                "#### Scenario: S\n- **WHEN** login\n- **THEN** token\n",
                encoding="utf-8",
            )
            (repo / "src" / "invoices").mkdir(parents=True)
            (repo / "src" / "invoices" / "tax.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "src" / "billing").mkdir(parents=True)
            (repo / "src" / "billing" / "inv.py").write_text("y = 1\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            # 1) Carbon P1-1 / Opus P1-6: archived change WITH `specs/<cap>/spec.md` is NEVER treated as managed repo root!
            arch = repo / "specs" / "changes" / "archive" / "2026-01-01-old"
            (arch / "specs" / "auth").mkdir(parents=True)
            (arch / "specs" / "auth" / "spec.md").write_text("# Old\n", encoding="utf-8")
            self.assertFalse(spec_check.is_managed_repo(arch))
            self.assertFalse(spec_check.is_managed_repo(repo / "specs" / "changes" / "archive"))
            self.assertEqual(spec_check.find_managed_root(arch / "specs" / "auth" / "spec.md"), repo.resolve())

            # 2) Opus P1-5 & P2 #6: `git restore` living spec after merge -> clean re-merge succeeds;
            #    human edit on merged ADDED block -> validate reports clear `human edits` error (not `use MODIFIED instead`)!
            ch = repo / "specs" / "changes" / "c1"
            (ch / "specs" / "auth").mkdir(parents=True)
            (ch / "proposal.md").write_text(
                "# P\n\n## Why\n" + "A" * 60 + "\n\n## What changes\n- X\n\n## Non-goals\n- Y\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok.\n",
                encoding="utf-8",
            )
            (ch / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-A-002] MFA\nThe system SHALL check MFA.\n\n"
                "#### Scenario: otp\n- **WHEN** otp sent\n- **THEN** verified\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("- [x] 1.1 deliver [REQ-A-002]\n", encoding="utf-8")
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertIn("[REQ-A-002]", living.read_text(encoding="utf-8"))

            # Human edits merged ADDED block directly -> validate reports `human edits` (Opus P2 #6)
            living.write_text(living.read_text(encoding="utf-8").replace("verified", "HUMAN_OTP"), encoding="utf-8")
            errs_he, _ = spec_check.validate_change(ch, require_signoff=True, repo_root=repo)
            self.assertTrue(any("human edits" in e for e in errs_he), errs_he)
            self.assertFalse(any("use MODIFIED instead" in e for e in errs_he), errs_he)

            # `git checkout -- specs/auth/spec.md` restores living spec to pre-merge base -> clean re-merge succeeds (Opus P1-5)!
            subprocess.run(["git", "checkout", "--", "specs/auth/spec.md"], cwd=repo, check=True, capture_output=True)
            errs_r, _ = spec_check.validate_change(ch, require_signoff=True, repo_root=repo)
            self.assertEqual(errs_r, [], errs_r)
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertIn("[REQ-A-002]", living.read_text(encoding="utf-8"))

            # 3) Opus P1-9: Archive `c1` and reuse slug `c1` with new `[REQ-A-003]` -> stale receipt invalidated, `[REQ-A-002]` preserved!
            shutil.move(str(ch), str(repo / "specs" / "changes" / "archive" / "2026-12-22-c1"))
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "archived c1"], cwd=repo, check=True, capture_output=True)

            ch_new = repo / "specs" / "changes" / "c1"
            (ch_new / "specs" / "auth").mkdir(parents=True)
            (ch_new / "proposal.md").write_text(
                "# P2\n\n## Why\n" + "B" * 60 + "\n\n## What changes\n- Y\n\n## Non-goals\n- Z\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok.\n",
                encoding="utf-8",
            )
            (ch_new / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-A-003] WebAuthn\nThe system SHALL allow passkeys.\n\n"
                "#### Scenario: passkey\n- **WHEN** passkey ok\n- **THEN** signed in\n",
                encoding="utf-8",
            )
            (ch_new / "tasks.md").write_text("- [x] 1.1 deliver [REQ-A-003]\n", encoding="utf-8")
            spec_check.merge_change(ch_new, repo / "specs", write=True, retire=set())
            liv_reused = living.read_text(encoding="utf-8")
            self.assertIn("[REQ-A-002]", liv_reused)
            self.assertIn("[REQ-A-003]", liv_reused)
            shutil.rmtree(ch_new)

            # 4) Carbon P2-2: Editing `tasks.md` still folds unrelated backlog, and CLI `drift` excludes approved sibling File Plans!
            ch_big = repo / "specs" / "changes" / "big-fold"
            ch_big.mkdir(parents=True)
            (ch_big / "proposal.md").write_text(
                "# Big\n\n## Why\n" + "C" * 60 + "\n\n## What changes\n- Big\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok.\n",
                encoding="utf-8",
            )
            t_lines = ["## File Plan", "- [Modify] `src/invoices/tax.py`", ""]
            for cap, pref in (("invoices", "INV"), ("reporting", "REP"), ("shipping", "SHP"), ("ledger", "LED"), ("audit", "AUD")):
                (ch_big / "specs" / cap).mkdir(parents=True)
                blocks = [f"# {cap.title()} (Delta)\n\n## Purpose\nManage {cap}.\n\n## ADDED Requirements\n"]
                for i in range(1, 7):
                    rid = f"REQ-{pref}-{i:03d}"
                    blocks.append(f"### Requirement: [{rid}] {cap} {i}\nThe system SHALL handle {cap} {i}.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n")
                    t_lines.append(f"- [ ] {i}.1 deliver [{rid}]")
                (ch_big / "specs" / cap / "spec.md").write_text("\n".join(blocks), encoding="utf-8")
            (ch_big / "tasks.md").write_text("\n".join(t_lines) + "\n", encoding="utf-8")

            ch_sib = repo / "specs" / "changes" / "sib-billing"
            ch_sib.mkdir(parents=True)
            (ch_sib / "proposal.md").write_text(
                "# Sib\n\n## Why\n" + "D" * 60 + "\n\n## What changes\n- Sib\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok.\n",
                encoding="utf-8",
            )
            (ch_sib / "tasks.md").write_text("## File Plan\n- [Modify] `src/billing/inv.py`\n\n- [ ] 1.1 work\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add big and sib"], cwd=repo, check=True, capture_output=True)

            # Edit BOTH tasks.md (check 1 item) AND src/invoices/tax.py AND sibling's src/billing/inv.py
            (ch_big / "tasks.md").write_text(
                (ch_big / "tasks.md").read_text(encoding="utf-8").replace("- [ ] 1.1 deliver [REQ-INV-001]", "- [x] 1.1 deliver [REQ-INV-001]", 1),
                encoding="utf-8",
            )
            (repo / "src" / "invoices" / "tax.py").write_text("x = 2\n", encoding="utf-8")
            (repo / "src" / "billing" / "inv.py").write_text("y = 2\n", encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, str(Path(spec_check.__file__)), "drift", str(ch_big), "--specs", str(repo / "specs")],
                cwd=repo, text=True, capture_output=True, check=False,
            )
            self.assertIn("BACKLOG_SUMMARY:", proc.stdout, proc.stdout)
            self.assertNotIn("REQ-AUD-006", proc.stdout)
            self.assertNotIn("src/billing/inv.py", proc.stdout, f"CLI drift failed to exclude sibling File Plan: {proc.stdout}")

    def test_round9_slug_reuse_age_restore_resync_drift_stopwords_worktree_and_hud(self) -> None:
        import os
        import shutil

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "specs" / "auth").mkdir(parents=True)
            (repo / "src" / "cap_1").mkdir(parents=True)
            (repo / "src" / "cap_1" / "handler.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "src" / "app.py").write_text("a = 1\n", encoding="utf-8")
            living = repo / "specs" / "auth" / "spec.md"
            living.write_text(
                "# Auth\n\n## Purpose\nAuth cap.\n\n## Requirements\n\n"
                "### Requirement: [REQ-A-001] Login\nThe system SHALL login.\n\n"
                "#### Scenario: ok\n- **WHEN** login\n- **THEN** ok\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)

            # 1) Carbon P1-1: Archived >14d change slug reused as brand-new uncommitted change MUST NOT enter [DRAIN-ONLY]
            old_ch = repo / "specs" / "changes" / "reuse-slug"
            (old_ch / "specs" / "auth").mkdir(parents=True)
            (old_ch / "proposal.md").write_text(
                "# Old\n\n## Why\n" + "O" * 60 + "\n\n## What changes\n- Old\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok\n",
                encoding="utf-8",
            )
            (old_ch / "tasks.md").write_text("- [x] 1.1 old\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            old_env = dict(os.environ, GIT_AUTHOR_DATE="2020-01-01T00:00:00Z", GIT_COMMITTER_DATE="2020-01-01T00:00:00Z")
            subprocess.run(["git", "commit", "-m", "old change"], cwd=repo, env=old_env, check=True, capture_output=True)
            arch_dir = repo / "specs" / "changes" / "archive" / "2020-01-15-reuse-slug"
            arch_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old_ch), str(arch_dir))
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "archive old"], cwd=repo, env=old_env, check=True, capture_output=True)

            # Create brand-new uncommitted change with the SAME slug `reuse-slug`
            new_ch = repo / "specs" / "changes" / "reuse-slug"
            (new_ch / "specs" / "auth").mkdir(parents=True)
            (new_ch / "proposal.md").write_text(
                "# New\n\n## Why\n" + "N" * 60 + "\n\n## What changes\n- New\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok\n",
                encoding="utf-8",
            )
            (new_ch / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-A-010] MFA\nThe system SHALL support MFA.\n\n"
                "#### Scenario: ok\n- **WHEN** mfa\n- **THEN** ok\n",
                encoding="utf-8",
            )
            (new_ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/app.py`\n\n- [x] 1.1 deliver [REQ-A-010]\n", encoding="utf-8")
            (new_ch / "handoff.md").write_text("# Handoff\nNext: run merge\n", encoding="utf-8")
            cap_st = spec_check.change_capacity_status(new_ch)
            self.assertFalse(cap_st.get("drain_only"), f"Uncommitted reused slug falsely entered DRAIN-ONLY: {cap_st}")
            self.assertIsNone(cap_st.get("age_days"))

            # OPC HUD: repo_status & CLI `status` surface `handoff.md`
            st = spec_check.repo_status(repo, include_worktrees=False)
            self.assertEqual(len(st["active_changes"]), 1)
            self.assertTrue(st["active_changes"][0]["has_handoff"])
            self.assertTrue(str(st["active_changes"][0]["handoff_path"]).endswith("handoff.md"))
            p_st = subprocess.run([sys.executable, str(Path(spec_check.__file__)), "status", "--root", str(repo)], text=True, capture_output=True, check=True)
            self.assertIn("[HANDOFF:", p_st.stdout)

            # 2) Opus P1-2 & Carbon P2-3a: merge -> edit Purpose -> resync -> git restore -> re-merge succeeds without deadlock!
            (new_ch / "specs" / "brandnew").mkdir(parents=True)
            (new_ch / "specs" / "brandnew" / "spec.md").write_text(
                "# BrandNew (Delta)\n\n## Purpose\nInitial purpose v1.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-BN-001] Create\nThe system SHALL create.\n\n"
                "#### Scenario: s\n- **WHEN** go\n- **THEN** done\n",
                encoding="utf-8",
            )
            (new_ch / "tasks.md").write_text(
                "## File Plan\n- [Modify] `src/app.py`\n\n- [x] 1.1 deliver [REQ-A-010]\n- [x] 1.2 deliver [REQ-BN-001]\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add new reuse-slug"], cwd=repo, check=True, capture_output=True)

            # Merge 1 & commit new living spec
            spec_check.merge_change(new_ch, repo / "specs", write=True, retire=set())
            bn_living = repo / "specs" / "brandnew" / "spec.md"
            self.assertIn("Initial purpose v1.", bn_living.read_text(encoding="utf-8"))
            subprocess.run(["git", "add", "specs/auth/spec.md", "specs/brandnew/spec.md"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "commit merge 1"], cwd=repo, check=True, capture_output=True)

            # Edit Purpose in delta -> Merge 2 (resync)
            (new_ch / "specs" / "brandnew" / "spec.md").write_text(
                (new_ch / "specs" / "brandnew" / "spec.md").read_text(encoding="utf-8").replace("Initial purpose v1.", "Updated purpose v2."),
                encoding="utf-8",
            )
            spec_check.merge_change(new_ch, repo / "specs", write=True, retire=set())
            self.assertIn("Updated purpose v2.", bn_living.read_text(encoding="utf-8"))

            # Restore living spec to commit merge 1 (`git checkout -- specs/brandnew/spec.md`) -> Merge 3 MUST NOT deadlock!
            subprocess.run(["git", "checkout", "--", "specs/brandnew/spec.md"], cwd=repo, check=True, capture_output=True)
            self.assertIn("Initial purpose v1.", bn_living.read_text(encoding="utf-8"))
            spec_check.merge_change(new_ch, repo / "specs", write=True, retire=set())
            self.assertIn("Updated purpose v2.", bn_living.read_text(encoding="utf-8"))

            # Human editing ## Purpose is preserved across resync; human editing a merged requirement aborts & preserves!
            bn_living.write_text(bn_living.read_text(encoding="utf-8").replace("Updated purpose v2.", "HUMAN_DIRECT_EDIT"), encoding="utf-8")
            spec_check.merge_change(new_ch, repo / "specs", write=True, retire=set())
            self.assertIn("HUMAN_DIRECT_EDIT", bn_living.read_text(encoding="utf-8"))
            bn_living.write_text(bn_living.read_text(encoding="utf-8").replace("The system SHALL create.", "HUMAN_REQ_EDIT"), encoding="utf-8")
            with self.assertRaises(spec_check.MergeError):
                spec_check.merge_change(new_ch, repo / "specs", write=True, retire=set())
            self.assertIn("HUMAN_REQ_EDIT", bn_living.read_text(encoding="utf-8"))

            # Merge over an uncommitted human edit on a fresh change, then `git checkout` living spec -> re-merge succeeds!
            auth_living = repo / "specs" / "auth" / "spec.md"
            ch_chk = repo / "specs" / "changes" / "checkout-resync"
            (ch_chk / "specs" / "auth").mkdir(parents=True)
            (ch_chk / "proposal.md").write_text(
                "# Checkout Resync\n\n## Why\n" + "C" * 60 + "\n\n## What changes\n- Add\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok\n",
                encoding="utf-8",
            )
            (ch_chk / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## ADDED Requirements\n\n### Requirement: [REQ-A-099] Audit\nThe system SHALL audit.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            (ch_chk / "tasks.md").write_text("## File Plan\n- [Modify] `src/app.py`\n\n- [x] 1.1 deliver [REQ-A-099]\n", encoding="utf-8")
            auth_living.write_text(auth_living.read_text(encoding="utf-8") + "\n### Requirement: [REQ-HUMAN-01] Manual\nThe system SHALL allow manual.\n\n#### Scenario: m\n- **WHEN** m\n- **THEN** ok\n", encoding="utf-8")
            spec_check.merge_change(ch_chk, repo / "specs", write=True, retire=set())
            subprocess.run(["git", "checkout", "--", "specs/auth/spec.md"], cwd=repo, check=True, capture_output=True)
            spec_check.merge_change(ch_chk, repo / "specs", write=True, retire=set())
            self.assertIn("[REQ-A-099]", auth_living.read_text(encoding="utf-8"))
            subprocess.run(["git", "checkout", "--", "specs/auth/spec.md"], cwd=repo, check=True, capture_output=True)
            shutil.rmtree(ch_chk)

            # 3) Carbon P2-2: Stop-words (`src`, `app`, `cap`) do NOT unfold unrelated capabilities; `cap-1..cap-6` stays folded!
            ch_fold = repo / "specs" / "changes" / "fold-caps"
            ch_fold.mkdir(parents=True)
            (ch_fold / "proposal.md").write_text(
                "# Fold\n\n## Why\n" + "F" * 60 + "\n\n## What changes\n- Fold\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok\n",
                encoding="utf-8",
            )
            t_rows = ["## File Plan", "- [Modify] `src/cap_1/handler.py`", ""]
            for idx_c in range(1, 7):
                cap = f"cap-{idx_c}"
                (ch_fold / "specs" / cap).mkdir(parents=True)
                blks = [f"# Cap {idx_c} (Delta)\n\n## Purpose\nCap {idx_c}.\n\n## ADDED Requirements\n"]
                for j in range(1, 6):
                    rid = f"REQ-C{idx_c}-{j:03d}"
                    blks.append(f"### Requirement: [{rid}] c{idx_c} {j}\nThe system SHALL do {j}.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n")
                    t_rows.append(f"- [ ] {idx_c}.{j} work [{rid}]")
                (ch_fold / "specs" / cap / "spec.md").write_text("\n".join(blks), encoding="utf-8")
            (ch_fold / "tasks.md").write_text("\n".join(t_rows) + "\n", encoding="utf-8")
            subprocess.run(["git", "add", "specs/changes/fold-caps"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add fold-caps"], cwd=repo, check=True, capture_output=True)
            (repo / "src" / "cap_1" / "handler.py").write_text("x = 2\n", encoding="utf-8")
            _, rep_c = spec_check.drift_report(ch_fold, specs_root=repo / "specs", repo_root=repo, auto_git=True, full=False)
            self.assertIn("BACKLOG_SUMMARY:", rep_c, rep_c)
            self.assertIn("REQ-C1-001", rep_c)
            self.assertNotIn("REQ-C6-005", rep_c)

    def test_single_capability_drift_folding_and_subpackage_ephemeral_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            (repo / "src" / "billing").mkdir(parents=True)
            (repo / "src" / "billing" / "invoice.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "src" / "build").mkdir(parents=True)
            (repo / "src" / "build" / "compiler.py").write_text("c = 1\n", encoding="utf-8")
            ch = repo / "specs" / "changes" / "single-cap-large"
            (ch / "specs" / "billing").mkdir(parents=True)
            (ch / "proposal.md").write_text(
                "# Billing\n\n## Why\n" + "B" * 60 + "\n\n## What changes\n- Billing\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok\n",
                encoding="utf-8",
            )
            blks = ["# Billing (Delta)\n\n## Purpose\nBilling.\n\n## ADDED Requirements\n"]
            t_rows = ["## File Plan", "- [Modify] `src/billing/invoice.py`", ""]
            for i in range(1, 21):
                rid = f"REQ-BIL-{i:03d}"
                blks.append(f"### Requirement: [{rid}] bill {i}\nThe system SHALL handle {i}.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n")
                t_rows.append(f"- [ ] 1.{i} implement item {i} [{rid}]")
            (ch / "specs" / "billing" / "spec.md").write_text("\n".join(blks), encoding="utf-8")
            (ch / "tasks.md").write_text("\n".join(t_rows) + "\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            # Touch only src/billing/invoice.py: default single-cap drift folds 20-item backlog; --full shows all 20
            (repo / "src" / "billing" / "invoice.py").write_text("x = 2\n", encoding="utf-8")
            _, rep_folded = spec_check.drift_report(ch, specs_root=repo / "specs", repo_root=repo, auto_git=True, full=False)
            _, rep_full = spec_check.drift_report(ch, specs_root=repo / "specs", repo_root=repo, auto_git=True, full=True)
            self.assertIn("BACKLOG_SUMMARY:", rep_folded, rep_folded)
            self.assertLess(len(rep_folded.splitlines()), len(rep_full.splitlines()) - 10)
            self.assertIn("REQ-BIL-020", rep_full)
            self.assertNotIn("REQ-BIL-020", rep_folded)

            # All 5 monorepo subpackage roots recognize untracked build dirs while tracked src/build stays protected
            for root_dir in ("packages", "apps", "services", "modules", "libs"):
                self.assertTrue(spec_check.is_ephemeral_artifact(f"{root_dir}/web/dist/app.js", repo_root=repo))
                self.assertTrue(spec_check.is_ephemeral_artifact(f"{root_dir}/web/build/out.js", repo_root=repo))
            self.assertFalse(spec_check.is_ephemeral_artifact("src/build/compiler.py", repo_root=repo))

        # openspec/ layout: find_managed_root resolves to repo root (not openspec/), so drift catches UNASKED under src/
        with tempfile.TemporaryDirectory() as td_os:
            os_repo = Path(td_os)
            subprocess.run(["git", "init", "-b", "main"], cwd=os_repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=os_repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=os_repo, check=True, capture_output=True)
            (os_repo / "src").mkdir()
            (os_repo / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (os_repo / "openspec" / "specs" / "auth").mkdir(parents=True)
            (os_repo / "openspec" / "specs" / "auth" / "spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in.\n\n"
                "#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            os_ch = os_repo / "openspec" / "changes" / "os-feat"
            (os_ch / "specs" / "auth").mkdir(parents=True)
            (os_ch / "proposal.md").write_text(
                "# OS Feat\n\n## Why\n" + "O" * 60 + "\n\n## What changes\n- Auth\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok\n",
                encoding="utf-8",
            )
            (os_ch / "specs" / "auth" / "spec.md").write_text(
                "# Auth (Delta)\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-AUTH-002] Logout\nThe system SHALL log out.\n\n"
                "#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                encoding="utf-8",
            )
            (os_ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n- [x] 1.1 logout [REQ-AUTH-002]\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=os_repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "init openspec"], cwd=os_repo, check=True, capture_output=True)
            self.assertEqual(spec_check.find_managed_root(os_ch), os_repo.resolve())
            (os_repo / "src" / "undeclared.py").write_text("x = 1\n", encoding="utf-8")
            findings_d, rep_d = spec_check.drift_report(os_ch, specs_root=os_repo / "openspec" / "specs", auto_git=True)
            self.assertTrue(any("UNASKED: src/undeclared.py" in x for x in findings_d), rep_d)
            self.assertIn("UNASKED: src/undeclared.py", rep_d)

    def test_remerge_protects_committed_human_spec_edits_and_allows_premerge_head_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            living = repo / "specs" / "auth" / "spec.md"
            living.parent.mkdir(parents=True)
            living.write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in.\n\n"
                "#### Scenario: ok\n- **WHEN** valid\n- **THEN** ok\n\n"
                "### Requirement: [REQ-AUTH-099] Audit\nThe system SHALL log audit events.\n\n"
                "#### Scenario: audit\n- **WHEN** event\n- **THEN** logged\n",
                encoding="utf-8",
            )
            ch = repo / "specs" / "changes" / "c1"
            (ch / "specs" / "auth").mkdir(parents=True)
            (ch / "proposal.md").write_text(
                "# C1\n\n## Why\n" + "W" * 60 + "\n\n## What changes\n- Auth\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\n- [x] [DEC-01] Ok\n",
                encoding="utf-8",
            )
            delta = ch / "specs" / "auth" / "spec.md"
            delta.write_text(
                "# Auth (Delta)\n\n## MODIFIED Requirements\n\n"
                "### Requirement: [REQ-AUTH-001] Login\nThe system SHALL log in with MFA.\n\n"
                "#### Scenario: ok\n- **WHEN** valid\n- **THEN** ok\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("## File Plan\n- [Modify] `src/a.py`\n\n- [x] 1.1 mfa [REQ-AUTH-001]\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True, capture_output=True)

            # 1) First merge succeeds and records pre-merge HEAD in known_base_shas
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertIn("log in with MFA", living.read_text(encoding="utf-8"))

            # 2) Reverting living spec back to pre-merge HEAD (`git checkout --`) still allows clean re-merge
            subprocess.run(["git", "checkout", "--", "specs/auth/spec.md"], cwd=repo, check=True, capture_output=True)
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertIn("log in with MFA", living.read_text(encoding="utf-8"))

            # 3) Human edits the previously merged requirement in living spec AND commits it -> re-merge MUST abort!
            living.write_text(
                living.read_text(encoding="utf-8").replace(
                    "The system SHALL log in with MFA.",
                    "The system SHALL log in with MFA and hardware key.",
                ),
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "specs/auth/spec.md"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "human spec refinement"], cwd=repo, check=True, capture_output=True)

            with self.assertRaises(spec_check.MergeError) as ctx1:
                spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertIn("human edits to requirements previously merged", str(ctx1.exception))
            self.assertIn("hardware key", living.read_text(encoding="utf-8"))

            # Refining the delta after a committed human living-spec edit STILL aborts instead of overwriting
            delta.write_text(
                delta.read_text(encoding="utf-8").replace("log in with MFA.", "log in with MFA v2."),
                encoding="utf-8",
            )
            with self.assertRaises(spec_check.MergeError) as ctx2:
                spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            self.assertIn("human edits to requirements previously merged", str(ctx2.exception))
            self.assertIn("hardware key", living.read_text(encoding="utf-8"))
            errs, _ = spec_check.validate_change(ch, require_signoff=True, allow_resync=True)
            self.assertTrue(any("human edits to requirements previously merged" in e for e in errs), errs)

            # 4) Committing an UNRELATED human edit to Purpose/REQ-AUTH-099 preserves human text on resync
            subprocess.run(["git", "reset", "--hard", "HEAD~1"], cwd=repo, check=True, capture_output=True)
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            living.write_text(
                living.read_text(encoding="utf-8").replace("Auth.", "Auth service v2.").replace("log audit events.", "log structured audit events."),
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "specs/auth/spec.md"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "unrelated human edit"], cwd=repo, check=True, capture_output=True)
            delta.write_text(
                delta.read_text(encoding="utf-8").replace("log in with MFA.", "log in with MFA v3."),
                encoding="utf-8",
            )
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            final_liv = living.read_text(encoding="utf-8")
            self.assertIn("log in with MFA v3.", final_liv)
            self.assertIn("Auth service v2.", final_liv)
            self.assertIn("log structured audit events.", final_liv)

            # 5) Archived change inside a monorepo subpackage resolves its sibling living spec even when repo_root=None
            arch_dir = repo / "specs" / "changes" / "archive" / "2026-12-23-c1"
            arch_dir.parent.mkdir(parents=True, exist_ok=True)
            ch.rename(arch_dir)
            resolved_liv = spec_check._find_living_spec_for_change(arch_dir, "auth", repo_root=None)
            self.assertEqual(resolved_liv.resolve(), living.resolve())
            self.assertEqual(spec_check.change_deltas_merged(arch_dir, repo_root=None), [])

    def test_b22e560_is_production_source_case_parity_and_drain_only_short_why(self) -> None:
        """Regressions for b22e560 Carbon P2-2 and Opus P2-2."""
        for p in ("Docs/architecture.svg", "docs", "tests", "Tests/helper.py", "E2E"):
            self.assertFalse(spec_check.is_production_source(p), f"Carbon P2-2 FP: {p}")
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            ch = repo / "specs/changes/c1"; (ch / "specs/core").mkdir(parents=True)
            (repo / "specs/index.md").write_text("# Specs\n", encoding="utf-8")
            (ch / "proposal.md").write_text("# C1\n\n## Why\nLegacy\n\n## What changes\n- x\n\n## Non-goals\n- y\n\n## Decisions needing sign-off\nNone\n", encoding="utf-8")
            reqs = "\n\n".join(f"### Requirement: [REQ-C-{i:03d}] R{i}\nThe system SHALL do {i}.\n\n#### Scenario: S{i}\n- **WHEN** x\n- **THEN** y" for i in range(105))
            (ch / "specs/core/spec.md").write_text(f"## Purpose\nLegacy.\n\n## ADDED Requirements\n\n{reqs}\n", encoding="utf-8")
            (ch / "tasks.md").write_text("## 1. Drain\n- [ ] 1.1 Drain " + " ".join(f"[REQ-C-{i:03d}]" for i in range(105)) + " — verify: pytest\n", encoding="utf-8")
            for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "legacy"]):
                subprocess.run(c, cwd=repo, check=True, capture_output=True)
            errs, warns = spec_check.validate_change(ch, require_signoff=True, baseline_ref="HEAD")
            self.assertEqual(errs, [], f"Opus P2-2 [DRAIN-ONLY] short Why errored: {errs}")
            self.assertTrue(any("## Why is 6 chars" in w for w in warns), warns)

    def test_verified_merge_audit_and_index_receipts_survive_archive_and_reject_tamper(self) -> None:
        """Merged+audited+indexed living specs remain verified after archiving, while any 1-byte tamper invalidates."""
        import hashlib
        idx_script = Path(__file__).resolve().with_name("check_indexes.py")
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "specs").mkdir(parents=True)
            (repo / "specs/index.md").write_text("# Specs Index\n\n<!-- check-indexes:start -->\n| Capability | Spec |\n|---|---|\n<!-- check-indexes:end -->\n", encoding="utf-8")
            ch = repo / "specs/changes/s1-core"
            (ch / "specs/comparison").mkdir(parents=True)
            (ch / "proposal.md").write_text(
                "# S1 Core\n\n## Why\nDeliver core comparison engine for real-world multi-slice lifecycle.\n\n"
                "## What changes\n- Add comparison capability.\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n",
                encoding="utf-8",
            )
            (ch / "specs/comparison/spec.md").write_text(
                "# Comparison (Delta)\n\n## Purpose\nCompare two runs deterministically.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-CMP-001] Compare runs\nThe system SHALL return deterministic diff counts.\n\n"
                "#### Scenario: equal\n- **WHEN** two identical runs are compared\n- **THEN** diff count is 0\n",
                encoding="utf-8",
            )
            (ch / "tasks.md").write_text("## File Plan\n- [Create] `src/compare.py`\n\n## 1. Impl\n- [x] 1.1 Compare [REQ-CMP-001] — verify: pytest\n", encoding="utf-8")
            for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                subprocess.run(c, cwd=repo, check=True, capture_output=True)

            prop_sha = hashlib.sha256((ch / "proposal.md").read_bytes()).hexdigest()
            spec_check.merge_change(ch, repo / "specs", write=True, retire=set())
            living = repo / "specs/comparison/spec.md"
            liv_sha = hashlib.sha256(living.read_bytes()).hexdigest()
            self.assertTrue(spec_check.is_verified_merged_living_spec(living, liv_sha))
            self.assertTrue(spec_check.has_merge_receipt_for_change(ch, proposal_sha256=prop_sha))
            self.assertFalse(spec_check.has_merge_receipt_for_change(ch, proposal_sha256="0" * 64))
            self.assertFalse(spec_check.is_verified_audited_living_spec(living, liv_sha))
            self.assertFalse(spec_check.is_verified_spec_index(repo))

            self.assertEqual(spec_check.main(["audit", str(repo / "specs")]), 0)
            self.assertTrue(spec_check.is_verified_audited_living_spec(living, liv_sha))
            self.assertFalse(spec_check.is_verified_spec_index(repo))

            subprocess.run([sys.executable, str(idx_script), "--root", str(repo), "--sync"], check=True, capture_output=True)
            self.assertTrue(spec_check.is_verified_spec_index(repo))

            # Archive s1 and commit — all receipts still verify against archived s1
            arch = repo / "specs/changes/archive/2026-12-25-s1-core"
            arch.parent.mkdir(parents=True, exist_ok=True)
            ch.rename(arch)
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "archive s1"], cwd=repo, check=True, capture_output=True)
            self.assertTrue(spec_check.is_verified_merged_living_spec(living, liv_sha))
            self.assertTrue(spec_check.is_verified_audited_living_spec(living, liv_sha))
            self.assertTrue(spec_check.has_merge_receipt_for_change(ch, proposal_sha256=prop_sha))
            self.assertTrue(spec_check.is_verified_spec_index(repo))

            # Negative control 1: 1-byte living spec tamper invalidates merge, audit, and index receipts
            orig_liv = living.read_text(encoding="utf-8")
            living.write_text(orig_liv + " ", encoding="utf-8")
            tampered_sha = hashlib.sha256(living.read_bytes()).hexdigest()
            self.assertFalse(spec_check.is_verified_merged_living_spec(living, tampered_sha))
            self.assertFalse(spec_check.is_verified_audited_living_spec(living, tampered_sha))
            self.assertFalse(spec_check.is_verified_spec_index(repo))

            # Negative control 2: 1-byte index.md tamper invalidates index receipt
            living.write_text(orig_liv, encoding="utf-8")
            self.assertTrue(spec_check.is_verified_spec_index(repo))
            idx_p = repo / "specs/index.md"
            idx_p.write_text(idx_p.read_text(encoding="utf-8") + "\n<!-- tamper -->\n", encoding="utf-8")
            self.assertFalse(spec_check.is_verified_spec_index(repo))

    def test_worktree_relative_receipts_monotonic_rollback_block_and_locked_audit(self) -> None:
        """Regressions for Opus P1-1 (worktree receipts), Opus P1-3 (rollback to S1 blocked), and Carbon P2-2/Opus P2-6 (concurrent locked audit)."""
        import concurrent.futures
        import hashlib
        idx_script = Path(__file__).resolve().with_name("check_indexes.py")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "main_repo"
            wt = base / "wt_feat"
            (repo / "specs").mkdir(parents=True)
            (repo / "specs/index.md").write_text(
                "# Specs Index\n\n<!-- check-indexes:start -->\n| Capability | Spec |\n|---|---|\n<!-- check-indexes:end -->\n",
                encoding="utf-8",
            )
            for c in (["git", "init", "-qb", "main"], ["git", "config", "user.email", "t@e.com"], ["git", "config", "user.name", "T"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
                subprocess.run(c, cwd=repo, check=True, capture_output=True)

            # 1) Opus P1-1: Merge, audit, index, and archive inside linked git worktree -> main worktree verifies cleanly!
            subprocess.run(["git", "worktree", "add", "-q", "-b", "feat", str(wt)], cwd=repo, check=True, capture_output=True)
            ch_wt = wt / "specs/changes/s1-wt"
            (ch_wt / "specs/comparison").mkdir(parents=True)
            (ch_wt / "proposal.md").write_text(
                "# S1 WT\n\n## Why\nDeliver comparison spec inside linked worktree cleanly.\n\n"
                "## What changes\n- Add comparison.\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n",
                encoding="utf-8",
            )
            (ch_wt / "specs/comparison/spec.md").write_text(
                "# Comparison (Delta)\n\n## Purpose\nCompare runs.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-CMP-001] Compare\nThe system SHALL compare v1.\n\n"
                "#### Scenario: s\n- **WHEN** compared\n- **THEN** returns v1\n",
                encoding="utf-8",
            )
            (ch_wt / "tasks.md").write_text("## File Plan\n- [Create] `src/cmp.py`\n\n## 1. Impl\n- [x] 1.1 Compare [REQ-CMP-001] — verify: pytest\n", encoding="utf-8")
            p1_sha = hashlib.sha256((ch_wt / "proposal.md").read_bytes()).hexdigest()
            spec_check.merge_change(ch_wt, wt / "specs", write=True, retire=set())
            self.assertEqual(spec_check.main(["audit", str(wt / "specs")]), 0)
            subprocess.run([sys.executable, str(idx_script), "--root", str(wt), "--sync"], check=True, capture_output=True)
            spec_check.record_archive_receipt(ch_wt, p1_sha, {"src/cmp.py": "abc"})
            arch_wt = wt / "specs/changes/archive/2026-12-25-s1-wt"
            arch_wt.parent.mkdir(parents=True, exist_ok=True)
            ch_wt.rename(arch_wt)
            subprocess.run(["git", "add", "-A"], cwd=wt, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "wt s1 done"], cwd=wt, check=True, capture_output=True)

            # Merge feat into main -> main resolves receipts by worktree-relative path!
            subprocess.run(["git", "merge", "-q", "feat"], cwd=repo, check=True, capture_output=True)
            main_liv = repo / "specs/comparison/spec.md"
            h_v1 = hashlib.sha256(main_liv.read_bytes()).hexdigest()
            self.assertTrue(spec_check.is_verified_merged_living_spec(main_liv, h_v1))
            self.assertTrue(spec_check.is_verified_audited_living_spec(main_liv, h_v1))
            self.assertTrue(spec_check.has_merge_receipt_for_change(repo / "specs/changes/s1-wt", proposal_sha256=p1_sha))
            self.assertIsNotNone(spec_check.get_archive_receipt(repo / "specs/changes/s1-wt", p1_sha))
            self.assertTrue(spec_check.is_verified_spec_index(repo))

            # 2) Opus P1-3: S2 modifies comparison to v2 -> rolling back to S1's old SHA h_v1 MUST FAIL!
            ch_s2 = repo / "specs/changes/s2-upd"
            (ch_s2 / "specs/comparison").mkdir(parents=True)
            (ch_s2 / "proposal.md").write_text(
                "# S2 Update\n\n## Why\nUpgrade comparison spec from v1 to v2 cleanly so rollback detection can be verified.\n\n"
                "## What changes\n- Modify comparison.\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n",
                encoding="utf-8",
            )
            (ch_s2 / "specs/comparison/spec.md").write_text(
                "# Comparison (Delta)\n\n## MODIFIED Requirements\n\n"
                "### Requirement: [REQ-CMP-001] Compare\nThe system SHALL compare v2.\n\n"
                "#### Scenario: s\n- **WHEN** compared\n- **THEN** returns v2\n",
                encoding="utf-8",
            )
            (ch_s2 / "tasks.md").write_text("## File Plan\n- [Modify] `src/cmp.py`\n\n## 1. Impl\n- [x] 1.1 Compare [REQ-CMP-001] — verify: pytest\n", encoding="utf-8")
            spec_check.merge_change(ch_s2, repo / "specs", write=True, retire=set())
            h_v2 = hashlib.sha256(main_liv.read_bytes()).hexdigest()
            self.assertNotEqual(h_v1, h_v2)
            self.assertTrue(spec_check.is_verified_merged_living_spec(main_liv, h_v2))
            self.assertFalse(spec_check.is_verified_merged_living_spec(main_liv, h_v1), "Rollback to superseded S1 SHA escaped!")

            # 3) Carbon P2-2 / Opus P2-6: 12 concurrent locked audit writes preserve all 12 entries (0 lost updates)
            cap_files: list[Path] = []
            for idx_c in range(12):
                cf = repo / f"specs/cap-{idx_c:02d}/spec.md"
                cf.parent.mkdir(parents=True, exist_ok=True)
                cf.write_text(
                    f"# Cap {idx_c}\n\n## Purpose\nCap {idx_c}.\n\n## Requirements\n\n"
                    f"### Requirement: [REQ-C{idx_c:02d}-001] Rule\nThe system SHALL run {idx_c}.\n\n"
                    f"#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                    encoding="utf-8",
                )
                cap_files.append(cf)
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
                list(ex.map(lambda p: spec_check._record_audit_receipts([p]), cap_files))
            for cf in cap_files:
                h_cf = hashlib.sha256(cf.read_bytes()).hexdigest()
                self.assertTrue(spec_check.is_verified_audited_living_spec(cf, h_cf), f"Lost concurrent audit receipt for {cf}")

    def test_7b720cd_parallel_worktrees_stacked_branches_and_cross_worktree_resync(self) -> None:
        """Regressions for 7b720cd Opus P1-1 (content-addressed audit/index), P1-3 (stacked branches), and Carbon P2-1 (cross-worktree resync)."""
        import hashlib
        idx_script = Path(__file__).resolve().with_name("check_indexes.py")
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            repo = td / "main"
            wt_a = td / "wt_a"
            wt_b = td / "wt_b"
            wt_fb = td / "wt_fb"
            (repo / "specs/changes").mkdir(parents=True)
            (repo / "specs/index.md").write_text(
                "# Specs Index\n\n<!-- check-indexes:start -->\n| Capability | Spec |\n|---|---|\n<!-- check-indexes:end -->\n",
                encoding="utf-8",
            )
            env_git = {
                **os.environ,
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@t",
            }
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=env_git, check=True)
            subprocess.run(["git", "add", "."], cwd=repo, env=env_git, check=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, env=env_git, check=True)

            # 1) Opus P1-1: Worktrees A & B archive DIFFERENT capabilities; both audit + sync index -> NEITHER clobbers the other!
            subprocess.run(["git", "worktree", "add", "-q", "-b", "br-a", str(wt_a)], cwd=repo, env=env_git, check=True)
            subprocess.run(["git", "worktree", "add", "-q", "-b", "br-b", str(wt_b)], cwd=repo, env=env_git, check=True)
            for wt_i, slug_i, cap_i, req_i in (
                (wt_a, "c-alpha", "alpha", "REQ-ALP-001"),
                (wt_b, "c-beta", "beta", "REQ-BET-001"),
            ):
                ch_i = wt_i / f"specs/changes/{slug_i}"
                (ch_i / f"specs/{cap_i}").mkdir(parents=True)
                (ch_i / "proposal.md").write_text(
                    f"# {cap_i}\n\n## Why\nDeliver {cap_i} in parallel worktree without overwriting sibling receipts.\n\n"
                    f"## What changes\n- {cap_i}\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n",
                    encoding="utf-8",
                )
                (ch_i / f"specs/{cap_i}/spec.md").write_text(
                    f"# {cap_i}\n\n## Purpose\n{cap_i}.\n\n## ADDED Requirements\n\n"
                    f"### Requirement: [{req_i}] {cap_i}\nThe system SHALL support {cap_i}.\n\n"
                    f"#### Scenario: ok\n- **WHEN** ok\n- **THEN** ok\n",
                    encoding="utf-8",
                )
                (ch_i / "tasks.md").write_text(f"## File Plan\n- [Create] `src/{cap_i}.py`\n\n## 1. Impl\n- [x] 1.1 Done [{req_i}] — verify: pytest\n", encoding="utf-8")
                spec_check.merge_change(ch_i, wt_i / "specs", write=True, retire=set())
                self.assertEqual(spec_check.main(["audit", str(wt_i / "specs")]), 0)
                subprocess.run([sys.executable, str(idx_script), "--root", str(wt_i), "--sync"], check=True, capture_output=True)
            # Worktree A's audit AND index receipts MUST STILL BE VERIFIED after Worktree B ran!
            liv_a = wt_a / "specs/alpha/spec.md"
            self.assertTrue(spec_check.is_verified_audited_living_spec(liv_a, hashlib.sha256(liv_a.read_bytes()).hexdigest()))
            self.assertTrue(spec_check.is_verified_spec_index(wt_a))
            self.assertTrue(spec_check.is_verified_spec_index(wt_b))

            # 2) Opus P1-3: Stacked branches fb on fa both updating specs/auth/spec.md -> merging ONLY fa into main MUST verify!
            subprocess.run(["git", "checkout", "-q", "-b", "fa"], cwd=repo, env=env_git, check=True)
            ch_fa = repo / "specs/changes/c-fa"
            (ch_fa / "specs/auth").mkdir(parents=True)
            (ch_fa / "proposal.md").write_text(
                "# FA\n\n## Why\nAdd baseline auth requirement v1 on branch fa before stacked branch fb starts.\n\n"
                "## What changes\n- auth v1\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n",
                encoding="utf-8",
            )
            (ch_fa / "specs/auth/spec.md").write_text(
                "# Auth\n\n## Purpose\nAuth.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-AU-001] Auth\nThe system SHALL enforce v1.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** v1\n",
                encoding="utf-8",
            )
            (ch_fa / "tasks.md").write_text("## File Plan\n- [Create] `src/auth.py`\n\n## 1. Impl\n- [x] 1.1 Auth [REQ-AU-001] — verify: pytest\n", encoding="utf-8")
            spec_check.merge_change(ch_fa, repo / "specs", write=True, retire=set())
            (repo / "specs/changes/archive").mkdir(parents=True, exist_ok=True)
            ch_fa.rename(repo / "specs/changes/archive/2026-12-26-c-fa")
            subprocess.run(["git", "add", "-A"], cwd=repo, env=env_git, check=True)
            subprocess.run(["git", "commit", "-qm", "fa done"], cwd=repo, env=env_git, check=True)
            h_fa = hashlib.sha256((repo / "specs/auth/spec.md").read_bytes()).hexdigest()

            # Create stacked branch fb in a separate worktree AND merge a v2 update to specs/auth/spec.md!
            subprocess.run(["git", "worktree", "add", "-q", "-b", "fb", str(wt_fb), "fa"], cwd=repo, env=env_git, check=True)
            ch_fb = wt_fb / "specs/changes/c-fb"
            (ch_fb / "specs/auth").mkdir(parents=True)
            (ch_fb / "proposal.md").write_text(
                "# FB\n\n## Why\nStack auth v2 refinement on top of fa in a separate branch before fa lands on main.\n\n"
                "## What changes\n- auth v2\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n",
                encoding="utf-8",
            )
            (ch_fb / "specs/auth/spec.md").write_text(
                "# Auth\n\n## MODIFIED Requirements\n\n"
                "### Requirement: [REQ-AU-001] Auth\nThe system SHALL enforce v2.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** v2\n",
                encoding="utf-8",
            )
            (ch_fb / "tasks.md").write_text("## File Plan\n- [Modify] `src/auth.py`\n\n## 1. Impl\n- [x] 1.1 Auth [REQ-AU-001] — verify: pytest\n", encoding="utf-8")
            spec_check.merge_change(ch_fb, wt_fb / "specs", write=True, retire=set())
            ch_fb.rename(wt_fb / "specs/changes/archive/2026-12-26-c-fb")
            subprocess.run(["git", "add", "-A"], cwd=wt_fb, env=env_git, check=True)
            subprocess.run(["git", "commit", "-qm", "fb done"], cwd=wt_fb, env=env_git, check=True)

            # Switch main back & fast-forward/merge ONLY fa -> specs/auth/spec.md at h_fa MUST verify!
            subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, env=env_git, check=True)
            subprocess.run(["git", "merge", "-q", "--ff-only", "fa"], cwd=repo, env=env_git, check=True)
            self.assertTrue(spec_check.is_verified_merged_living_spec(repo / "specs/auth/spec.md", h_fa), "Stacked fb falsely superseded fa on main!")

            # Also verify same-worktree stacked branch fb2 on fa (branched off fa in SAME worktree, then main FF to fa -> MUST verify!)
            subprocess.run(["git", "checkout", "-q", "-b", "fb-same", "fa"], cwd=repo, env=env_git, check=True)
            ch_fbs = repo / "specs/changes/c-fbs"
            (ch_fbs / "specs/auth").mkdir(parents=True)
            (ch_fbs / "proposal.md").write_text(
                "# FB Same\n\n## Why\nStack auth v3 in the same worktree on another branch to test branch-scoped supersession.\n\n"
                "## What changes\n- auth v3\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n",
                encoding="utf-8",
            )
            (ch_fbs / "specs/auth/spec.md").write_text(
                "# Auth\n\n## MODIFIED Requirements\n\n"
                "### Requirement: [REQ-AU-001] Auth\nThe system SHALL enforce v3.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** v3\n",
                encoding="utf-8",
            )
            (ch_fbs / "tasks.md").write_text("## File Plan\n- [Modify] `src/auth.py`\n\n## 1. Impl\n- [x] 1.1 Auth [REQ-AU-001] — verify: pytest\n", encoding="utf-8")
            spec_check.merge_change(ch_fbs, repo / "specs", write=True, retire=set())
            ch_fbs.rename(repo / "specs/changes/archive/2026-12-26-c-fbs")
            subprocess.run(["git", "add", "-A"], cwd=repo, env=env_git, check=True)
            subprocess.run(["git", "commit", "-qm", "fb-same done"], cwd=repo, env=env_git, check=True)
            subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, env=env_git, check=True)
            self.assertTrue(spec_check.is_verified_merged_living_spec(repo / "specs/auth/spec.md", h_fa), "Same-worktree stacked fb-same falsely superseded fa on main!")

            # Now merge fb into main so v2 IS in main's HEAD history -> rolling back to h_fa MUST FAIL!
            subprocess.run(["git", "merge", "-q", "--no-edit", "fb"], cwd=repo, env=env_git, check=True)
            self.assertFalse(spec_check.is_verified_merged_living_spec(repo / "specs/auth/spec.md", h_fa), "Rollback to superseded h_fa escaped after fb landed on main!")

            # 3) Carbon P2-1: Cross-worktree unarchived `merge --write` resync finds worktree-relative receipt cleanly!
            subprocess.run(["git", "checkout", "-q", "-b", "resync-br"], cwd=repo, env=env_git, check=True)
            ch_rs = repo / "specs/changes/c-rs"
            (ch_rs / "specs/rs").mkdir(parents=True)
            (ch_rs / "proposal.md").write_text(
                "# Resync\n\n## Why\nTest cross-worktree unarchived merge resync using worktree-relative receipt paths.\n\n"
                "## What changes\n- rs\n\n## Non-goals\n- None\n\n## Decisions needing sign-off\nNone\n",
                encoding="utf-8",
            )
            (ch_rs / "specs/rs/spec.md").write_text(
                "# RS\n\n## Purpose\nRS.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-RS-001] RS\nThe system SHALL resync v1.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** v1\n",
                encoding="utf-8",
            )
            (ch_rs / "tasks.md").write_text("## File Plan\n- [Create] `src/rs.py`\n\n## 1. Impl\n- [x] 1.1 RS [REQ-RS-001] — verify: pytest\n", encoding="utf-8")
            spec_check.merge_change(ch_rs, repo / "specs", write=True, retire=set())
            subprocess.run(["git", "add", "-A"], cwd=repo, env=env_git, check=True)
            subprocess.run(["git", "commit", "-qm", "rs merged unarchived"], cwd=repo, env=env_git, check=True)
            wt_rs = td / "wt_rs"
            subprocess.run(["git", "worktree", "add", "-q", "-b", "resync-wt", str(wt_rs), "resync-br"], cwd=repo, env=env_git, check=True)
            # Re-running merge --write in wt_rs after updating delta v1 -> v2 MUST cleanly resync using the shared receipt!
            (wt_rs / "specs/changes/c-rs/specs/rs/spec.md").write_text(
                "# RS\n\n## Purpose\nRS.\n\n## ADDED Requirements\n\n"
                "### Requirement: [REQ-RS-001] RS\nThe system SHALL resync v2.\n\n#### Scenario: ok\n- **WHEN** ok\n- **THEN** v2\n",
                encoding="utf-8",
            )
            spec_check.merge_change(wt_rs / "specs/changes/c-rs", wt_rs / "specs", write=True, retire=set())
            self.assertIn("resync v2", (wt_rs / "specs/rs/spec.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
