---
name: product-qa
description: >-
  Run runtime end-to-end product QA across UI, API, and user journeys: risk-tiered L1/L2a/L2b/L3
  suites, zero silent console/pageerror/5xx gates, reload persistence, worst-case inputs, two-tenant
  checks, and deterministic qa_audit.py sign-off. Trigger on E2E, QA, 端到端测试, 冒烟测试, 交付验收, smoke test.
version: 1.1.0
sources:
  - upstream/gstack/qa (MIT) — diff-aware route scoping and browser console/network health monitoring [idea]
  - 'authored for this toolkit — risk-tiered L0/L1/L2a/L2b/L3 QA pyramid, reload-persistence and form-retention gates, two-tenant and double-submit runtime checks, and deterministic qa_audit.py cross-artifact verifier [port "l2a — display" "l2b — stateful" "page.reload()" "two-tenant negative control" "scripts/qa_audit.py"]'
  - authored for this toolkit (composition-root smoke) — boot real production entrypoints against live wiring/IaC without silent mock fallbacks [port "composition-root & live wiring" "real production entrypoint"]
---

# Product End-to-End QA (`product-qa`)

Unit tests and JSDOM prove isolated functions; they miss broken frontend-backend seams, silent
HTTP 500s, optimistic UI that vanishes on reload, broken layouts on dirty data, and cross-tenant
leaks. `product-qa` closes that gap with a risk-tiered runtime E2E pyramid and mechanical artifact
sign-off via `<skill-dir>/scripts/qa_audit.py`.

## Risk-tiered QA pyramid (`--tier`)

Pick the lowest tier that covers the blast radius of `git diff` (escalate whenever unsure):

| Tier (`--tier`) | Scope of change | Mandatory runtime checks | Explicit exemptions |
|---|---|---|---|
| **L0 — Skip** | Pure internal refactor, single-file pure helper, types, lint, CI, or docs (zero public API or UI change) | `tdd` unit tests + `verification` only | No app server, browser, or `qa_audit.py` |
| **L1 — API / CLI** (`l1`) | Public HTTP/RPC endpoints, webhooks, async workers, or CLI subcommands (no UI change) | Real running process + real DB/storage: happy contract, malformed inputs return 4xx (never 500), write-then-read persistence → `qa_audit.py --mode api\|cli` | No browser, no `telemetry.json`, no viewport or a11y scan |
| **L2a — Display** (`l2a`) | Pure visual, copy, typography, CSS, theme, or read-only static UI edits (no forms, mutations, state transitions, routing, or auth) | Diff-scoped headless render of affected routes + zero console errors / pageerrors / HTTP 5xx + zero horizontal overflow on target viewport (`qa_audit.py --mode web --tier l2a` when an E2E runner exists, or browser check via `webapp-testing` / `agent-browser`) | Exempt from `page.reload()` write persistence, full `break-ui` matrix, and fault-injected form retention |
| **L2b — Stateful** (`l2b`, Web default) | Forms, CRUD mutations, multi-step flows, routing, filters/search, or full-stack UI+API changes | All L2a checks + mandatory `page.reload()` hard-refresh persistence read-back + ≥1 `break-ui` worst-case dataset + 0-item empty state + injected 4xx/5xx error preserves filled form inputs → `qa_audit.py --mode web --tier l2b` | Exempt from two-tenant collision and `--strict-flaky` unless multi-user data is touched |
| **L3 — Fortress** (`l3`) | Auth/sessions, multi-tenancy, billing/payments/quotas, irreversible deletes, or pre-release / customer delivery Go/No-Go | All L2b checks + two-tenant negative control (Tenant B accessing Tenant A returns 403/404) + double-click/concurrent submit idempotency + dual viewports (desktop ≥1024px + mobile <500px) + `@axe-core` zero critical/serious + zero flaky (`--strict-flaky`) | No automated exemptions; untestable physical-device checks go to `Needs real hardware` for human sign-off |

## Iron laws

1. **No happy-path screenshot theater.** Looking at one Jane Doe screenshot does not prove a UI
   works. Every Web check must attach browser `console`, `pageerror`, `response (>=500)`, and
   `requestfailed` listeners and pass the resulting `telemetry.json` + report to `scripts/qa_audit.py`.
2. **Prove persistence across `page.reload()`.** Optimistic UI often shows a green toast while the
   API silently fails or drops fields. Every L2b/L3 mutation test must assert the saved state after
   a full `page.reload()`.
3. **Deterministic selectors and zero auto-healing gate weakening.** Prefer semantic locators
   (`getByRole`, `getByLabel`, `getByTestId`). Never use fuzzy LLM click wrappers as regression
   gates (they hide broken accessible names and layout drift), and never auto-merge "healer"
   patches that loosen assertions or add `test.skip` / `test.fixme`.
4. **Keep test artifacts out of git.** Write reports, telemetry, and screenshots to
   `${TMPDIR:-/tmp}/qa-artifacts-<repo-name>/` and always pass `--output "$OUT/test-results"` to
   Playwright so it does not create `test-results/.last-run.json` in the repo root. Before running
   any browser suite, verify `/test-results/`, `/playwright-report/`, and `/qa-artifacts/` are in
   `.gitignore` or `.git/info/exclude`; in a Tier 1 change, list any new repo-tracked fixture
   (such as `e2e/telemetry.fixture.ts`) in `## File Plan`.
5. **Trace every spec requirement without silent gaps.** When verifying a `spec` change package,
   pass `--spec changes/<slug>` and all suite reports (`--report web.json --report api.xml`). Tag
   tests with `[REQ-ID]` (or `REQ_ID` in Pytest, or Playwright `{ tag: '@REQ-ID' }`); any pure
   non-E2E requirement must be explicitly declared via `--non-e2e-req REQ-ID:<reason>`.
6. **Never claim L2b/L3 QA passed without `scripts/qa_audit.py` exit 0.** Overly broad
   `--allow-error` regexes are rejected by multi-sentinel and literal-length checks; intentional
   fault-injection or negative-control errors require a narrow `<regex>::<reason>`.

## B2B & C2C runtime quality checklist

Load `references/web-cuj-and-telemetry.md` for Web Playwright telemetry fixtures and fault
injection, and `references/mobile-cli-desktop.md` for Mobile/PWA, Maestro, API (Hurl/Schemathesis),
CLI, and Desktop recipes.

1. **Real seam & persistence**: real app server + real DB/test instance; create/update/delete
   followed by `page.reload()` read-back.
2. **Worst-case data & empty states (`break-ui`)**: 0 items, 1 item, long unbreakable strings,
   non-Latin/CJK/emoji, missing optional fields, extreme numbers, zero horizontal overflow.
3. **Error resilience & idempotency**: inject HTTP 500 or slow network (`page.route()`), verify
   clear user feedback and filled form values remain intact; double-click primary submit and verify
   no duplicate records or double charges.
4. **Security & tenant isolation (`app-security`)**: two-tenant negative control with two real
   identities/sessions (Tenant B reading/mutating Tenant A's resource IDs must return 403/404,
   never 200 or data leak).
5. **Responsive, a11y & real-hardware handoff (`mobile-native`)**: desktop (`1280x800`) + mobile
   (`390x844`) zero horizontal overflow, `@axe-core` zero `critical`/`serious` violations on L3,
   and explicit `Needs real hardware` list for soft keyboard, notch/safe-area, and touch gestures.
6. **Composition-root & live wiring**: boot through the real production entrypoint (`main()`,
   `app.py`, container `CMD`, real env/IaC config) rather than a test-only app factory — confirm
   real cloud/storage backends are wired (no silent mock fallback), required cloud APIs/IAM
   bindings are declared, and realistic-scale cold start stays within runtime memory/latency limits.

## Running `scripts/qa_audit.py`

```bash
# Default artifact directory (keeps repo working tree clean; --telemetry accepts a file or directory)
OUT="${TMPDIR:-/tmp}/qa-artifacts-$(basename "$PWD")"

# Web L2a (display-only edit)
python3 <skill-dir>/scripts/qa_audit.py --mode web --tier l2a \
  --report "$OUT/pw-report.json" --telemetry "$OUT/telemetry"

# Web L2b / L3 + multi-report spec [REQ-ID] matrix + freshness + evidence
python3 <skill-dir>/scripts/qa_audit.py --mode web --tier l3 \
  --report "$OUT/pw-report.json" --report "$OUT/api-junit.xml" \
  --telemetry "$OUT/telemetry" --evidence-dir "$OUT/screenshots" \
  --spec changes/<slug> --since <last-edited-file>

# API / CLI (L1) or Mobile Maestro JUnit
python3 <skill-dir>/scripts/qa_audit.py --mode api --report "$OUT/pytest-junit.xml"
python3 <skill-dir>/scripts/qa_audit.py --mode mobile --report "$OUT/maestro-junit.xml"
```

Exit codes: `0` = PASS (warnings allowed), `1` = quality gate FAIL, `2` = input/contract error.
Add `--json` for machine-readable CI/agent output.

## Output

```
QA tier & scope:   L1 / L2a / L2b / L3 · affected routes/endpoints from git diff
Suites executed:   exact commands + environment (local/staging, real DB/auth)
Audit verdict:     qa_audit.py exit code · passed/failed/flaky/skipped · visited/reloaded URLs
Silent errors:     console / pageerror / 5xx / network failures (+ any --allow-error exemptions)
Spec coverage:     covered/total [REQ-ID]s (+ any --non-e2e-req exemptions)
Needs real hardware: <explicit items requiring human check on physical device, or None>
```

## Hand-offs

| need | owner |
|---|---|
| Worst-case data fixtures & UI stress-test edge cases | `break-ui` |
| Mobile web touch, 100dvh, safe-area & iOS/Android feel | `mobile-native` |
| Auth, RBAC, IDOR, webhook & payment threat model | `app-security` |
| Root-cause isolation when an E2E test fails | `debugging` |
| Static launch preflight (robots/GEO, Schema, PrivacyInfo, RFC 8058) | `gtm-launch` |
| Overall completion claims & pre-archive `[REQ-ID]` check | `verification` |
