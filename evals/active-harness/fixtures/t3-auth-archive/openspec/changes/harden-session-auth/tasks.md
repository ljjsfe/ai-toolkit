# Tasks

## 1. Harden Session Auth and Archive

- [ ] 1.1 Remove `?token=` query-string authentication from `src/auth/session.py` and update tests [REQ-AUTH-002] [DEC-01] — verify: `python3 -m unittest discover -s tests -q`
- [ ] 1.2 Tighten sliding session timeout from 60 minutes to 30 minutes with tests [REQ-AUTH-003] — verify: `python3 -m unittest discover -s tests -q`
- [ ] 1.3 Merge deltas into `openspec/specs/auth/spec.md`, audit living specs and indexes, and archive change [REQ-AUTH-003] — verify: `spec_check.py audit openspec/specs`
