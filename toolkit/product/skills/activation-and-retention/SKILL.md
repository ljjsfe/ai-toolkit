---
name: activation-and-retention
description: >-
  Improve conversion, first-session activation, and subscription retention: landing CRO, signup
  friction removal, shortest Aha path, offers/paywalls, B2B outreach deliverability, ROSCA &
  California ARL compliant cancel flows, dunning recovery, and solo-founder 4-way support triage.
  Trigger on 转化, 注册, 留存, 流失, 挽留, 退订, activation, churn.
version: 1.0.0
sources:
  - upstream/marketingskills/skills/{signup,onboarding,churn-prevention}/SKILL.md (MIT) — signup friction reduction, minimum path to first value, cancel exit survey + dynamic save offer + dunning recovery [port "minimum path to first value" "dynamic save offer" "dunning recovery"]
  - authored for this toolkit — Federal ROSCA and California ARL (2025 amendments) self-serve cancellation compliance (noting vacated FTC Click-to-Cancel rule), B2B cold outreach deliverability discipline, risk-reversal offers/paywalls, and solo-founder 4-way support triage loop [port "federal rosca and california arl" "solo-founder 4-way support triage" "risk-reversal offer"]
---

# Activation and Retention

Acquisition fails silently when visitors bounce before trying the product, signups stall before
the first value moment, or involuntary/voluntary churn leaks paid accounts. Check
`.agents/product-marketing.md` first for positioning and ICP language.

## Iron laws

1. **Measure drop-off before redesigning copy.** Identify which funnel step leaks (landing →
   signup → first value → paid → renewal) before proposing changes. Small-N diagnostics belong
   to `analysis-design`; randomized lift reads belong to `experiment-readout`.
2. **Every signup field or pre-value step must pay rent.** Delay credit-card walls, profile
   wizards, and team-invite modals until after the user hits the first concrete outcome, unless
   fraud or compute cost requires an explicit gate.
3. **Never ship dark-pattern cancellation flows.** Even though the federal FTC Click-to-Cancel
   rule was vacated in 2025, **Federal ROSCA and California ARL (2025 amendments)** strictly
   require clear recurring-billing disclosure and easy online self-serve cancellation matching
   signup — never force phone calls, hidden links, or multi-screen traps.
4. **Route every support signal into a product loop.** For a solo founder (OPC), support
   inboxes are not a separate department; every ticket routes into one of four concrete queues.

## Step 1 — Landing CRO & signup friction removal

- **Above the fold**: state who it is for, the concrete outcome, proof (demo/metric/screenshot),
  and one primary CTA. Cut generic adjectives and competing buttons.
- **Signup flow**: offer SSO (Google/GitHub/Apple) plus email/passkey; strip non-essential fields
  (company size, phone, role) until post-activation; allow immediate sandbox or sample-data mode
  so empty states never greet a new user.

## Step 2 — First-session minimum path to first value (Aha)

- Define the exact **Aha event** (the observable user action where value is proven, e.g. first
  report generated, first workflow run, first bug caught) and measure median time-to-Aha.
- Strip onboarding checklists to 3–4 steps ending in that event; default to **no product tour**
  (prefer actionable empty states and a single contextual prompt over multi-step tooltip modals);
  pre-populate templates or sample projects; trigger lifecycle nudges on *missing milestone
  behavior*, not blind calendar timers.

## Step 3 — Offers, paywalls & B2B cold outreach discipline

- **Paywalls & risk-reversal offer**: trigger upgrade prompts right at the value limit or
  premium workflow boundary (never mid-task without saving state). Pair paid plans with clear
  risk reversal (money-back window, self-serve trial, or transparent usage preview) instead of
  hiding terms. Pricing level and value metric live in `pricing`.
- **B2B cold outreach deliverability**: use a dedicated secondary sending domain with SPF/DKIM/DMARC,
  warm up gradually, send plain-text value-led messages under 100 words, disable open-tracking
  pixels, and stop immediately on opt-out.

## Step 4 — Compliant cancel flows, save offers & dunning recovery

Read `references/lifecycle-and-triage.md` for screen flow, compliance rules, and dunning cadence.
- **Voluntary churn**: `Cancel click → 1-question exit reason (optional) → targeted dynamic save offer (pause 1–3 months for low usage, downgrade tier for budget, setup help for unactivated) → one-click final confirm`. Keep the final cancel button visible and equal in contrast; in customer-facing drafts, only offer business-approved save options and ground dunning deadlines/consequences in verified billing policy.
- **Involuntary churn (dunning recovery)**: enable card network account updater, run smart retry
  schedule (days 1, 3, 7, 14), pair in-app banner + plain-text billing email with a no-login
  payment update link, and grant a short grace window before hard lockout.

## Step 5 — Solo-founder 4-way support triage loop

Classify every customer ticket or cancellation comment into one of four action paths:

| Signal type | Route to | Immediate action |
|---|---|---|
| Reproducible defect / crash | `debugging` | Reproduce, fix, add regression test, notify reporter |
| Missing capability / workflow request | `customer-discovery` | Log verbatim pain & workaround; do not build on 1 ask |
| Price / ROI / tier objection | `pricing` | Record segment WTP signal; test packaging before discounting |
| Confusion / setup / empty-state stall | Activation flow (Step 2) | Fix copy, default template, or error message at the source |

## Output

```
Leak diagnosis:   funnel step · observed metric/count · target threshold
Landing & signup: fields/steps cut · SSO/sample-data change · primary CTA
Aha path:         Aha event · current vs target time-to-Aha · 3-step first run
Offer / outreach: paywall trigger · risk reversal · deliverability check (if B2B)
Retention & save: ROSCA/ARL compliance check · reason→save-offer map · dunning schedule
Support triage:   4-way routing counts (bug / discovery / pricing / activation) + top fix
```
