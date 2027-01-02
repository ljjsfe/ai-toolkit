---
name: verification
description: >-
  Back completion claims ("done", "fixed", "passing", "deployed") with fresh session evidence:
  exact command and environment, re-runs after edits, item-by-item spec/requirement coverage before
  archiving, and artifact-only challenge passes. Not for LLM/agent benchmarks (use agent-evals).
version: 1.8.0
sources:
  - upstream/superpowers/skills/verification-before-completion (MIT) — fresh evidence before claims, partial evidence, what each claim needs [port "no success claim without fresh evidence" "partial evidence proves only its part" "what each claim needs"]
  - authored for this toolkit from a stated need (results challenged as unverified) — state how and where; answer challenges with evidence [port "say how and where" "when challenged by the user"]
  - upstream/addyosmani-agent-skills/skills/doubt-driven-development (MIT) — artifact-only adversarial review, bounded cycles, "doubt theater" [port "only the artifact and the requirement" "stop after three rounds" "defending rather than checking"]
  - upstream/gstack/ship (MIT) — freshness by content, not by commit count [port "evidence expires when the content it checked changes"]
  - upstream/fission-ai-openspec v1.15.0–v2.0.0 skills/openspec-verify-change (MIT, https://github.com/Fission-AI/OpenSpec) — completeness, correctness and coherence per requirement; a skipped check never passes; descoped (not applicable) separated from removed-requirement verification [port "not verified never counts as covered" "a removed requirement is not"]
  - 'upstream/compound-engineering-plugin/skills/ce-debug/references/fix.md (MIT, PR #2039, an audit of 45 real runs) — a fix to text a model reads is proven by a model run on old vs new text, not by the text being present [port "a model run on the old text and on the new"]'
  - upstream/trailofbits-skills/plugins/post-patch-validation (CC BY-SA 4.0 — ideas only, no wording) — the repro must succeed on the unfixed base and fail on the fix; name how far the evidence goes (source, build, runtime) [port "red on the unfixed code" "how far the evidence reached"]
  - upstream/google-elephant-goldfish-model (Apache-2.0, https://github.com/google/elephant-goldfish-model) — four-category Drift Report semantic audit (Missing Features, Incomplete Models, Logic Shortcuts, Architectural Divergence) with Spec:path:line + Code:file:line citations and four-state finding disposition including ESCALATE [port "missing features" "incomplete models" "logic shortcuts" "architectural divergence" "contest | propose fix | decline | escalate"]
  - authored for this toolkit from a stated need (an internal spec-driven workflow reviewed 2026-10-30) — unrequested behaviour and contradictions as findings; three repair passes, then stop and report [port "look the other way too" "fix and recheck at most three times"]
  - authored for this toolkit (anti-patch-loop triage) — group recurring or batch findings by earliest failure origin before fixing [port "group them by earliest failure"]
  - authored for this toolkit (bulk-data and rule-engine verification) — full real-dataset old-vs-new diff checked by an implementation-independent oracle [port "full real-dataset old-vs-new output diff" "independent of the implementation under test"]
  - authored for this toolkit (cross-layer runtime wiring) — trace real composition-root entrypoints, IaC/cloud APIs, and realistic-scale cold start beyond mocked unit tests [port "composition-root wiring check" "real runtime entrypoint"]
  - authored for this toolkit (post-mortem hardening) — cross-slice git-log recurrence reference to review-gates [port "cross-slice recurrence breaker"]
  - authored for this toolkit (external holdout integrity) — verify independent external holdout suites were neither modified nor bypassed by the change [port "external holdout"]
---

# Verification

"Done" is a claim about the world. Claims need evidence produced now, not memory of evidence
produced earlier.

## Iron laws

1. **No success claim without fresh evidence from this session** (the always-on core rule),
   read in full — output and exit code — before the claim is made.
2. **Say how and where.** Every "reproduced" or "verified" states the exact command or steps,
   the environment (local, staging, which deployment, which data), and the observed result.
   If it was not run in the real target environment, say so explicitly.
3. **Evidence expires when the content it checked changes.** A test run or review applies to
   the code, config and dependencies it saw. If any of those changed since, re-run; a
   message-only amend changes nothing.
4. **Partial evidence proves only its part.** Lint passing is not a build; a build is not a
   test; tests passing is not the requirement met; an agent saying "success" is not a diff. Say
   how far the evidence reached — source read, built, or run — and claim no further.

## What each claim needs

| claim | evidence | not enough |
|---|---|---|
| tests pass | test output, 0 failures, exit 0 | an earlier run, a subset |
| builds | build command exit 0 | lint or type-check alone |
| bug fixed | the original reproduction was red on the unfixed code and is green on the fix | "code changed"; a repro only ever run on the fix |
| bulk-data, rule-engine or transform change | full real-dataset old-vs-new output diff (counts, distributions and changed records) checked by an oracle independent of the implementation under test | a few hand-picked examples, or assertions that reuse or mirror the production code's own logic |
| prompt, skill or instruction text fixed | a model run on the old text and on the new one, showing the behaviour changed (`agent-evals` for more than one case) | a check that the new text is present — that proves the edit, not the behaviour |
| wired / ready to deploy | real runtime entrypoint (`main()`, `app.py`, `Dockerfile`, IaC/Terraform, env vars) traced end-to-end to real runtime implementations, required cloud APIs/IAM declared, and realistic-scale cold start exercised | mocked unit tests, passing specs/drift checks, or isolated module tests |
| deployed | the running version or commit hash read from the target, plus a live check | "the pipeline finished" |
| UI works | for L2a display-only edits or prototypes/static sites without an E2E runner: drive the page in a real browser (`webapp-testing`, `herdr-web-browser`, or `agent-browser`) with before/after visual screenshots/snapshots, zero console/pageerror/5xx, and zero horizontal overflow; for L2b/L3 stateful or high-risk flows (or repos with an E2E runner): runtime QA via `product-qa` (`qa_audit.py` exit 0) adding `page.reload()` persistence, `break-ui` worst-case data, fault-injected form retention, and (L3) two-tenant isolation + `@axe-core` + `mobile-native` viewport/real-hardware handoff | the component compiling, a passing unit test, or a single happy-path screenshot |
| requirement met | each requirement checked off against observed behaviour | tests passing |
| delegated work done | the diff or artifact, inspected | the worker's report |

## Requirement coverage

When the work has written requirements (a `spec` change package or living capability spec, tickets
with acceptance items, a proposal's list of changes), check them item by item before claiming the
requirement is met:

1. List every requirement (citing its `[REQ-...]` ID when present) and every `WHEN`/`THEN` scenario
   or acceptance item under it. Mark each **covered** (cite the test, command output or observed
   behaviour), **not covered**, **not verified** (with the reason it could not be checked), or
   **not applicable** (descoped/deferred only — say who agreed and where). A **removed**
   requirement is not `not applicable`: mark it **covered** only after verifying against the
   baseline spec, code and runtime that the old behaviour is actually absent; for a **renamed**
   requirement, confirm behaviour is preserved under the new header. Not verified never counts as
   covered.
2. Look the other way too: behaviour a caller or user can observe that no requirement asked
   for, and anything that contradicts a requirement or the agreed design. Both are findings;
   resolve each by removing it or by getting it added to the requirements. Internal helpers,
   logging and error handling are not findings.
3. Fix and recheck at most three times. When a pass surfaces multiple findings, group them by
   earliest failure (`origin: <path>::<stage>`) per `debugging` rather than stacking symptom
   patches; on the third recurrence of the same origin or if items remain open after the third
   pass, stop and report or escalate to `design-discussion`. Cross-slice recurrence across
   `git log` follows `review-gates`' cross-slice recurrence breaker.

Say "ready" only when every item is covered or not applicable and no finding is open; otherwise
name each open item. When verifying a `spec` change package (or auditing a living spec against
code), also run `spec_check.py drift` and inspect the four semantic drift classes — **Missing
Features**, **Incomplete Models**, **Logic Shortcuts**, and **Architectural Divergence** — citing
both `Spec: path:line` and `Code: file:line` on every finding. When the change touches L2b/L3
stateful or high-risk UI or public API/CLI flows (or a repo with an E2E runner), also pass
`product-qa` (`qa_audit.py` exit 0, with `--spec changes/<slug>`); for L2a display-only UI edits
without an E2E runner, complete the real-browser check in the table above.
`spec` may merge the delta into
living specs and archive the change only after this check and the Drift Report are green (with any
`not applicable` descoped items removed from the delta first). Before claiming a multi-layer or
deployable system is ready, also run a **composition-root wiring check**: trace the real runtime
entrypoint (`main()`, `app.py`, `Dockerfile`, IaC/Terraform, env vars) to confirm newly built
implementations are wired into production startup (not left behind mocks/stubs), required cloud
APIs and IAM bindings are enabled, and realistic-scale cold start/memory fits runtime limits —
100% green unit tests, specs, and drift do not catch cross-layer wiring gaps. When an **external
holdout** suite or hidden eval set exists for the change, verify that the diff did not modify,
skip, or weaken holdout definitions or graders (and run them from the unmodified holdout path).

```
| [REQ-ID] requirement / scenario | covered · not covered · not verified · not applicable | evidence or reason |
```

After a change where the user corrected you or a check failed before it passed, offer the
harvest step in `agent-instructions` §5.

## Challenge your own result (non-trivial work)

Use this only when the change is hard to undo, or asserts something the compiler cannot check
(concurrency, security, data integrity), or the user asks for it.

1. Give a fresh reviewer — a subagent or another model, briefed as in `review-gates` — **only
   the artifact and the requirement**, never your reasoning or your claim that it works.
2. Ask it to find what is wrong, not whether it is good.
3. Dispose of each finding with an explicit four-state tag (`CONTEST | PROPOSE FIX | DECLINE | ESCALATE`):
   `CONTEST` (already handled — cite exact proof), `PROPOSE FIX` (actionable), `DECLINE` (not
   applicable — state why), or `ESCALATE` (depends on an unwritten team convention or unresolved
   trade-off — never bluff; ask the human and record the answer in docs/specs).
4. Fix the `PROPOSE FIX` items and repeat. Stop after three rounds or when a round finds nothing
   actionable.
5. If two or more rounds produced findings and you classified none as actionable, you are
   defending rather than checking: re-read the findings as if someone else wrote the code.

## When challenged by the user

Answer with the evidence, not reassurance: what was run, where, the output, and what was not
checked. If the honest answer is that it was not verified, say that first, then verify.
