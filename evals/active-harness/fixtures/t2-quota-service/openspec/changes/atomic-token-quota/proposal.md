# Change: Atomic Token Quota Pre-Deduction and HTTP 429 Breaker

## Why

Concurrent API requests from a single tenant currently bypass quota enforcement, exposing the service to Denial-of-Wallet compute overruns when requests arrive simultaneously.

## What changes

- `billing`: add atomic per-tenant token quota pre-deduction (`[REQ-QUOTA-001]`), HTTP 429 circuit breaker (`[REQ-QUOTA-002]`), and pre-quota Bearer authentication guard (`[REQ-QUOTA-003]`).

## Non-goals

- Multi-node distributed Redis rate limiting (excluded by SQLite WAL single-node architecture).
- Post-hoc billing or soft-overdraft buffers.

## Decisions needing sign-off

- [x] [DEC-01] Enforce hard-stop HTTP 429 at 100% quota instead of 20% soft-overdraft — approved by Finance and Engineering.
