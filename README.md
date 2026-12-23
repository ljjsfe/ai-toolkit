# ai-toolkit

A small, opinionated set of skills, rules and hooks for **Claude Code**, **Codex** and
**Antigravity (`agy`)**, for building full-stack products and agent systems.

Each skill states how to do its job right — a small set of tools chosen for being correct, not
for being exhaustive. Skills are prose; where an upstream ships executable pieces (scripts,
validators, templates, storage) the toolkit has not ported yet, that is listed openly as a
known gap. Every source is tagged `port` (anchored: `scripts/check.py` fails if the cited text
is missing from the skill), `idea` or `gap`; see [CREDITS.md](CREDITS.md).

## What is inside

| area | skills |
|---|---|
| engineering | `design-discussion` (think a design through, one question at a time; BFS codebase probe, cold-read goldfish check, false-compromise check) · `system-design` (numbers before boxes; design reviews; optional backend AP reference pack) · `spec` (CLI-free proposal, SHALL/WHEN-THEN capability deltas, `.openspec.yaml`/`aihero` support, human sign-offs, `GLOSSARY.md` & 4-state ADR impact check, controlled writing, emergency ledger, `spec_check.py init|validate|status|overlap|drift|merge|audit`, `check_indexes.py --sync`) · `debugging` · `tdd` (vertical slices, test-first) · `product-qa` (risk-tiered L0/L1/L2a/L2b/L3 runtime E2E QA + `qa_audit.py` artifact verifier) · `verification` (+ EGM Drift Report & `[REQ-ID]` archive gate) · `code-review` (+ 4-state resolution with `ESCALATE`) · `app-security` · `production-ops` (safe changes and incidents) · `web-platform` (Baseline-checked platform features, Core Web Vitals, forms, browser security; adapted from Chrome's Modern Web Guidance) · `architecture-diagram` |
| AI agents | `agent-architecture` · `agent-orchestration` (+ Worktree Map-Reduce sharded `handoff.md`/`learnings.md` & `overlap` check) · `agent-evals` (+ `--isolate-home`, `--jobs`, budget caps, `probes` & `compare`) · `agent-security` · `agent-instructions` (AGENTS.md / CLAUDE.md / GEMINI.md + 3-field `cue + lesson + evidence` learning admission gate) |
| learning | `socratic-tutor` — Socratic mastery of a codebase, paper or technical domain with 0–5 skill maps and spaced recall |
| research and market | `verified-research` · `market-scan` (competitors and unmet demand) · `macro-regime` |
| product | `customer-discovery` (validate ideas with real users) · `product-scoping` · `pricing` (+ MoR vs Stripe & AI P95/P99 margin) · `experiment-readout` (A/B tests and launches) · `analysis-design` (data analysis before querying + Low-N cold-start branch) · `adopt-or-build` · `gtm-launch` (positioning, technical SEO, 2026 GEO/AEO, ASO, release preflight via `launch_audit.py`) · `activation-and-retention` (CRO, signup, Aha path, ROSCA/ARL cancel flows, dunning, 4-way support triage) |
| investing | `thesis-ledger` · `valuation-audit` — decision support for individual investors; never buy/sell advice |
| strategy | `liu-ayi` — a strategic-analysis framework built on order-and-institution checks, base rates and calibrated decisions |
| career | `career-navigator` (language/context-adaptive workplace & career tactics) · `negotiation` (principal-agent & BATNA board, EN/ZH playbooks, no-naked-discount trades, `deal_calc.py` MESO/Ackerman engine) |
| writing | `writing` — posts, articles and social media in the writer's voice, no invented facts; de-AI pass via the vendored humanizer / humanizer-zh, then an added-facts & semantic-fidelity check |
| rules | `core.md` (always loaded, ~24 lines: active harness routing across Tier 0 / Tier 1 / Tier 2 + authority hierarchy) plus 13 path-scoped trap files that load only for matching files: Python, Java/Spring, C++, Rust/Tauri, Go, TypeScript/React/Next.js, web platform (HTML/CSS/JS), Swift, Kotlin, React Native/Expo, Flutter/Dart, SQL/containers, Cloud & IaC (Terraform/AWS/GCP) |
| hooks | `guard-check` (`PreToolUse`) — split-mode tripwire: **Rule 1 (always enforced)** blocks dangerous git staging/force-push and direct secret writes globally; **Rules 2 & 3 (default `enforce` in spec-managed repos; opt out to `--guard-mode warn` for log-only warnings)** guard the Tier 0 single-source-file boundary and spec-managed `changes/<slug>/` same-turn/sign-off locks · `claim-check` (`Stop`) — blocks unverified completion claims, unvalidated spec edits, unsigned active-change edits, and un-audited spec merges (both hooks support Claude Code, Codex, and Antigravity natively) |

Two ways of using other people's work, besides porting it into a skill:

- **Vendored** (copied unchanged at a pinned commit, shipped in this repo; `toolkit/vendored.json`):
  three skills of [emilkowalski/skills](https://github.com/emilkowalski/skills) (motion review,
  mobile-web feel, worst-case data) and de-AI prose editing from
  [humanizer](https://github.com/blader/humanizer) and [humanizer-zh](https://github.com/op7418/Humanizer-zh).
- **External** (installed from their own source because they carry an installer, hooks or runtime
  code; `toolkit/external.yaml`): design taste from [impeccable](https://github.com/pbakaus/impeccable),
  trend signals from [last30days](https://github.com/mvanhorn/last30days-skill), browser UI
  verification from [webapp-testing](https://github.com/anthropics/skills) (or optional
  [agent-browser](https://github.com/vercel-labs/agent-browser)), safety hooks from
  [claude-code-hooks](https://github.com/karanb192/claude-code-hooks) (optional), and
  stack-specific vendor skills as optional, project-scoped installs (shadcn/ui, Vercel AI SDK,
  Playwright CLI, SwiftUI, Expo, Android, Stripe, AWS, Google Cloud, HashiCorp Terraform,
  Cloudflare, Gemini, Cinetic/FFmpeg, Trail of Bits, SkillSpector).

## Install

```bash
git clone https://github.com/ljjsfe/ai-toolkit && cd ai-toolkit
./install.sh claude|codex|agy|both|all         # dry run: prints what would change (`both` = claude+codex)
./install.sh claude --apply                    # install for Claude Code (toolkit, vendored and external skills)
./install.sh agy --apply                       # install for Google Antigravity
./install.sh claude --apply --replace-legacy   # also move your existing skills/rules to ~/.toolkit-backup/
./install.sh all --apply                       # new machine: all three harnesses
./install.sh claude --apply --no-external      # offline or toolkit-only: skip external installers
./update.sh                                    # later: git pull, review external changes, reinstall all
```

- A full install also runs each non-optional installer in `toolkit/external.yaml`, scoped to the
  selected target(s): impeccable, last30days, and webapp-testing. These need network and `npx`,
  and impeccable registers its detector hook in `~/.claude/settings.json`; `--no-external` skips
  them (`--external` is still accepted and changes nothing). Entries marked `optional` —
  taste-skill, agent-browser, mcp-builder, mcp-server-dev, claude-security, claude-code-hooks,
  cloud/IaC packs, and the stack-specific vendor skills — are printed, not installed. Any entry
  placed on `status: trial` must declare `trial_start` and `trial_review_by` dates, enforced by
  `scripts/check.py` and `install.sh`.
- Vendored skills live unchanged under `toolkit/<category>/vendor/`, pinned in
  `toolkit/vendored.json`, and install like the toolkit's own skills (also with
  `--no-external`). Their descriptions are not trimmed
  to the toolkit's cap (the copies stay unchanged), so `check.py` counts them toward the total
  resident description budget (`12,800` chars; own skills capped at `11,500` chars). If an earlier
  install put one of them there through the `skills` CLI, install.sh prints the one command that
  drops that record.
- Skills are stored once in `~/.agents/skills/`, which Codex reads directly; Claude Code gets
  symlinks in `~/.claude/skills/` and Antigravity gets symlinks in `~/.gemini/config/skills/`
  (only for explicitly registered shared external skills). Codex-only `*-traps` wrappers are
  written exclusively under `~/.codex/skills/` (never `~/.agents/skills/`), so Claude Code and
  Antigravity keep native path/glob-scoped rules with zero duplicate resident trap skills. Hooks
  are merged non-destructively into `~/.claude/settings.json`, `~/.codex/hooks.json`, and
  `~/.gemini/config/hooks.json`.
- `--replace-legacy` never touches claude.ai-synced skills, `.skill-lock.json`-tracked skills,
  `*.local.md` overrides, `terminal-browser`, your agents, or names listed in `~/.toolkit-keep`.
- Personal parameters: put them in `toolkit/<category>/personal.local.md` (gitignored; e.g. a
  writing voice profile in `toolkit/writing/`); they are merged into that category's skills as
  `PERSONAL.md` at install time. Private skills and private `external.yaml` can live under the
  gitignored `/personal/` directory.
- Validation and tests (zero external dependencies):
  - Full repo check (frontmatter, dual own/resident description budgets, references, source coverage tags and their anchors, non-OSI licence blocklist, vendored file hashes, `external.yaml` trial review dates, `CREDITS.md` sync, and auto-discovered unit tests across `scripts/test_*.py`, `toolkit/hooks/*/test_*.py`, and `toolkit/*/skills/*/scripts/test_*.py`): `python3 scripts/check.py`
  - Upstream drift: `python3 scripts/upstream_drift.py [name …]` (uses `gh` with public GitHub REST API fallback) lists, for every credited path, whether it still exists upstream and which commits touched it since the commit recorded in `toolkit/upstreams.json`. After re-reading a change and updating the skill, move that upstream's `reviewed_sha` / `reviewed_on` forward. `check.py` fails if a credited upstream is not registered there.
  - Vendored skills: `python3 scripts/vendor_sync.py` lists upstream commits since each pin; `--update <source>` copies the new upstream folder and re-pins. Read `git diff` before committing, then `python3 scripts/check.py --sync-credits`.
  - Targeted tests: `python3 scripts/test_check.py`, `python3 scripts/test_install.py`, `python3 toolkit/hooks/guard-check/test_guard_check.py`, `python3 toolkit/hooks/claim-check/test_claim_check.py`, and `python3 toolkit/engineering/skills/spec/scripts/test_check_indexes.py` (also `pytest -q` compatible).
  - Blind evals: `evals/active-harness/` holds frozen engineering (`T1`–`T4`), negotiation (`N1`–`N4`), and GTM (`gtm`) fixtures, external hidden graders, blind heterogeneous judge, and 0-cost 4-state stub self-checks (`python3 evals/active-harness/scripts/run_stub_check.py`); results are recorded in [evals/2026-12-active-harness-readout.md](evals/2026-12-active-harness-readout.md).
- **Active Harness dual-hook guardrails (`guard-check` + `claim-check`, sharing modular `_harness_common.py`, `_harness_git.py`, `_harness_shell.py`)**:
  - `guard-check` (`PreToolUse` + `SessionStart`, 0 resident tokens) runs as a best-effort static tripwire against accidental agent mistakes (for adversarial isolation, rely on OS sandboxes and `agent-security`), plus an offline `version.json` lag check (`~1–3ms` zero-subprocess check inside the `PreToolUse ~80–130ms / SessionStart ~100–160ms` Python hook process) and a 1-line active-change/`handoff.md` HUD on `SessionStart` (with `HOME`-isolated session receipts in `~/.cache/ai-toolkit/guard-state`): **Rule 1 (global guardrails — always enforced)** uses a linear-time literal-folding lexer normalizing shell variables/arrays/functions/pipes/here-strings/heredocs/`xargs`/`env -S`/`docker exec|run`/local scripts/Python AST/Node `child_process` to block bulk `git add`/`stage` (`-A`/`-u`/`.`/`..`/`$PWD`), `git commit -a`, `git add -f .env`, force-push to `main`/`master`, dirty-tree whole-tree discard (`reset --hard`/`clean -f`/`checkout -f`/`checkout .`/`switch -f`/`restore .|*`), stash drop, catastrophic deletes (`rm -rf /|~|.git`, `shred`, `find ~ -delete/-exec`, `find -name .env -delete` while allowing ephemeral cleanup like `.DS_Store`), destructive SQL (`dropdb`/`DROP DATABASE|SCHEMA|TABLE`/`TRUNCATE` via `-c`/`-f`/`<`/pipes/`docker exec`/`.read`, stripping SQL literals/comments and allowing `sqlite3 :memory:`), `docker compose down -v`, and direct/symlink `.env`/private-key writes (allowing `cp .env.example .env[.local]` and in-repo `cp .env .env.backup`/`.env.bak` only when the target file does not yet exist); **Rules 2 & 3 (Tier 0 single-file boundary, structural boundaries, same-turn proposal locks, `spec_check.py validate --require-signoff`, controlled File Plan, H1 living-spec protection with `git restore` rollback to `HEAD`, immutable `changes/archive/`, and git-HWM `[DRAIN-ONLY]` ratchet in spec-managed repos)** default to `enforce` mode so spec-managed repos get hard pre-write protection out of the box (unmanaged repos have zero friction). Opt into observation-only warnings anytime via `./install.sh all --apply --guard-mode warn` or `TOOLKIT_GUARD_MODE=warn`, which downgrades Rules 2 & 3 on **both** `guard-check` and `claim-check` to warnings logged to stderr and unified JSONL in `~/.cache/ai-toolkit/guard-warn.log` (plus `additionalContext` on Claude Code & Codex; Antigravity `allow` responses do not inject model context) while keeping Rule 1 and fake-verification Stop blocks enforced. Note the design boundaries: shell analysis is a static tripwire (not a kernel sandbox), and sign-off enforcement uses a deterministic same-turn lock rather than natural-language intent parsing on Turn 2. Bypassed for Rules 2 & 3 during authorized outages via human-committed `.harness/emergency/*.md` (`status: active` + unexpired `expires_at` in git `HEAD`); `skip_specs: true` in `.openspec.yaml` exempts only delta `spec.md` files. On Codex, approve the one-time `Review hooks -> Trust` prompt interactively so Codex executes installed hooks.
  - `claim-check` (`Stop`) is a positive-evidence verification and ground-truth reconciliation tripwire sharing `_harness_shell.py`'s Shell write-effect IR (with full `cwd`/`repo_root` `.gitignore` context) and `_harness_git.py`'s commit-graph algebra: it requires a real passing test/build/lint/typecheck/probe/project-script run or browser check after the last code edit (recursively unwrapping `bash -c`/`sh -c`/`docker [compose] exec`, catching failed or forged tests masked by `&& ... || ...`/`trap ... exit 0`/`|| true`/`; echo`/unverified `subprocess.run`/non-transparent pipe filters like `sed`/`grep`/`head`/`python`, and rejecting non-verification utilities, format-writes like `prettier --write`/`black`, `make clean`/`-n`, `pytest --fixtures`/`--exit-zero`, `playwright install`, `sqlite3 :memory:`, package installs, print/stdlib-import stubs, `git add/commit`, and `spec_check.py` as business test runs, while tracking unverified neutral edits across turns), checks that spec edits were validated, that merged/archived living specs were merged and audited, that multi-file/multi-turn edits under an active spec-bearing change stay synced with specs or `spec_check.py drift`, and reconciles local session commits (via pre-session `baseline_refs` commit-graph algebra `HEAD --not <pre-session+fetched+human>`, catching linked worktrees, `git am`, `commit-tree`, and `git push` on cloned repos while zero-FP on `git pull`, `merge --squash` + `branch -D`, manual merge-conflict resolution, `git revert`, and inter-turn human edits) and working-tree diffs against `.openspec.yaml`, living-spec, File Plan, Tier 0, and `[DRAIN-ONLY]` boundaries. It ignores explicit unverified disclaimers, negations, and conditional sentences ("Done, but unverified", "If tests pass, it is done", "还没完成").

## Principles

1. Correct first. A skill and its `references/` state the right way to do the job end to end. The
   SKILL.md body carries what changes outcomes on current models: gates, thresholds, decisions,
   the output. Procedure lives in references and loads when needed. Published evals (gstack
   retiring `/investigate` and `/plan-eng-review`, 2026-11) found ceremony alone gave Opus-class
   models no measurable gain at several times the cost, and prose steps were skipped unless a
   hook enforced them. So where a rule can be checked mechanically it gets a script or a hook
   (claim-check, the anchored credits, the skill scripts); the rest stays as short gates.
2. One owner per behaviour; skills cross-reference instead of repeating each other.
3. Rewrite or vendor, never half of each. Upstream material is read and restated; licences are
   respected; every credit is tagged and anchored, and `toolkit/upstreams.json` records what was
   read and when. An upstream skill that is good as written and is plain files (no installer,
   hook or runtime code) is vendored instead: copied unchanged at a pinned commit with its
   licence, never edited here (`check.py` verifies file hashes), refreshed only through
   `scripts/vendor_sync.py --update` after reading the diff. Guards against a vendored rule live
   in the toolkit skill that uses it.
4. Resident cost is a budget: descriptions are short, long rules load only when relevant.
5. When sources disagree, decide in this order:
   1. Check whether they answer the same question. Most conflicts are different contexts (an
      app shell vs a hero; API mechanics vs motion feel). State each one's condition instead of
      picking a winner.
   2. Take each source on what it is authoritative about: a browser vendor on platform support,
      a motion specialist on easing, a regulator on its own rule.
   3. Rank the evidence: a measured eval on current models, then dated primary specs or vendor
      docs, then practitioner consensus, then a single opinion.
   4. Keep what changes outcomes for today's models; drop what they already do unprompted.
   5. Where one side is irreversible, outward-facing or a security matter, take the safer side.
   Record the decision where both sides are visible (the rule text or `external.yaml` notes).
6. Track upstream, reviewed. Externals install their latest release, but `./update.sh` first
   lists each one's releases and commits since the last update and asks before installing
   (`--yes` skips it). That review is what makes `@latest` acceptable here; agent-security's
   rule against unreviewed `@latest` still applies to everything else. When a release conflicts
   with a toolkit law, guard it inside the toolkit instead of pinning (humanizer 4 began adding
   facts; writing now checks for them). Vendored skills follow upstream the same way, one step
   earlier: `scripts/vendor_sync.py` lists commits since each pin and `--update` brings them in
   as a diff to read before committing. `scripts/upstream_drift.py` lists what changed or was
   removed since each credited upstream was last read.

## License

MIT — see [LICENSE](LICENSE). Third-party material keeps its own licence as noted in [CREDITS.md](CREDITS.md).
