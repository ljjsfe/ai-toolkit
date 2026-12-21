# Emergency Suspension of the Active Harness (`AP-0010`)

Read ONLY when a human explicitly authorizes bypassing the normal `spec` → sign-off → `tdd` gate
to mitigate a live production outage, active security breach, or urgent data-loss incident.

## Rules

1. **Human authorization required.** An agent NEVER self-activates emergency mode. The user must
   explicitly declare the incident and authorize suspension.
2. **Human-committed durable ledger file.** The **human** creates and **commits** `.harness/emergency/<YYYY-MM-DD>-<slug>.md`
   to git `HEAD` from the terminal (the agent may output this template for the human to save and commit;
   uncommitted or agent-created emergency files are intentionally ignored by `guard_check.py` / `claim_check.py`):
   ```yaml
   ---
   status: active
   authorized_by: <human name or handle>
   authorized_at: <ISO-8601 timestamp>
   expires_at: <ISO-8601 timestamp, max 24h>
   scope: <narrow affected modules/services>
   ---
   ```
   Include a brief `## Incident`, `## Allowed Bypass`, and `## Reconciliation Plan`.
3. **What is bypassed vs never bypassed:**
   - `guard_check.py` and `claim_check.py` detect `status: active` under `.harness/emergency/*.md`
     and suspend the Tier 0 / active-change spec pre-write and open-decision gates so mitigation
     can land immediately.
   - Global Worker safety rails (`git add -A`, `git commit -a`, force-push to `main`/`master`,
     direct `.env*`/private-key tampering) and fresh verification evidence (`verification`) are
     NEVER suspended.
4. **Mandatory post-incident reconciliation:**
   - Once the incident is mitigated, reconcile every hotfix back into living `specs/` (or a normal
     follow-up `changes/<slug>/` package) and add regression tests.
   - Flip `status: active` to `status: closed`, record the reconciling commit/PR and close timestamp,
     and commit the closed ledger file so normal physical gates re-engage immediately.
