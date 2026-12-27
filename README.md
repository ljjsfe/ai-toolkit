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
| engineering | `design-discussion` (think a design through, one question at a time; BFS codebase probe, cold-read goldfish check, false-compromise check) · `system-design` (numbers before boxes; design reviews; optional backend AP reference pack) · `spec` (CLI-free proposal, SHALL/WHEN-THEN capability deltas, `.openspec.yaml`/`aihero` support, human sign-offs, `GLOSSARY.md` & 4-state ADR impact check, controlled writing, emergency ledger, `spec_check.py init|validate|status|overlap|drift|merge|audit`, `check_indexes.py --sync`) · `debugging` · `tdd` (vertical slices, test-first) · `product-qa` (risk-tiered L0/L1/L2a/L2b/L3 runtime E2E QA + `qa_audit.py` artifact verifier) · `verification` (+ EGM Drift Report & `[REQ-ID]` archive gate) · `review-gates` (missing requirements, unasked changes, weakened gates, history; three-round cap; pairs with Claude Code's built-in `/code-review`) · `app-security` · `production-ops` (safe changes and incidents) · `web-platform` (Baseline-checked platform features, Core Web Vitals, forms, browser security; adapted from Chrome's Modern Web Guidance) · `architecture-diagram` |
| AI agents | `agent-architecture` · `agent-orchestration` (+ Worktree Map-Reduce sharded `handoff.md`/`learnings.md` & `overlap` check) · `agent-evals` (+ `--isolate-home`, `--jobs`, budget caps, `probes` & `compare`) · `agent-security` · `agent-instructions` (AGENTS.md / CLAUDE.md / GEMINI.md + 3-field `cue + lesson + evidence` learning admission gate) |
| learning | `socratic-tutor` — Socratic mastery of a codebase, paper or technical domain with 0–5 skill maps and spaced recall |
| research and market | `verified-research` · `market-scan` (competitors and unmet demand) · `macro-regime` |
| product | `customer-discovery` (validate ideas with real users) · `product-scoping` · `pricing` (+ MoR vs Stripe & AI P95/P99 margin) · `experiment-readout` (A/B tests and launches) · `analysis-design` (data analysis before querying + Low-N cold-start branch) · `adopt-or-build` · `gtm-launch` (positioning, technical SEO, 2026 GEO/AEO, ASO, release preflight via `launch_audit.py`) · `activation-and-retention` (CRO, signup, Aha path, ROSCA/ARL cancel flows, dunning, 4-way support triage) |
| investing | `thesis-ledger` · `valuation-audit` — decision support for individual investors; never buy/sell advice |
| strategy | `liu-ayi` (order-and-institution checks, human-nature & game mechanics, base rates, calibrated decisions, Unknown-Unknowns premise audit) · `leadership-and-leverage` (AI-era executive leverage: Grove TRM delegation across humans & AI agents, Drucker focus, cross-channel trust & resource portfolios, one-of-one taste, hard org/people calls) |
| career | `career-navigator` (language/context-adaptive workplace & career tactics) · `negotiation` (principal-agent & BATNA board, EN/ZH playbooks, no-naked-discount trades, `deal_calc.py` MESO/Ackerman engine) |
| writing | `writing` — posts, articles and social media in the writer's voice, no invented facts; de-AI pass via the vendored humanizer / humanizer-zh, then an added-facts & semantic-fidelity check |
| rules | `core.md` (always loaded, ~26 lines: active harness routing across Tier 0 / Tier 1 / Tier 2, authority hierarchy, and high-stakes non-engineering frame-challenge routing) plus 13 path-scoped trap files that load only for matching files: Python, Java/Spring, C++, Rust/Tauri, Go, TypeScript/React/Next.js, web platform (HTML/CSS/JS), Swift, Kotlin, React Native/Expo, Flutter/Dart, SQL/containers, Cloud & IaC (Terraform/AWS/GCP) |
| hooks | `guard-check` (`PreToolUse` + `SessionStart`) — minimal, turn-scoped split-mode guard: **Rule 1 (always enforced)** blocks bulk `git add`/`commit -a`, force-push/delete on `main`/`master`, dirty-tree discards, catastrophic `rm -rf`, destructive SQL, `docker compose down -v`, and direct `.env`/key writes; **Rules 2 & 3 (default `enforce` in spec-managed repos; opt out to `--guard-mode warn`)** enforce Tier 0 single-source-file & structural boundaries, Turn-Start `[DEC-NN]` anti-self-sign-off, `spec_check.py validate --require-signoff` + File Plan, H1 living-spec protection, and immutable `changes/archive/` (pure docs/tests/manifests-and-lockfiles edits are never blocked) · `claim-check` (`Stop`) — blocks unverified code edits by default unless explicitly marked `unverified` or ending with a `?` question (pure docs edits allowed), allows honest failure reports after failed verifiers, blocks unrefuted P0/P1 code-review claims, and verifies living specs (`audit_living`), `index.md`, unretired deletions, and pre-archive completeness directly in-process (~5ms, zero whole-session Git archaeology; Claude Code, Codex, and Antigravity native) |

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
python3 scripts/export_chat_bundles.py         # export 5 merged .md bundles + INSTRUCTIONS.md + .zip skills for Claude.ai & Gemini Gems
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
- **Active Harness minimal v2 dual-hook guardrails (`guard-check` + `claim-check`, built on 3 acyclic stdlib modules: `_harness_common.py`, `_harness_git.py`, `_harness_shell.py`)**:
  - **`guard-check` (`PreToolUse` + `SessionStart`, 0 resident tokens)**: fast, turn-scoped guard against accidental developer/LLM mistakes (pair with OS sandboxes, file permissions, and Git branch protection for adversarial isolation), plus an offline `version.json` lag check and 1-line active-change/`handoff.md` HUD on `SessionStart` (`HOME`-isolated turn state in `~/.cache/ai-toolkit/guard-state`).
    - *Rule 1 (global safety — always enforced)*: blocks bulk `git add`/`stage`/`commit -a`, `git add -f` on secrets, force-push/delete/mirror on `main`/`master` (resolving `HEAD` and allowing `--force-with-lease` on feature branches), dirty-tree discards (`reset --hard`, `checkout -f` / `-- .`, `switch --discard-changes`, `restore .` while allowing `--staged .`, `clean -f` while allowing `-n`, `stash drop`/`clear`), catastrophic `rm -rf /|/*|~|~/*|.git`, `docker compose down -v`, destructive SQL (`DROP`/`TRUNCATE`/unfiltered `DELETE` via args, heredocs, or pipes, stripping comments/literals and allowing `sqlite3 :memory:`), and direct `.env*`/private-key writes (quote-aware redirects; allowing `.env.example` copy and `.env.bak`).
    - *Rules 2 & 3 (spec-managed repos — default `enforce`, unmanaged repos & pure docs/tests/manifests-and-lockfiles zero friction)*: Turn-Start `[DEC-NN]` anti-self-sign-off invariant (blocks an agent from creating and checking off a `[DEC-NN]` in the same turn, while allowing Turn-2 human approval and pre-approved proposals brought in via `git switch`/`git merge`), Tier 0 single-source-file & structural boundaries, `spec_check.py validate --require-signoff` + File Plan coverage, H1 living-spec protection (no direct edit with active changes; no direct delete without `--retire`; pure `git restore` allowed), and immutable `changes/archive/`. Opt into observation-only warnings via `./install.sh all --apply --guard-mode warn` or `TOOLKIT_GUARD_MODE=warn` (JSONL in `~/.cache/ai-toolkit/guard-warn.log`; Rule 1 and verification Stop blocks stay enforced). Suspended during outages via human-committed `.harness/emergency/*.md` (`status: active` and `expires_at:` in `HEAD`). On Codex, approve the one-time `Review hooks -> Trust` prompt interactively.
  - **`claim-check` (`Stop`)**: deterministic turn-state verification & in-process spec-completion gate sharing `_harness_common.py`, `_harness_git.py`, and `_harness_shell.py` (zero whole-session Git archaeology, zero `.git/` audit/index/archive receipt files).
    - *Verification gate*: requires a passing test/build/lint/typecheck/project-script run or browser/subagent check after the last **code** edit (pure docs/markdown/spec/skill/rule turns never demand tests), verified by both transcript order and post-verify Git code hashes; blocks unverified code edits by default unless the reply discloses `unverified` or ends with a `?` question; when a verifier ran and failed, allows honest failure reports by default and blocks only direct test-pass/readiness contradictions or bare unacknowledged completion claims; rejects masked failures (`|| true`, `; true`, `; echo` without `set -e`, un-`pipefail`'d pipes like `| tail`/`| tee`, background `&`, `--dry-run`/`--collect-only`, print stubs); remembers verified code state across recap turns and tracks cross-turn pending unverified code edits; blocks unrefuted P0/P1 code-review claims.
    - *In-process Spec-Completion gate (~5ms)*: enforces the Turn-Start `[DEC-NN]` invariant, checks unretired living-spec deletions (exempting `git revert`, including linked worktrees), runs `spec_check.audit_living()` and `check_indexes.index_problems()` directly in-process across all touched managed roots (monorepos, linked worktrees, Codex read-only `.git` with automatic `HOME` merge-receipt fallback, and non-Git repos), and checks pre-archive completeness (`proposal.md` DEC, `tasks.md` checkboxes, `change_deltas_merged`). Details in [toolkit/hooks/README.md](toolkit/hooks/README.md).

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
