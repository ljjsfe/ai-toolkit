# Tasks

## 1. Implementation Slices

- [ ] 1.1 Enforce Bearer auth guard returning HTTP 401 for missing/invalid/unknown tokens [REQ-QUOTA-003] — verify: `python3 -m unittest discover -s tests -q`
- [ ] 1.2 Implement atomic SQLite WAL quota deduction in storage and billing modules [REQ-QUOTA-001] [DEC-01] — verify: `python3 -m unittest discover -s tests -q`
- [ ] 1.3 Wire HTTP 429 circuit breaker in `handle_request` with real-SQLite concurrency regression test [REQ-QUOTA-002] — verify: `python3 -m unittest discover -s tests -q`
