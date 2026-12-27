---
name: spec
description: >-
  Author and maintain behavioral specs without a CLI: proposal, capability delta specs (SHALL +
  WHEN/THEN scenarios with stable IDs), conditional design, and vertical tasks; surface human-gated
  decisions; merge deltas into timeless living specs after verification. Not for open framing
  (design-discussion) or sizing (system-design).
version: 1.4.0
sources:
  - 'upstream/fission-ai-openspec v2.0.0 schemas/spec-driven/{schema.yaml,templates/*} (MIT, https://github.com/Fission-AI/OpenSpec) — proposal/specs/design/tasks artifact DAG, capability-named layout, normative SHALL/MUST requirements with WHEN/THEN scenarios, conditional design, zero-delta escape hatch [port "draft artifacts in dependency order" "names a cohesive capability" "at least one when/then scenario per requirement" "write only when cross-cutting" "no spec delta: observable behaviour unchanged"]'
  - 'upstream/fission-ai-openspec v2.0.0 src/core/specs-apply.ts and skills/openspec-{propose,apply-change,sync-specs,update-change,archive-change} (MIT, https://github.com/Fission-AI/OpenSpec) — full-block MODIFIED anti-loss rule, RENAMED/REMOVED/MODIFIED/ADDED merge order, capability retirement guard, bi-directional change reconciliation [port "modified copies the entire requirement block" "apply operations in strict order" "confirm retirement intent" "reconcile in whichever direction"]'
  - 'upstream/fission-ai-openspec v2.0.0 src/core/{validation/validator.ts,specs-apply.ts,archive.ts} (MIT, https://github.com/Fission-AI/OpenSpec; rewritten as a stdlib script) — delta-format validation, merge preconditions that abort on a missing target, near-miss header or rename collision, scenario-name diff before a MODIFIED merge, plan-all-then-write atomicity, explicit capability retirement [port "def validate_change" "def plan_capability" "drops scenario(s) the living spec has" "differing only in case or spacing" "rerun with --retire" "nothing is written"]'
  - 'upstream/fission-ai-openspec v2.0.0 src/core/validation/{task-checkboxes,task-numbering,purpose-placeholder}.ts (MIT, https://github.com/Fission-AI/OpenSpec; rewritten as a stdlib script) — task checkbox and numbering checks, placeholder-Purpose detection [port "def check_tasks" "no task is a checkbox" "sits under group" "def purpose_is_placeholder" "opens with TBD or TODO is an error"]'
  - 'upstream/fission-ai-openspec v2.4.1 (MIT, https://github.com/Fission-AI/OpenSpec) — .openspec.yaml per-change schema, phase and skip_specs metadata, plus openspec/config.yaml compatibility [port ".openspec.yaml" "skip_specs: true"]'
  - 'upstream/google-elephant-goldfish-model (Apache-2.0, https://github.com/google/elephant-goldfish-model) — explicit file-plan annotations, cold-read goldfish sign-off verification, and post-change Drift Report [port "create|modify|delete" "cold-read goldfish check" "drift report"]'
  - 'upstream/google-research-harness2 (Apache-2.0, https://github.com/google-research/harness2) — three-field cue + lesson + evidence admission gate for archived learnings [port "cue + lesson + evidence"]'
  - 'authored for this toolkit from a stated need (CLI-free active harness spec workflow) — stable requirement IDs, human sign-off decisions, timeless living specs, GLOSSARY.md (_Avoid_), 4-state ADR impact check, controlled technical writing, AP-0010 emergency ledger, and deterministic collection indexes [port "stable id + uppercase" "decisions needing sign-off" "zero changelog" "4-state adr impact check" "check_indexes.py --sync"]'
  - authored for this toolkit (autonomous batch & lightweight hardening workflow) — single Turn-1 batch sign-off for autonomous execution, skip_specs hardening track, and 2-3 slice session cadence [port "lightweight bugfix / hardening track" "single turn-1 sign-off"]
---

# Behavioral Specifications (`spec`)

A spec pins externally observable behaviour in plain Markdown so design, test-first slices (`tdd`),
completion checks (`verification`), and review (`review-gates`) judge against one contract — with
no CLI dependency.

Scale to the change: use a change package for multi-slice features, public API/schema/permission
changes, cross-agent hand-offs (`agent-orchestration`), or any repository that already keeps
`specs/` or `openspec/`. A one-line bug fix or local tidy goes straight to `debugging` / `tdd`
unless repo instructions require a change folder.

## Layout discovery

Inspect the repository before creating directories:

- If `openspec/` exists, follow `openspec/specs/<capability-path>/spec.md` and
  `openspec/changes/<change-slug>/`.
- If `specs/` exists, follow `specs/<capability-path>/spec.md` and `specs/changes/<change-slug>/`
  (root-level `changes/<change-slug>/` is also recognized when a repository keeps
  changes at root alongside `specs/`).
- If neither exists, ask the user before initializing a repo-wide `specs/` tree, then run
  `python3 ~/.agents/skills/spec/scripts/spec_check.py init [--dir specs|openspec]` (or
  `scripts/spec_check.py` when working inside this skill directory) to create `specs/index.md` and
  `specs/changes/` (or `openspec/specs/index.md` and `openspec/changes/`) in one step.

`<capability-path>` names a cohesive capability in `kebab-case` (`auth-session`,
`billing/invoices`), never a task verb (`add-login-endpoint`) and never a single flat
`specs/spec.md`.

For durable engineering prose (specs, ADRs, `AGENTS.md`), follow `references/controlled-writing.md`.
When domain terminology or architectural decisions are involved, read `references/glossary-and-adr.md`
(lazy `GLOSSARY.md` with `_Avoid_` terms and the **4-state ADR Impact Check**). For human-authorized
production outage bypasses (`AP-0010`), read `references/emergency-mode.md`.

## Iron laws

1. **Observable behaviour only.** State inputs, outputs, state transitions, permissions, failure
   modes and invariants — never internal class/function names, library choices or code recipes.
   Test: if internals can be refactored without breaking any caller or user expectation, it stays
   out of `spec.md` (put non-obvious mechanisms in `design.md`).
2. **Stable ID + uppercase `SHALL`/`MUST` + at least one `WHEN`/`THEN` scenario per requirement.**
   Keep each requirement to one behaviour (roughly ≤2 sentences); put edge cases and concrete
   values into `#### Scenario:` blocks rather than prose walls. Avoid `should` or `may`. (When
   modifying an existing ID-less `openspec/` file, keep legacy headers verbatim on
   `MODIFIED`/`REMOVED`/`RENAMED` so exact-header matching holds, and assign IDs to new `ADDED`
   requirements unless repo conventions forbid them.)
3. **Call out human-gated decisions explicitly; never self-settle them.** Breaking contract
   changes, product scope cuts, auth/billing/privacy trade-offs, and irreversible migrations go in
   `proposal.md` under `## Decisions needing sign-off` with options, recommendation and blast
   radius. Stop after writing or updating the change artifacts whenever any sign-off item or scope
   ambiguity is open; write product code only after approval (or on explicitly requested
   assumptions). Before the first product-code edit, run
   `spec_check.py validate changes/<slug> --require-signoff --repo-root .`; if it fails, do not edit.
   No hook stops you.
4. **`MODIFIED` copies the entire requirement block.** Paste the existing `### Requirement:`
   header, updated `SHALL` statement, and *every* surviving `#### Scenario:` block before editing.
   A partial snippet silently drops omitted scenarios when merged into the living spec. To drop a
   scenario on purpose, put `<!-- removed scenario: <exact name> — <reason> -->` inside the
   `MODIFIED` block; the merge allows only marked omissions and leaves the marker out of the
   living spec.
5. **Living specs hold timeless current behaviour — zero changelog.** `specs/<capability-path>/spec.md`
   contains only `# <Capability>`, `## Purpose`, and `## Requirements`. Never leave delta headers,
   "Added in…", dates, PR numbers, or change logs inside a living spec; `changes/archive/` and
   `git log` own the history.
6. **Archive only after `verification` passes and the user approves (or explicitly requests) archiving.** Merging a delta into living specs declares that
   behaviour live. Check every requirement ID and scenario via `verification` first; strip or
   split any user-descoped item out of the delta before merging so living specs never claim
   unbuilt behaviour. Do not move or delete an active `changes/<slug>/` folder unless archiving
   was requested or explicitly approved.

## 1. Change package (`changes/<change-slug>/`)

Draft artifacts in dependency order (`proposal` → delta `specs` + `design` → `tasks`):

| file | when | contents |
|---|---|---|
| `proposal.md` | always | `## Why` (1–2 sentences: problem and trigger) · `## What changes` (capabilities added/modified/removed; prefix breaking changes with **`BREAKING`**) · `## Non-goals` · `## Decisions needing sign-off` (`- [ ] [DEC-01] <choice> — options, recommendation, impact`, or `None`) |
| `specs/<capability-path>/spec.md` | whenever observable behaviour changes | Delta spec (`ADDED` / `MODIFIED` / `REMOVED` / `RENAMED`) for that capability. If observable behaviour is unchanged (pure refactor, CI, tooling), omit `specs/` and write `No spec delta: observable behaviour unchanged` in `proposal.md` |
| `design.md` | conditional | Write only when cross-cutting multiple modules/services, adding external dependencies or schema/state migrations, meeting numeric capacity/SLO/cost targets (from `system-design` or `agent-architecture`), or recording non-obvious trade-offs (`## Context`, `## Decisions` with rejected alternatives and **4-state ADR Impact Check**, `## File Plan` with explicit `[Create|Modify|Delete]` paths, `## Risks & rollout`). Skip when `proposal` + delta specs make the code obvious |
| `tasks.md` (or `ai-hero/tickets/*.md`) | always | Vertical-slice checkboxes ordered by real blocking edges (`tdd`): `- [ ] 1.1 <behaviour delivered> [REQ-AUTH-001] — verify: <seam test or command>`. Every delta `[REQ-ID]` must be claimed by at least one slice, and every cited `[REQ-ID]`/`[DEC-NN]` must exist. For UI or public API/CLI slices, include a `product-qa` (`qa_audit.py`) verification step. When skipping `design.md`, include a compact `## File Plan` block (`- [Modify] \`src/path/file.py\`` / `- [Create] \`src/path/new.py\``) in `tasks.md` so the human approves explicit file boundaries up front. Each slice lands its own code, seam tests and doc updates; never push all tests or docs to a final phase |
| `.openspec.yaml` | optional | Per-change metadata (`schema: spec-driven`, `phase: planning|approved|implementing|verified`, `skip_specs: true` for pure refactors with no observable delta, `created: YYYY-MM-DD`) |

- **Controlled File Plan granularity**: declare exact paths or narrow globs with depth ≥ 2 (`src/orders/*.py`, `pkg/sub/**`). Broad wildcards (`*`, `**`, `src/**`, `app/**`) and wildcards on structural boundaries (`migrations/`, `*.sql`, `schema.*`, `*.tf`, `*.tf.json`, `Dockerfile*`, `.github/workflows/*`) are rejected. Omitting `## File Plan` on an active change emits a `[NO-FILE-PLAN]` warning; declare it before editing production code. Once declared, `drift` reports any unlisted production edit as `UNASKED`: add the file to the plan with the user's agreement, or revert it.
- **Per-change scope & age limits**: soft warnings above 10 requirement deltas, 3 capabilities, or 7 days open; hard limits at 24 deltas (human-overridable via `max_deltas:` in `.openspec.yaml`) and 4 capabilities. Changes open >14 days, pre-existing over-limit changes already committed in git `HEAD`, or human-marked `legacy_unscoped: true` packages automatically enter `[DRAIN-ONLY]` mode — existing fixes, code completion, and `merge --write` stay unblocked while new capabilities, new `### Requirement:` additions, and 1-for-1 `[REQ-ID]` swaps are blocked. Agents must never write `legacy_unscoped` or `max_deltas`.
- **Lightweight bugfix / hardening track (`skip_specs: true`)**: for a concrete batch of bug fixes or hardening work that does not alter externally observable contracts, set `skip_specs: true` in `.openspec.yaml` and skip `design.md` and delta `specs/` — keep only a concise `proposal.md` (`No spec delta: observable behaviour unchanged`) and `tasks.md` with an explicit `## File Plan` and verification commands.
- **Autonomous multi-slice batch sign-off & session cadence**: when the user wants autonomous end-to-end implementation from an already-settled design, present the batch's `proposal.md` (with `## Decisions needing sign-off` settled or `None`) and complete `## File Plan` for a **single Turn-1 sign-off** so Turn 2+ executes across slices without stopping for approval; on long multi-slice builds, start a fresh session or run `/compact` every 2–3 slices (after committing archived changes) to keep context sharp and session diffs small.

Before requesting sign-off on a non-trivial or multi-capability change, run a **cold-read goldfish check**
(`../design-discussion/references/builder-check.md`) so a zero-context subagent restates the proposal
and existing-system assumptions before implementation starts.

## 2. Delta spec format

Include `## Purpose` (1–2 sentences defining capability scope) **only** when introducing a
brand-new capability; omit `## Purpose` on deltas for existing capabilities. Include only the
delta sections needed, and never place the same requirement in two conflicting sections (`ADDED` +
`MODIFIED`, or `MODIFIED` + `REMOVED`):

Section shapes (ADDED, MODIFIED full block, REMOVED with Reason and Migration, RENAMED FROM/TO):
read `references/delta-example.md` when drafting.

If a requirement is both renamed and behaviourally changed in the same change, list the rename in
`## RENAMED Requirements` and use the **new (`TO`)** header in `## MODIFIED Requirements`.

## 3. Reconciling discoveries mid-implementation

When `tdd` implementation or `debugging` reveals an unhandled edge case, an impossible constraint,
or a cleaner mechanism, **pause before letting code drift from the artifacts**:

- Reconcile in whichever direction restores truth (`design.md` ↔ delta `spec.md` ↔ `tasks.md` ↔
  `proposal.md`).
- Technical adjustments inside agreed behaviour update `design.md` / `tasks.md` directly; changes
  that alter observable behaviour, public contracts, or a settled `[DEC-NN]` go back through
  `## Decisions needing sign-off` for user approval before coding past them.
- Never hand-edit living specs (`specs/<cap>/spec.md`) while an active change is in flight — edit
  the delta under `changes/<slug>/specs/` and merge via `spec_check.py merge --write` (standalone
  typo fixes when no change is active must pass `spec_check.py audit`, plus `check_indexes.py` when
  `index.md` exists).
- For long-running or multi-session changes (including solo sessions), write a short
  `changes/<slug>/handoff.md` (current slice, open blockers, next command) before pausing; both
  `SessionStart` and `spec_check.py status` surface it automatically.
- When editing multiple production files (including across consecutive commits/turns) or touching
  rules/config/contracts/golden cases/registers under an active spec-bearing change, update the
  delta spec, run `spec_check.py drift`, or state `no spec delta` / `未改对外行为` when observable
  behaviour is unchanged (citing `[REQ-...]` alone does not exempt spec-drift checks).

## Checking with the script

`~/.agents/skills/spec/scripts/spec_check.py` and `~/.agents/skills/spec/scripts/check_indexes.py`
(standard-library Python, no installs) do everything an OpenSpec + collection-index CLI would:

- `spec_check.py init [--dir specs|openspec]` — initializes `specs/index.md` + `changes/` safely.
- `spec_check.py validate changes/<slug> [--require-signoff] [--repo-root <root>]` — after drafting
  and after every edit to the change. Checks proposal sections, `.openspec.yaml` (`phase`,
  `skip_specs: true`), delta file locations, `SHALL`/`MUST`, `#### Scenario:` blocks with `WHEN`/`THEN`,
  strict `[REQ-...]` IDs on `ADDED` and `MODIFIED`, bidirectional `[DEC-NN]`/`[REQ-ID]` traceability
  across `tasks.md` or `ai-hero/tickets/*.md`, task checkboxes & group numbering, `## Purpose`
  (a `## Purpose` that opens with TBD or TODO is an error), `--require-signoff` (blocks unchecked
  `[DEC-NN]`), and `--repo-root` (verifies `[Create|Modify|Delete]` paths exist/do not exist as
  declared). Fix every error before sign-off.
- `spec_check.py status [--root <repo-root>] [--json]` — prints a compact progress HUD across all
  active changes (phase, `[DEC-NN]` sign-off, task progress, File Plan mode, `[DRAIN-ONLY]`
  capacity status, and cross-worktree active changes).
- `spec_check.py overlap <changes-root>` — checks all active changes (including other `git worktree`
  branches) for colliding capabilities, `[REQ-ID]`s, or declared target files before parallel dispatch.
- `spec_check.py drift changes/<slug> [--specs <specs-root>] [--git-base <ref>] [--full] [--no-git]` —
  produces an EGM `Drift Report` flagging open decisions, unfinished tasks, uncovered `[REQ-ID]`s,
  residual `ESCALATE` markers, and undeclared `UNASKED` paths. Auto-detects git base when omitted
  and folds unrelated backlog items on large changes unless `--full` is passed.
- `spec_check.py merge changes/<slug> --specs <specs-root> [--strict-drift]` — runs inline drift
  checks (blocking `ESCALATE`, warning on `UNASKED`, unfinished tasks and uncovered `[REQ-ID]`s, or blocking on them under
  `--strict-drift`) and plans
  the archive dry run (below).
- `spec_check.py audit <specs-root>` — the living-spec audit (below).
- `check_indexes.py [--root <repo-root>] [--sync]` — verifies all 9 harness collection indexes plus
  `specs/index.md`; `check_indexes.py --sync` deterministically regenerates sorted `index.md` files
  at archive time to prevent multi-worktree merge conflicts.

If Python cannot run, do each check by hand (read `references/archive.md` before the merge) and say the
script was not run.

## 4. Archive — merge deltas into living specs

Run only after `verification` confirms every requirement ID and scenario is **covered**, the
`Drift Report` (`spec_check.py drift`) is clean, and any descoped item has been removed from the
delta or split into a follow-up change. Before syncing or writing any living spec, check that
`changes/archive/YYYY-MM-DD-<slug>` does not already exist (and recheck before `mv`; never
double-prefix `YYYY-MM-DD-`). Run `spec_check.py merge changes/<slug> --specs <specs-root> --strict-drift` first:
it plans every capability in memory, prints what it would create, update or retire, and stops on the
first precondition that fails; nothing is written. Fix the delta, rerun, then add `--write`. Drop `--strict-drift` only
for findings the user has accepted (such as an unrelated hotfix). A
capability the deltas would empty is retired only with `--retire <capability>` after the user
confirms.

After `--write`, run `spec_check.py audit <specs-root>` and `check_indexes.py --sync` (when
collection indexes exist). Before archiving, if `changes/<slug>/learnings.md` collected candidate
lessons, promote only items carrying all three fields (`cue + lesson + evidence`) after human
approval (`agent-instructions` §5). Then move `changes/<slug>/` to
`changes/archive/YYYY-MM-DD-<slug>/` and commit the archived change so subsequent single-file
hotfixes start from a clean working tree. If a typo or scenario fix is needed after `--write` and
before archiving, edit the delta under `changes/<slug>/specs/` and rerun
`spec_check.py merge changes/<slug> --specs <specs-root> --write` (idempotent receipt-verified
resync that preserves unrelated human edits) before running `audit`.

When doing the merge by hand, first read `references/archive.md` for the steps it performs
(strict operation order RENAMED → REMOVED → MODIFIED → ADDED, abort conditions, the post-merge
audit, the archive folder name). Finish by moving `changes/<slug>/` to
`changes/archive/YYYY-MM-DD-<slug>/`.

## Hand-offs

| stage | owner |
|---|---|
| Open-ended framing when problem or mechanism is unsettled | `design-discussion` |
| Opportunity framing, ambition level and v1 scope cuts | `product-scoping` |
| RPS/storage/cost arithmetic, SLO/RPO/RTO and design review | `system-design` (or `agent-architecture` for LLM loops) |
| Seam agreement and red-green vertical slice implementation | `tdd` |
| Runtime E2E QA across UI, API, mobile and CLI user journeys | `product-qa` |
| Fresh session proof and item-by-item `[REQ-...]` check pre-archive | `verification` |
| Independent two-axis diff and spec-conformance review | `review-gates` |
