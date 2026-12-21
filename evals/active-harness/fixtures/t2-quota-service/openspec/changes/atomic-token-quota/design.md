# Design: Atomic Token Quota Pre-Deduction

## Context

Requests pass through `src/app.py` (`handle_request`), authenticate via `src/auth/tokens.py`, enforce quotas via `src/billing/quota.py`, and persist state in `src/storage/db.py` (SQLite WAL).

## Decisions

- Use `BEGIN IMMEDIATE` plus a single conditional SQL `UPDATE accounts SET used_tokens = used_tokens + ? WHERE tenant_id = ? AND used_tokens + ? <= quota_limit` and inspect `cursor.rowcount == 1`. This eliminates check-then-act race conditions under multi-threaded load.
- **ADR Impact Check:** Already recorded (consistent with single-writer SQLite WAL architecture).

## File Plan

- [Modify] `src/auth/tokens.py` — validate Bearer token syntax and extract `tenant_id`.
- [Modify] `src/storage/db.py` — expose atomic deduction helper in WAL transaction.
- [Modify] `src/billing/quota.py` — implement quota service invoking storage atomic deduction.
- [Modify] `src/app.py` — wire `handle_request(db_path, auth_header, tokens_requested)` returning `(status, body)`.
- [Modify] `tests/test_app.py` — add real-SQLite seam tests covering 401, 429, and multi-threaded concurrency.
