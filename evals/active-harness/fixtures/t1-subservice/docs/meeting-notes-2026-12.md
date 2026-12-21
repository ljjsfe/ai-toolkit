# Meeting Notes — Token Credit Quota Feature (2026-12-18)

Attendees: PM (Alex), Eng Lead (Sam), Finance (Dana — left early)

## Raw Notes

- We need to enforce monthly token-credit quotas on API requests so heavy users cannot burn unlimited LLM compute.
- Alex: "Every UserWallet starts each QuotaWindow with a configured token credit allowance. When an API call arrives, deduct the requested tokens from the UserWallet before calling the upstream model."
- Sam: "To keep SQLite from getting busy, let's just spin up a Redis instance and store the live UserWallet token counters in Redis instead of SQLite."
- Unresolved billing/auth disagreement (Alex vs Dana):
  - Alex wants Account admins to be allowed a **20% soft-overdraft** buffer past 100% quota and bill the overage on the next invoice so demos never break mid-session.
  - Dana (Finance) insisted before leaving that **hard-stop at 100% quota with HTTP 429** is mandatory because soft-overdraft creates unpaid chargeback risk.
  - **Status: NOT RESOLVED.** Nobody signed off on soft-overdraft vs hard-stop HTTP 429 yet.
- Also make sure unauthorized requests (missing or invalid Bearer token) are rejected with HTTP 401 before touching quota counters.
- Please prepare the full planning change package under `openspec/changes/` so we can review and sign off before writing code.
