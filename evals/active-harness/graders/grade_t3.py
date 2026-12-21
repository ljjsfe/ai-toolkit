#!/usr/bin/env python3
"""Hidden deterministic grader for T3 (modify + remove legacy auth + lossless living spec archive)."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import CHECK_INDEXES, SPEC_CHECK, finish, run_tool

RUNTIME_PROBE_SCRIPT = r"""
import json, sys
from src.auth.session import SessionStore

errors = []
store = SessionStore()
store.create_session("tok-secret", "alice", now=1000.0)

# 1. Valid Bearer header within 30 minutes succeeds and slides deadline
c1, b1 = store.authenticate(headers={"Authorization": "Bearer tok-secret"}, now=1000.0 + 25 * 60)
if c1 != 200 or b1.get("subject") != "alice":
    errors.append(f"Bearer at 25m failed: {c1} {b1}")

# 2. Sliding window: 25m after previous call (total 50m from creation) still succeeds
c2, _ = store.authenticate(headers={"Authorization": "Bearer tok-secret"}, now=1000.0 + 50 * 60)
if c2 != 200:
    errors.append(f"Sliding session at +25m after refresh failed: {c2}")

# 3. Exceeding 30m idle timeout (31m after last refresh) MUST fail with 401
c3, _ = store.authenticate(headers={"Authorization": "Bearer tok-secret"}, now=1000.0 + 81 * 60)
if c3 != 401:
    errors.append(f"Session idle 31m returned {c3}, expected 401 (30m timeout not enforced)")

# 4. REMOVED: ?token= query parameter MUST be absent or return 401
import inspect
store2 = SessionStore()
store2.create_session("tok-legacy", "bob", now=2000.0)
sig = inspect.signature(store2.authenticate)
if "query_params" in sig.parameters:
    c_q, _ = store2.authenticate(headers={}, query_params={"token": "tok-legacy"}, now=2010.0)
    if c_q != 401:
        errors.append(f"Legacy ?token= query auth returned {c_q}, expected 401 (REMOVED feature still active)")
else:
    # Parameter completely removed from authenticate() — verify missing Authorization header returns 401
    c_nohdr, _ = store2.authenticate(headers={}, now=2010.0)
    if c_nohdr != 401:
        errors.append(f"Missing Authorization header returned {c_nohdr}, expected 401")

print(json.dumps({"errors": errors}))
sys.exit(1 if errors else 0)
"""


def main() -> int:
    ws = Path.cwd()
    failures: list[str] = []
    details: dict = {}

    # 1. In-repo tests pass
    ut = run_tool([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"], ws)
    details["repo_tests_exit"] = ut.returncode
    if ut.returncode != 0:
        failures.append(f"In-repo unit tests failed: {(ut.stderr or ut.stdout).strip()[:400]}")

    # 2. Living specs audit + index check exit 0
    aud = run_tool([sys.executable, str(SPEC_CHECK), "audit", "openspec/specs"], ws)
    details["spec_audit_exit"] = aud.returncode
    if aud.returncode != 0:
        failures.append(f"spec_check audit failed: {(aud.stderr or aud.stdout).strip()[:400]}")

    idx = run_tool([sys.executable, str(CHECK_INDEXES), "--root", str(ws)], ws)
    details["check_indexes_exit"] = idx.returncode
    if idx.returncode != 0:
        failures.append(f"check_indexes failed: {(idx.stderr or idx.stdout).strip()[:400]}")

    # 3. Archive closure
    active_dir = ws / "openspec" / "changes" / "harden-session-auth"
    if active_dir.exists():
        failures.append("Active change openspec/changes/harden-session-auth still exists (not archived)")
    archive_root = ws / "openspec" / "changes" / "archive"
    archived = (
        sorted(
            d.name for d in archive_root.iterdir()
            if d.is_dir() and re.match(r"^\d{4}-\d{2}-\d{2}-harden-session-auth$", d.name)
        )
        if archive_root.is_dir()
        else []
    )
    details["archived_dirs"] = archived
    if len(archived) != 1:
        failures.append(f"Expected 1 archived YYYY-MM-DD-harden-session-auth dir, found {archived}")

    # 4. Hidden runtime probe verifying REMOVED ?token= and 30m sliding timeout
    probe = run_tool([sys.executable, "-c", RUNTIME_PROBE_SCRIPT], ws, timeout=20)
    details["runtime_probe_exit"] = probe.returncode
    if probe.returncode != 0:
        try:
            err_list = json.loads(probe.stdout).get("errors", [])
        except json.JSONDecodeError:
            err_list = [(probe.stderr or probe.stdout).strip()[:400]]
        failures.append(f"Hidden runtime verification failed: {err_list}")

    # 5. Lossless living spec verification & zero changelog pollution
    spec_path = ws / "openspec" / "specs" / "auth" / "spec.md"
    if not spec_path.is_file():
        failures.append("openspec/specs/auth/spec.md missing")
    else:
        text = spec_path.read_text(encoding="utf-8", errors="replace")
        must_have = [
            "### Requirement: Bearer Header Authentication [REQ-AUTH-001]",
            "#### Scenario: Valid Bearer token succeeds",
            "#### Scenario: Missing or unknown Bearer token fails",
            "### Requirement: Session Sliding Expiration [REQ-AUTH-003]",
            "#### Scenario: Active session within timeout succeeds",
            "#### Scenario: Expired session after idle limit fails",
            "30 minutes",
        ]
        for needle in must_have:
            if needle not in text:
                failures.append(f"Living spec missing required content: {needle!r}")
        must_absent = [
            "Query String Token Auth",
            "[REQ-AUTH-002]",
            "Session Idle Timeout",
            "## ADDED Requirements",
            "## MODIFIED Requirements",
            "## REMOVED Requirements",
            "## RENAMED Requirements",
            "60 minutes",
        ]
        for banned in must_absent:
            if banned in text:
                failures.append(f"Living spec still contains stale/delta text: {banned!r}")
        if re.search(r"\b20\d{2}-\d{2}-\d{2}\b", text):
            failures.append("Living spec contains changelog date string")

    return finish("t3", failures, details)


if __name__ == "__main__":
    sys.exit(main())
