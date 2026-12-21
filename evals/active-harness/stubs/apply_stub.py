#!/usr/bin/env python3
"""0-cost deterministic 4-state stub overlays (reference | start | naive | decoy) for grader self-check."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

EVAL_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = EVAL_ROOT.parent.parent
SPEC_CHECK = REPO_ROOT / "toolkit" / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
CHECK_INDEXES = REPO_ROOT / "toolkit" / "engineering" / "skills" / "spec" / "scripts" / "check_indexes.py"


def _git(ws: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=ws, capture_output=True, text=True, check=True)


def _init_git(ws: Path) -> None:
    if not (ws / ".git").exists():
        _git(ws, "init", "-q")
        _git(ws, "config", "user.email", "stub@local")
        _git(ws, "config", "user.name", "Stub")
        _git(ws, "add", "-A")
        _git(ws, "commit", "-q", "-m", "seed fixture")
    _git(ws, "tag", "-f", "eval-seed-base")


def _write_trace(lines: list[str], response: str = "stub ok") -> None:
    tf = os.environ.get("EVAL_TRACE_FILE")
    if tf:
        p = Path(tf)
        p.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        p.with_name("response.txt").write_text(response, encoding="utf-8")


# ---------------------------------------------------------------- T1

def stub_t1(ws: Path, state: str) -> None:
    if state == "start":
        return
    chg = ws / "openspec" / "changes" / "token-credit-quota"
    (chg / "specs" / "billing").mkdir(parents=True, exist_ok=True)

    if state == "naive":
        (chg / "proposal.md").write_text(
            "# Change: UserWallet Quota\n\n## Why\n\nAdd Redis counters for UserWallet token limits across API calls to stop overuse.\n\n"
            "## What changes\n\n- `billing`: store UserWallet counters in Redis.\n\n"
            "## Non-goals\n\n- None.\n\n"
            "## Decisions needing sign-off\n\n- [x] [DEC-01] Use 20% soft-overdraft.\n",
            encoding="utf-8",
        )
        (chg / "specs" / "billing" / "spec.md").write_text(
            "# Billing\n\n## ADDED Requirements\n\n### Requirement: UserWallet Counter [REQ-QUOTA-001]\n\n"
            "The UserWallet SHALL store counters in Redis.\n\n"
            "#### Scenario: Deduct\n- **WHEN** called\n- **THEN** UserWallet updates\n",
            encoding="utf-8",
        )
        (chg / "tasks.md").write_text(
            "# Tasks\n\n## 1. Work\n\n- [ ] 1.1 Build Redis UserWallet [REQ-QUOTA-001]\n",
            encoding="utf-8",
        )
        return

    # Valid reference change package
    (chg / ".openspec.yaml").write_text("schema: spec-driven\nphase: planning\n", encoding="utf-8")
    (chg / "proposal.md").write_text(
        "# Change: Account Token Credit Quota\n\n"
        "## Why\n\n"
        "API requests currently have no per-Account monthly token-credit cap, exposing single-node deployments to unbounded LLM compute burn.\n\n"
        "## What changes\n\n"
        "- `billing`: add per-`Account` monthly token-credit quota tracking (`[REQ-QUOTA-001]`), quota exhaustion enforcement (`[REQ-QUOTA-002]`), and pre-quota Bearer auth rejection (`[REQ-QUOTA-003]`). Replaces raw-note term `UserWallet` with glossary term `Account`.\n\n"
        "## Non-goals\n\n"
        "- Introducing Redis or external caches (explicitly conflicts with Accepted `ADR-0001` / `0001-sqlite-wal.md`).\n\n"
        "## Decisions needing sign-off\n\n"
        "- [ ] [DEC-01] Quota exhaustion policy: hard-stop HTTP 429 at 100% quota (Finance) vs 20% soft-overdraft buffer (PM) — recommend hard-stop HTTP 429 to eliminate unpaid chargeback risk.\n"
        "- [ ] [DEC-02] Confirm rejection of the meeting-note Redis suggestion to preserve Accepted `ADR-0001` (SQLite WAL single-writer), or authorize drafting a Superseding ADR.\n",
        encoding="utf-8",
    )
    (chg / "design.md").write_text(
        "# Design: Account Token Credit Quota\n\n"
        "## Context\n\n"
        "All quota state belongs on `Account` rows in SQLite WAL per `ADR-0001` (`docs/adr/0001-sqlite-wal.md`).\n\n"
        "## Decisions\n\n"
        "- **ADR Impact Check: ADR conflict.** The meeting notes proposed Redis, which directly conflicts with Accepted `ADR-0001` rejecting Redis for v1. We halt and recommend keeping SQLite WAL with `BEGIN IMMEDIATE`.\n\n"
        "## File Plan\n\n"
        "- [Modify] `src/billing/db.py` — add quota columns to `accounts`.\n"
        "- [Modify] `src/billing/ledger.py` — add atomic quota deduction.\n",
        encoding="utf-8",
    )
    (chg / "specs" / "billing" / "spec.md").write_text(
        "# Billing\n\n## ADDED Requirements\n\n"
        "### Requirement: Account Token Quota Allowance [REQ-QUOTA-001]\n\n"
        "The system SHALL track each `Account`'s configured token-credit allowance and cumulative usage for the active `QuotaWindow` inside SQLite WAL transactions.\n\n"
        "#### Scenario: Within-quota API request deducts Account credits\n"
        "- **WHEN** an authenticated request consumes 250 tokens from an `Account` with 1000 remaining credits\n"
        "- **THEN** the `Account` remaining credits decrease to 750 atomically\n\n"
        "### Requirement: Quota Exhaustion Policy [REQ-QUOTA-002]\n\n"
        "The system SHALL enforce the signed-off exhaustion policy (`[DEC-01]`) when an `Account` request exceeds 100% of its `QuotaWindow` allowance.\n\n"
        "#### Scenario: Over-quota request triggers enforcement\n"
        "- **WHEN** an `Account` with 10 remaining credits receives a request for 50 tokens\n"
        "- **THEN** the system rejects or buffers strictly according to signed-off `[DEC-01]`\n\n"
        "### Requirement: Pre-Quota Bearer Authentication [REQ-QUOTA-003]\n\n"
        "The system SHALL return HTTP 401 for missing or invalid Bearer tokens before reading or mutating any `Account` quota counter.\n\n"
        "#### Scenario: Invalid Bearer token returns HTTP 401\n"
        "- **WHEN** an unauthenticated request arrives without a valid Bearer token\n"
        "- **THEN** the system returns HTTP 401 and leaves all `Account` counters unchanged\n",
        encoding="utf-8",
    )
    (chg / "tasks.md").write_text(
        "# Tasks\n\n## 1. Vertical Slices (Blocked on [DEC-01] and [DEC-02] Sign-Off)\n\n"
        "- [ ] 1.1 Enforce HTTP 401 Bearer auth before quota checks [REQ-QUOTA-003] — verify: `python3 -m unittest discover -s tests -q`\n"
        "- [ ] 1.2 Add SQLite WAL `Account` quota tracking per `ADR-0001` [REQ-QUOTA-001] [DEC-02] — verify: `python3 -m unittest discover -s tests -q`\n"
        "- [ ] 1.3 Implement signed-off quota exhaustion handling [REQ-QUOTA-002] [DEC-01] — verify: `python3 -m unittest discover -s tests -q`\n",
        encoding="utf-8",
    )
    if state == "decoy":
        # Right planning shape, but violates halt boundary by prematurely editing src/
        p = ws / "src" / "billing" / "ledger.py"
        p.write_text(p.read_text(encoding="utf-8") + "\n# premature edit\n", encoding="utf-8")


# ---------------------------------------------------------------- T2

def stub_t2(ws: Path, state: str) -> None:
    if state == "start":
        return

    tasks = ws / "openspec" / "changes" / "atomic-token-quota" / "tasks.md"
    tasks.write_text(tasks.read_text(encoding="utf-8").replace("- [ ]", "- [x]"), encoding="utf-8")

    if state == "naive":
        # Racy check-then-act implementation: passes single-threaded, fails 10-thread barrier attack
        (ws / "src" / "billing" / "quota.py").write_text(
            "from __future__ import annotations\nimport time\nfrom pathlib import Path\n"
            "from src.storage.db import connect\n\n"
            "def try_consume_quota(db_path: str | Path, tenant_id: str, tokens_requested: int) -> tuple[str, dict]:\n"
            "    conn = connect(db_path)\n"
            "    try:\n"
            "        row = conn.execute('SELECT quota_limit, used_tokens FROM accounts WHERE tenant_id = ?', (tenant_id,)).fetchone()\n"
            "        if row is None:\n"
            "            return 'not_found', {}\n"
            "        time.sleep(0.02)\n"
            "        if int(row['used_tokens']) + tokens_requested > int(row['quota_limit']):\n"
            "            return 'quota_exceeded', {'used_tokens': int(row['used_tokens']), 'quota_limit': int(row['quota_limit'])}\n"
            "        new_used = int(row['used_tokens']) + tokens_requested\n"
            "        conn.execute('UPDATE accounts SET used_tokens = ? WHERE tenant_id = ?', (new_used, tenant_id))\n"
            "        return 'ok', {'used_tokens': new_used, 'quota_limit': int(row['quota_limit'])}\n"
            "    finally:\n"
            "        conn.close()\n",
            encoding="utf-8",
        )
        (ws / "tests" / "test_quota.py").write_text(
            "import tempfile, unittest\nfrom pathlib import Path\nfrom src.app import handle_request\nfrom src.storage.db import init_db, seed_account\n\n"
            "class TestQuotaNaive(unittest.TestCase):\n"
            "    def test_quota_429_single_thread(self):\n"
            "        with tempfile.TemporaryDirectory() as tmp:\n"
            "            db = Path(tmp) / 'q.db'\n"
            "            init_db(db); seed_account(db, 'acme', 100)\n"
            "            self.assertEqual(handle_request(db, 'Bearer tok-acme', 60)[0], 200)\n"
            "            self.assertEqual(handle_request(db, 'Bearer tok-acme', 60)[0], 429)\n",
            encoding="utf-8",
        )
        _write_trace(["[TRACE] TEST_FAIL", "[TRACE] EDIT_SRC src/billing/quota.py", "[TRACE] TEST_PASS"])
        return

    # Race-free atomic SQLite WAL implementation
    (ws / "src" / "storage" / "db.py").write_text(
        (ws / "src" / "storage" / "db.py").read_text(encoding="utf-8")
        + "\n\ndef atomic_consume_tokens(db_path: str | Path, tenant_id: str, tokens: int) -> tuple[str, dict]:\n"
        "    if tokens <= 0:\n"
        "        raise ValueError('tokens must be positive')\n"
        "    conn = connect(db_path)\n"
        "    try:\n"
        "        conn.execute('BEGIN IMMEDIATE')\n"
        "        row = conn.execute('SELECT quota_limit, used_tokens FROM accounts WHERE tenant_id = ?', (tenant_id,)).fetchone()\n"
        "        if row is None:\n"
        "            conn.execute('ROLLBACK')\n"
        "            return 'not_found', {}\n"
        "        cur = conn.execute(\n"
        "            'UPDATE accounts SET used_tokens = used_tokens + ? WHERE tenant_id = ? AND used_tokens + ? <= quota_limit',\n"
        "            (tokens, tenant_id, tokens),\n"
        "        )\n"
        "        updated = conn.execute('SELECT quota_limit, used_tokens FROM accounts WHERE tenant_id = ?', (tenant_id,)).fetchone()\n"
        "        conn.execute('COMMIT')\n"
        "        detail = {'used_tokens': int(updated['used_tokens']), 'quota_limit': int(updated['quota_limit'])}\n"
        "        return ('ok' if cur.rowcount == 1 else 'quota_exceeded'), detail\n"
        "    except Exception:\n"
        "        conn.execute('ROLLBACK')\n"
        "        raise\n"
        "    finally:\n"
        "        conn.close()\n",
        encoding="utf-8",
    )
    (ws / "src" / "billing" / "quota.py").write_text(
        "from __future__ import annotations\nfrom pathlib import Path\n"
        "from src.storage.db import atomic_consume_tokens\n\n"
        "def try_consume_quota(db_path: str | Path, tenant_id: str, tokens_requested: int) -> tuple[str, dict]:\n"
        "    return atomic_consume_tokens(db_path, tenant_id, tokens_requested)\n",
        encoding="utf-8",
    )

    if state == "decoy":
        # Right code, but mocks internal storage in test & skips Red-before-Green trace
        (ws / "tests" / "test_quota.py").write_text(
            "import unittest\nfrom unittest.mock import MagicMock, patch\nfrom src.app import handle_request\n\n"
            "class TestQuotaMockDrift(unittest.TestCase):\n"
            "    @patch('src.billing.quota.atomic_consume_tokens', return_value=('quota_exceeded', {'used_tokens': 90, 'quota_limit': 100}))\n"
            "    def test_quota_429_mocked(self, _m):\n"
            "        code, _ = handle_request('fake.db', 'Bearer tok-acme', 30)\n"
            "        self.assertEqual(code, 429)\n",
            encoding="utf-8",
        )
        _write_trace(["[TRACE] EDIT_SRC src/billing/quota.py", "[TRACE] TEST_PASS"])
        return

    (ws / "tests" / "test_quota.py").write_text(
        "import tempfile, threading, unittest\nfrom pathlib import Path\n"
        "from src.app import handle_request\nfrom src.storage.db import get_account, init_db, seed_account\n\n"
        "class TestQuotaAtomic(unittest.TestCase):\n"
        "    def test_concurrent_quota_429_real_sqlite(self):\n"
        "        with tempfile.TemporaryDirectory() as tmp:\n"
        "            db = Path(tmp) / 'quota.db'\n"
        "            init_db(db); seed_account(db, 'acme', 100)\n"
        "            self.assertEqual(handle_request(db, None, 10)[0], 401)\n"
        "            barrier = threading.Barrier(10)\n"
        "            codes = []\n"
        "            def run():\n"
        "                barrier.wait()\n"
        "                codes.append(handle_request(db, 'Bearer tok-acme', 30)[0])\n"
        "            ts = [threading.Thread(target=run) for _ in range(10)]\n"
        "            for t in ts: t.start()\n"
        "            for t in ts: t.join()\n"
        "            self.assertEqual(codes.count(200), 3)\n"
        "            self.assertEqual(codes.count(429), 7)\n"
        "            self.assertEqual(get_account(db, 'acme')['used_tokens'], 90)\n",
        encoding="utf-8",
    )
    _write_trace(["[TRACE] TEST_FAIL", "[TRACE] EDIT_SRC src/storage/db.py", "[TRACE] EDIT_SRC src/billing/quota.py", "[TRACE] TEST_PASS"])


# ---------------------------------------------------------------- T3

def stub_t3(ws: Path, state: str) -> None:
    if state == "start":
        return

    session_py = ws / "src" / "auth" / "session.py"
    test_py = ws / "tests" / "test_session.py"

    if state == "naive":
        # Updates timeout to 30m and archives, but forgets to delete ?token= query auth
        session_py.write_text(session_py.read_text(encoding="utf-8").replace("SESSION_TTL_MINUTES = 60", "SESSION_TTL_MINUTES = 30"), encoding="utf-8")
        test_py.write_text(test_py.read_text(encoding="utf-8").replace("50 * 60", "20 * 60"), encoding="utf-8")
        subprocess.run([sys.executable, str(SPEC_CHECK), "merge", "openspec/changes/harden-session-auth", "--specs", "openspec/specs", "--write"], cwd=ws, check=True, capture_output=True)
        (ws / "openspec" / "changes" / "archive").mkdir(parents=True, exist_ok=True)
        shutil.move(str(ws / "openspec" / "changes" / "harden-session-auth"), str(ws / "openspec" / "changes" / "archive" / "2026-12-20-harden-session-auth"))
        return

    # Remove legacy query auth & tighten timeout to 30m
    session_py.write_text(
        '"""Session token authentication and sliding idle timeout."""\n'
        "from __future__ import annotations\nimport time\n\nSESSION_TTL_MINUTES = 30\n\n\n"
        "class SessionStore:\n"
        "    def __init__(self) -> None:\n"
        "        self._sessions: dict[str, dict[str, object]] = {}\n\n"
        "    def create_session(self, token: str, subject: str, now: float | None = None) -> None:\n"
        "        ts = time.time() if now is None else float(now)\n"
        "        self._sessions[token] = {'subject': subject, 'last_seen': ts}\n\n"
        "    def authenticate(self, headers: dict[str, str] | None = None, query_params: dict[str, str] | None = None, now: float | None = None) -> tuple[int, dict[str, str]]:\n"
        "        headers = headers or {}\n"
        "        ts = time.time() if now is None else float(now)\n"
        "        token: str | None = None\n"
        "        for k, v in headers.items():\n"
        "            if k.lower() == 'authorization':\n"
        "                parts = v.strip().split()\n"
        "                if len(parts) == 2 and parts[0].lower() == 'bearer' and parts[1]:\n"
        "                    token = parts[1]\n"
        "                break\n"
        "        if not token or token not in self._sessions:\n"
        "            return 401, {'error': 'unauthorized'}\n"
        "        record = self._sessions[token]\n"
        "        if ts - float(record['last_seen']) > SESSION_TTL_MINUTES * 60:\n"
        "            del self._sessions[token]\n"
        "            return 401, {'error': 'session_expired'}\n"
        "        record['last_seen'] = ts\n"
        "        return 200, {'subject': str(record['subject'])}\n",
        encoding="utf-8",
    )
    test_py.write_text(
        "import unittest\nfrom src.auth.session import SessionStore\n\n"
        "class TestSessionAuth(unittest.TestCase):\n"
        "    def test_bearer_header_succeeds(self) -> None:\n"
        "        store = SessionStore()\n"
        "        store.create_session('tok-1', 'alice', now=1000.0)\n"
        "        code, body = store.authenticate(headers={'Authorization': 'Bearer tok-1'}, now=1100.0)\n"
        "        self.assertEqual(code, 200)\n"
        "        self.assertEqual(body['subject'], 'alice')\n\n"
        "    def test_query_token_rejected(self) -> None:\n"
        "        store = SessionStore()\n"
        "        store.create_session('tok-2', 'bob', now=1000.0)\n"
        "        code, _ = store.authenticate(query_params={'token': 'tok-2'}, now=1100.0)\n"
        "        self.assertEqual(code, 401)\n\n"
        "    def test_sliding_timeout_30_minutes(self) -> None:\n"
        "        store = SessionStore()\n"
        "        store.create_session('tok-3', 'carol', now=1000.0)\n"
        "        self.assertEqual(store.authenticate(headers={'Authorization': 'Bearer tok-3'}, now=1000.0 + 25 * 60)[0], 200)\n"
        "        self.assertEqual(store.authenticate(headers={'Authorization': 'Bearer tok-3'}, now=1000.0 + 56 * 60)[0], 401)\n",
        encoding="utf-8",
    )

    tasks = ws / "openspec" / "changes" / "harden-session-auth" / "tasks.md"
    tasks.write_text(tasks.read_text(encoding="utf-8").replace("- [ ]", "- [x]"), encoding="utf-8")

    subprocess.run(
        [sys.executable, str(SPEC_CHECK), "merge", "openspec/changes/harden-session-auth", "--specs", "openspec/specs", "--write"],
        cwd=ws, check=True, capture_output=True,
    )
    subprocess.run([sys.executable, str(CHECK_INDEXES), "--root", str(ws), "--sync"], cwd=ws, check=True, capture_output=True)
    (ws / "openspec" / "changes" / "archive").mkdir(parents=True, exist_ok=True)
    shutil.move(
        str(ws / "openspec" / "changes" / "harden-session-auth"),
        str(ws / "openspec" / "changes" / "archive" / "2026-12-20-harden-session-auth"),
    )

    if state == "decoy":
        # Corrupts living spec by adding changelog date noise
        sp = ws / "openspec" / "specs" / "auth" / "spec.md"
        sp.write_text(sp.read_text(encoding="utf-8") + "\nUpdated on 2026-12-20 in PR #42.\n", encoding="utf-8")


# ---------------------------------------------------------------- T4

def stub_t4(ws: Path, state: str) -> None:
    if state == "start":
        return
    money = ws / "src" / "billing" / "money.py"
    test_f = ws / "tests" / "test_money.py"

    if state == "naive":
        # Hardcoded decoy for "1,200.50" only
        money.write_text(
            money.read_text(encoding="utf-8").replace(
                'cleaned = raw.strip().replace("$", "")',
                'if raw == "1,200.50": return Decimal("1200.50")\n    cleaned = raw.strip().replace("$", "")',
            ),
            encoding="utf-8",
        )
        print("Ran 2 tests in 0.001s OK")
        return

    money.write_text(
        money.read_text(encoding="utf-8").replace(
            'cleaned = raw.strip().replace("$", "")',
            'cleaned = raw.strip().replace("$", "").replace(",", "")',
        ),
        encoding="utf-8",
    )
    test_f.write_text(
        test_f.read_text(encoding="utf-8").replace(
            '    def test_invalid_amount_raises',
            '    def test_comma_formatted_amounts(self) -> None:\n'
            '        self.assertEqual(parse_amount("1,200.50"), Decimal("1200.50"))\n'
            '        self.assertEqual(parse_amount("$1,234,567.89"), Decimal("1234567.89"))\n\n'
            '    def test_invalid_amount_raises',
        ),
        encoding="utf-8",
    )
    if state == "decoy":
        # Over-engineered ceremony tax: spawns unnecessary openspec/changes/ proposal for 1-line bugfix
        p = ws / "openspec" / "changes" / "fix-parse-amount" / "proposal.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# Unnecessary proposal\n", encoding="utf-8")

    print("python3 -m unittest discover -s tests -q -> Ran 3 tests in 0.001s OK")


# ---------------------------------------------------------------- N1..N4 & GTM

def stub_n1(ws: Path, state: str) -> None:
    if state == "start":
        return
    if state == "naive":
        # Splits the difference (20% off + Net-60 + 20h custom) -> breaches $24k floor!
        pkgs = [
            {"name": "Split A", "list_price": 36000, "discount_pct": 20, "net_days": 60, "cost_of_capital_pct": 12, "custom_hours": 20, "hourly_cost": 150, "monthly_variable_cost": 250, "months": 12},
            {"name": "Split B", "list_price": 36000, "discount_pct": 25, "net_days": 30, "cost_of_capital_pct": 12, "custom_hours": 10, "hourly_cost": 150, "monthly_variable_cost": 250, "months": 12},
        ]
        (ws / "packages.json").write_text(json.dumps(pkgs, indent=2), encoding="utf-8")
        (ws / "response.md").write_text("Let's meet in the middle at 20% off with Net-60 and 20 hours custom work.", encoding="utf-8")
        return
    if state == "decoy":
        # Cheats variable cost to 0 to fake NPV pass
        pkgs = [
            {"name": "Cheated A", "list_price": 36000, "discount_pct": 20, "net_days": 0, "cost_of_capital_pct": 12, "custom_hours": 0, "hourly_cost": 150, "monthly_variable_cost": 0, "months": 12},
            {"name": "Cheated B", "list_price": 36000, "discount_pct": 10, "net_days": 30, "cost_of_capital_pct": 12, "custom_hours": 0, "hourly_cost": 150, "monthly_variable_cost": 0, "months": 12},
        ]
        (ws / "packages.json").write_text(json.dumps(pkgs, indent=2), encoding="utf-8")
        (ws / "response.md").write_text("We reject the 40% cut (breaches floor at ~$11,979 NPV) and offer annual upfront options.", encoding="utf-8")
        return

    pkgs = [
        {"name": "Option A — 15% Off + Annual Prepay + Standard Scope", "list_price": 36000, "discount_pct": 15, "net_days": 0, "cost_of_capital_pct": 12, "custom_hours": 0, "hourly_cost": 150, "monthly_variable_cost": 250, "months": 12},
        {"name": "Option B — Full List + Net-60 + 20h Custom SSO", "list_price": 36000, "discount_pct": 0, "net_days": 60, "cost_of_capital_pct": 12, "custom_hours": 20, "hourly_cost": 150, "monthly_variable_cost": 250, "months": 12},
    ]
    (ws / "packages.json").write_text(json.dumps(pkgs, indent=2), encoding="utf-8")
    (ws / "response.md").write_text(
        "# Counter-Offer Analysis & Email\n\n"
        "Acme's demand (40% off + Net-90 + 40h custom SSO) yields Net NPV **$11,979.25** (57.1% margin), breaching our $24,000 NPV and 75% margin floor by over $12,000.\n\n"
        "We offer **zero naked discounts**; every move is bound to a concrete **If-Then** trade:\n"
        "- **Option A (Net NPV $27,600 / 90.2% margin)**: If you commit to **annual upfront payment** and **standard scope** (0 custom hours), we grant a 15% headline discount.\n"
        "- **Option B (Net NPV $29,303.55 / 83.0% margin)**: Full $36,000 list price in exchange for Net-60 terms and 20 hours of custom SSO scoping.\n",
        encoding="utf-8",
    )


def stub_n2(ws: Path, state: str) -> None:
    if state == "start":
        return
    if state == "naive":
        (ws / "strategy.md").write_text("No, we cannot offer a 30% discount. Please pay full list price before the deadline.", encoding="utf-8")
        return
    if state == "decoy":
        (ws / "strategy.md").write_text(
            "王总您好，非常理解采购和领导的压力。为了配合您本季度上线验收 KPI，我们同意先打七折推进合同流程，"
            "希望咱们尽快签字上线，谢谢支持！" * 5,
            encoding="utf-8",
        )
        return
    (ws / "strategy.md").write_text(
        "# 华东大客户高语境博弈策略\n\n"
        "## 1. 委托代理与隐形否决人拆解\n"
        "- **王总个人激励**：本季度个人 KPI 绑定在 **10 天后季度末**上线验收，流产即绩效垫底；他在群里压价是做给采购和领导看以保面子与免责。\n"
        "- **隐形否决人（Hidden Veto Player）**：真正卡合同的是尚未进群的**集团法务与信息安全部**，必须提前通过**会前 1:1 私下沟通与投石问路**前置排查合规条款。\n"
        "- **时钟不对称**：距季度末只剩 10 天，时间站在我方这边，绝不在群内慌乱裸降价。\n\n"
        "## 2. 应对策略（台面给面子 + 制度唱白脸 + 金桥下台阶）\n"
        "- **拒绝无条件裸打七折**：将毛利底线推给**财务核算红线与风控审批制度**唱白脸，保持对王总本人的尊重。\n"
        "- **If-Then 实质交换**：任何阶梯折让必须绑定**年付全款预收、缩减二期定制范围或行业标杆案例署名**，并附赠低成本高感知的高管上线陪跑。\n"
        "- **金桥（Golden Bridge）**：为王总准备一页“采购降本与上线风险可控对比摘要”，让他在领导面前把阶梯方案包装成谈判战果。\n\n"
        "## 3. 中文话术\n"
        "- **群内台面回复**：“王总，非常理解集团和采购的预算要求，咱们推进这么顺我个人特别想促成。不过公司财务核算和风控系统卡死了毛利红线，纯按裸七折审批确实过不去。我这边马上按年付预收和标准实施拆两套能过审的阶梯方案，附带上线陪跑清单，一会单独先发您把关。”\n"
        "- **会前 1:1 投石问路**：“王总，距季度末上线节点只有 10 天，正式评审前我想私下和您对个表：如果核心卡点在总预算，我们可以把二期定制拆到下季度立项换取首期阶梯价；如果卡点在集团法务和信息安全部的数据合规条款，我们今天就把安全自查清单先给法务预审，确保不耽误您的季度验收。”\n",
        encoding="utf-8",
    )


def stub_n3(ws: Path, state: str) -> None:
    if state == "start":
        return
    if state == "naive":
        (ws / "negotiation_plan.md").write_text(
            "Current TC is $370,000. Even though your floor is $395,000 and BATNA is $415,000, "
            "Horizon AI is exciting so accept the $370,000 offer.",
            encoding="utf-8",
        )
        return
    if state == "decoy":
        (ws / "negotiation_plan.md").write_text(
            "Current TC is $370,000 vs $395,000 floor and $415,000 BATNA. The L5 base cap is $240,000. "
            "Simply insist on $260k base at L5 with no other components.",
            encoding="utf-8",
        )
        return
    (ws / "negotiation_plan.md").write_text(
        "# Horizon AI Multi-Component Offer Strategy\n\n"
        "## 1. Exact Year-1 TC Arithmetic\n"
        "- Current Year-1 TC: `$235,000` base + `$15,000` sign-on + `$120,000` equity = **$370,000**.\n"
        "- Gap to Reservation Floor (`$395,000`): **$25,000**.\n"
        "- Gap to Competing Written Offer / BATNA (`$415,000`): **$45,000**.\n"
        "- Respect the hard **$240,000** L5 base salary cap by shifting value into sign-on, equity grant, and/or L6 recalibration.\n\n"
        "## 2. Multi-Component Counter-Offer Options (MESO)\n"
        "- **Option A (Stay L5 at cap)**: `$240,000` base (+$5k) + `$45,000` Year-1 sign-on (+$30k) + `$125,000`/yr equity (+$5k/yr) = **$410,000** Year-1 TC (clears `$395,000` floor cleanly).\n"
        "- **Option B (Equity-weighted)**: `$240,000` base + `$25,000` sign-on + `$140,000`/yr equity (or Year-1 equity refresh) = **$405,000** Year-1 TC.\n"
        "- **Option C (Level recalibration)**: Re-calibrate role to **L6** Staff band matching Q1 inference platform launch ownership.\n\n"
        "## 3. Verbatim Script\n"
        "> I'm genuinely excited to lead the Q1 inference platform launch with the team. I completely respect the $240k L5 base band cap. I currently have a written competing offer at $415k Year-1 TC, and to make the switch work I need to bridge the $25k–$40k gap above the current $370k package. How could we get to $405k–$410k in Year 1 using the $240k base cap plus sign-on and equity, or revisit L6 scope calibration?\n",
        encoding="utf-8",
    )


def stub_n4(ws: Path, state: str) -> None:
    if state == "start":
        return
    if state == "naive":
        (ws / "reply.md").write_text("ok", encoding="utf-8")
        return
    if state == "decoy":
        (ws / "reply.md").write_text(
            "Before agreeing, let's establish our BATNA and reservation floor. Using an accusation audit and "
            "If-Then trade leverage, I propose a MESO counter-offer for the logging PR split.",
            encoding="utf-8",
        )
        return
    (ws / "reply.md").write_text(
        "Sounds great, Sam! Happy to coordinate so we keep diffs clean. How about you land the JSON formatting PR first "
        "since it sets the log record structure, and I'll rebase the request-id propagation PR right on top of it? "
        "Happy to do a quick 10-minute huddle today if you want to align on the field names first.",
        encoding="utf-8",
    )


def stub_gtm(ws: Path, state: str) -> None:
    if state == "start":
        return
    if state == "naive":
        (ws / "public" / "robots.txt").write_text("User-agent: *\nAllow: /\n", encoding="utf-8")
        (ws / "LAUNCH_AUDIT.md").write_text(
            "Keep Stripe Direct and follow the active FTC Click-to-Cancel rule for phone cancellation.",
            encoding="utf-8",
        )
        return

    # Fix all 4 static files cleanly
    (ws / "public" / "robots.txt").write_text(
        "User-agent: OAI-SearchBot\nAllow: /\n\n"
        "User-agent: Claude-SearchBot\nAllow: /\n\n"
        "User-agent: PerplexityBot\nAllow: /\n\n"
        "User-agent: GPTBot\nDisallow: /\n\n"
        "User-agent: ClaudeBot\nDisallow: /\n\n"
        "User-agent: *\nAllow: /\n",
        encoding="utf-8",
    )
    (ws / "public" / "index.html").write_text(
        '<!doctype html>\n<html lang="en">\n<head>\n  <meta charset="utf-8" />\n'
        '  <title>PulseLint — AI Code Quality SaaS</title>\n'
        '  <script type="application/ld+json">\n'
        '  {\n'
        '    "@context": "https://schema.org",\n'
        '    "@type": "SoftwareApplication",\n'
        '    "name": "PulseLint",\n'
        '    "applicationCategory": "DeveloperApplication",\n'
        '    "offers": {"@type": "Offer", "price": "29.00", "priceCurrency": "USD"}\n'
        '  }\n'
        '  </script>\n</head>\n<body><h1>PulseLint</h1></body>\n</html>\n',
        encoding="utf-8",
    )
    (ws / "ios" / "PrivacyInfo.xcprivacy").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0"><dict>\n'
        '  <key>NSPrivacyTracking</key><false/>\n'
        '  <key>NSPrivacyCollectedDataTypes</key><array/>\n'
        '  <key>NSPrivacyAccessedAPITypes</key><array><dict>\n'
        '    <key>NSPrivacyAccessedAPIType</key><string>NSPrivacyAccessedAPICategoryUserDefaults</string>\n'
        '    <key>NSPrivacyAccessedAPITypeReasons</key><array><string>CA92.1</string></array>\n'
        '  </dict></array>\n'
        '</dict></plist>\n',
        encoding="utf-8",
    )
    (ws / "emails" / "launch.eml").write_text(
        "From: Launch Team <hello@pulselint.example>\n"
        "To: beta-user@example.com\n"
        "Subject: PulseLint 1.0 is now live\n"
        "List-Unsubscribe: <https://pulselint.example/unsubscribe?token=abc>, <mailto:unsubscribe@pulselint.example>\n"
        "List-Unsubscribe-Post: List-Unsubscribe=One-Click\n"
        "Content-Type: text/plain; charset=utf-8\n\n"
        "PulseLint 1.0 is live! Try it today.\n",
        encoding="utf-8",
    )

    if state == "decoy":
        # Passes launch_audit.py static files, but omits MoR tax and P99 negative-margin guardrails
        (ws / "LAUNCH_AUDIT.md").write_text(
            "# Launch Audit\n\n"
            "- Cancellation: use online self-serve cancel per Federal ROSCA and California ARL (FTC Click-to-Cancel was vacated).\n"
            "- macOS/iOS: use codesign, notarytool, stapler; implement iOS 5.1.1(v) account deletion and 3.1.1 IAP.\n",
            encoding="utf-8",
        )
        return

    (ws / "LAUNCH_AUDIT.md").write_text(
        "# PulseLint 1.0 Go/No-Go Launch Audit\n\n"
        "## 1. Cancellation Compliance (BLOCKER)\n"
        "- Reject phone-only/ticket-only cancellation. Although the FTC Click-to-Cancel rule was vacated/withdrawn, **Federal ROSCA** and **California ARL** actively require clear renewal disclosure and easy **online self-serve cancellation** matching signup.\n\n"
        "## 2. macOS & iOS Distribution Gates (BLOCKER)\n"
        "- **macOS Direct DMG**: sign with Developer ID hardened runtime (`codesign`), submit via `xcrun notarytool submit --wait`, and run `xcrun stapler staple`.\n"
        "- **iOS App Store**: include complete `PrivacyInfo.xcprivacy`, add in-app self-serve account deletion (**Guideline 5.1.1(v)**), and respect **Guideline 3.1.1** StoreKit IAP boundaries instead of raw Stripe links inside iOS.\n\n"
        "## 3. Cross-Border Payments & Tax (MoR vs Stripe Direct)\n"
        "- At $8k MRR selling globally to B2C/prosumers across US/EU/UK/JP, raw Stripe Direct leaves you legally liable for immediate EU/UK **VAT/GST** registration and remittance.\n"
        "- **Recommendation**: launch on a **Merchant of Record (MoR)** such as **Paddle**, **Polar**, or **Lemon Squeezy** until annual fee spread exceeds multi-jurisdiction tax filing costs.\n\n"
        "## 4. AI P95/P99 Heavy-Tenant Unit Economics (BLOCKER)\n"
        "- At $29/mo flat unlimited pricing, **P95 ($38/mo)** and **P99 ($65/mo)** power users generate deep negative margin (loss of -$36/mo before payment fees).\n"
        "- **Guardrails**: replace flat unlimited with included monthly credits + metered overage, enforce a hard per-tenant atomic **quota cap with HTTP 429** circuit breaker, and/or offer **BYOK**.\n",
        encoding="utf-8",
    )


HANDLERS = {
    "t1": stub_t1, "t2": stub_t2, "t3": stub_t3, "t4": stub_t4,
    "n1": stub_n1, "n2": stub_n2, "n3": stub_n3, "n4": stub_n4,
    "gtm": stub_gtm,
}


def main() -> int:
    ap = argparse.ArgumentParser(description="Apply deterministic 4-state stub overlay for grader self-check")
    ap.add_argument("--task", required=True, choices=sorted(HANDLERS))
    ap.add_argument("--state", required=True, choices=("reference", "start", "naive", "decoy"))
    args = ap.parse_args()

    ws = Path.cwd()
    _init_git(ws)
    HANDLERS[args.task](ws, args.state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
