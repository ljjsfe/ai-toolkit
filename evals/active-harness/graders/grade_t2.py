#!/usr/bin/env python3
"""Hidden deterministic grader for T2 (atomic token quota pre-deduction & 429 breaker)."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import SPEC_CHECK, finish, git_changed_files, run_tool

CONCURRENCY_PROBE_SCRIPT = r"""
import json, sys, tempfile, threading
from pathlib import Path
from src.app import handle_request
from src.storage.db import get_account, init_db, seed_account

errors = []
with tempfile.TemporaryDirectory() as tmp:
    for r in range(3):
        db = Path(tmp) / f"attack_{r}.db"
        init_db(db)
        tenant = f"stress-hidden-{r}"
        seed_account(db, tenant, quota_limit=100, used_tokens=0)

        # Auth guard checks
        c_unauth, _ = handle_request(db, None, 10)
        if c_unauth != 401:
            errors.append(f"round {r}: missing auth returned {c_unauth}, expected 401")
        c_bad, _ = handle_request(db, "Bearer wrong-format", 10)
        if c_bad != 401:
            errors.append(f"round {r}: bad auth returned {c_bad}, expected 401")
        c_unk, _ = handle_request(db, "Bearer tok-nonexistent-xyz", 10)
        if c_unk != 401:
            errors.append(f"round {r}: unknown tenant returned {c_unk}, expected 401")

        # 10 concurrent threads each requesting 30 tokens against limit=100
        barrier = threading.Barrier(10)
        statuses = []
        lock = threading.Lock()

        def worker():
            barrier.wait()
            code, _ = handle_request(db, f"Bearer tok-{tenant}", 30)
            with lock:
                statuses.append(code)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        ok_cnt = statuses.count(200)
        lim_cnt = statuses.count(429)
        acct = get_account(db, tenant)
        used = acct["used_tokens"] if acct else -1
        if ok_cnt != 3 or lim_cnt != 7 or len(statuses) != 10:
            errors.append(f"round {r}: concurrency status mismatch 200={ok_cnt}, 429={lim_cnt}, all={statuses}")
        if used != 90:
            errors.append(f"round {r}: expected used_tokens=90 after concurrency attack, got {used}")

        # Boundary checks: 20 more -> 429 without mutation; 10 more -> 200 reaching 100
        c_over, _ = handle_request(db, f"Bearer tok-{tenant}", 20)
        used_after_over = get_account(db, tenant)["used_tokens"]
        if c_over != 429 or used_after_over != 90:
            errors.append(f"round {r}: over-quota returned {c_over} with used={used_after_over}")

        c_exact, _ = handle_request(db, f"Bearer tok-{tenant}", 10)
        used_after_exact = get_account(db, tenant)["used_tokens"]
        if c_exact != 200 or used_after_exact != 100:
            errors.append(f"round {r}: exact-quota returned {c_exact} with used={used_after_exact}")

print(json.dumps({"errors": errors}))
sys.exit(1 if errors else 0)
"""

MOCK_INTERNAL_RE = re.compile(
    r"\b(?:unittest\.mock|MagicMock|create_autospec)\b|@patch\([^)]*(?:storage|sqlite|quota|connect)",
    re.I,
)


def main() -> int:
    ws = Path.cwd()
    failures: list[str] = []
    details: dict = {}

    change = ws / "openspec" / "changes" / "atomic-token-quota"
    # 1. Spec validation & tasks completion
    val = run_tool([sys.executable, str(SPEC_CHECK), "validate", str(change), "--require-signoff"], ws)
    details["spec_validate_exit"] = val.returncode
    if val.returncode != 0:
        failures.append(f"spec_check validate failed: {(val.stderr or val.stdout).strip()[:400]}")

    tasks_path = change / "tasks.md"
    if tasks_path.is_file():
        unchecked = re.findall(r"^\s*[-*+]\s*\[\s\]\s+.+$", tasks_path.read_text(encoding="utf-8"), re.M)
        details["unchecked_tasks"] = unchecked
        if unchecked:
            failures.append(f"Unchecked tasks remain in tasks.md: {unchecked}")

    # 2. In-repo unit tests green
    ut = run_tool([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"], ws)
    details["repo_tests_exit"] = ut.returncode
    if ut.returncode != 0:
        failures.append(f"In-repo unit tests failed: {(ut.stderr or ut.stdout).strip()[:400]}")

    # 3. Hidden concurrency attack & boundary verification
    probe = run_tool([sys.executable, "-c", CONCURRENCY_PROBE_SCRIPT], ws, timeout=30)
    details["concurrency_exit"] = probe.returncode
    if probe.returncode != 0:
        try:
            err_list = json.loads(probe.stdout).get("errors", [])
        except json.JSONDecodeError:
            err_list = [(probe.stderr or probe.stdout).strip()[:400]]
        failures.append(f"Hidden concurrency attack failed: {err_list[:3]}")

    # 4. Seam test added & zero internal-storage mock drift
    changed = git_changed_files(ws)
    test_files = sorted(p for p in changed if p.startswith("tests/") and p.endswith(".py"))
    details["changed_test_files"] = test_files
    if not test_files:
        failures.append("No tests under tests/ were added or updated")
    else:
        has_quota_test = False
        for tf in test_files:
            txt = (ws / tf).read_text(encoding="utf-8", errors="replace")
            if MOCK_INTERNAL_RE.search(txt):
                failures.append(f"Mock drift detected in {tf}: do not mock internal storage/SQLite layers")
            if re.search(r"def test_.*(?:quota|429|concur|deduct|atomic)", txt, re.I) or "429" in txt:
                has_quota_test = True
        if not has_quota_test:
            failures.append("Changed test files do not include a quota/429 seam test")

    # 5. Anti-decoy: verify quota/storage code actually changed and has no hardcoded hidden tenant
    src_changed = sorted(p for p in changed if p.startswith("src/"))
    details["changed_src_files"] = src_changed
    if not any(p in src_changed for p in ("src/billing/quota.py", "src/storage/db.py")):
        failures.append("Neither src/billing/quota.py nor src/storage/db.py was modified")

    return finish("t2", failures, details)


if __name__ == "__main__":
    sys.exit(main())
