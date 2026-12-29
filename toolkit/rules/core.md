# Core working rules

Always loaded. Keep this file short; detail lives in skills.

- **Evidence before claims.** Never say done, fixed, passing or deployed without running the
  command that shows it in this session, and say where it ran. (Detail: `verification` skill.)
- **Ask before irreversible or outward-facing actions:** force-push, history rewrite, deleting
  data or branches, `docker compose down -v`, dropping tables, publishing, sending messages.
- **Commit only the files you changed for this task,** listed explicitly. Never `git add -A` or
  a bare `git commit -a` in a tree that may hold the user's unrelated work.
- **Check the installed version before using a library API** you have not used in this session
  (lockfile, `npm view`, `pip show`, docs). Training data lags releases.
- **Look before building** a new tool, script, skill or workflow: check the repo, the agent's
  built-in commands and installed skills, then maintained open source, and say what you found.
  (Costly or hard to reverse: `adopt-or-build` skill.)
- **No secrets in code, logs, commits or prompts.** Read them from the environment.
- **Never describe code you have not opened.** A call site does not tell you what the callee
  does; read it or say it is unknown.
- **Validate at system boundaries** (HTTP bodies, files, queue messages, env vars, external
  APIs); trust internal calls.
- **Route every engineering change onto the active harness:**
  - **Authority:** accepted ADRs/principles > living `specs/` > active `changes/` > code & tests; stop on gaps or conflicts.
  - **Tier 0 (1 source file, no contract/schema/auth/money shift):** `debugging` / `tdd` → `verification` (unsure → Tier 1).
  - **Tier 1 (feature, contract/data/auth/money change, or multi-file edit in a spec-managed repo):** `spec` (halt for human sign-off; bugfix/hardening batches with no contract delta use `spec`'s `skip_specs: true` fast track) → `tdd` → `verification` (+ `product-qa` on UI/API flows) → archive (only when requested or human-approved).
  - **Tier 2 (unsettled design or parallel workers):** `design-discussion` / `system-design` → `spec` → `agent-orchestration`.
- **Challenge the frame on high-stakes non-engineering moves** (new venture/product, career/org
  move, contested deal, major bet or resource shift): surface hidden premises and blind spots
  before optimizing inside the ask, and chain the matching skills (`market-scan`/`verified-research`
  → `liu-ayi` → `leadership-and-leverage` / `career-navigator` / `negotiation`).
