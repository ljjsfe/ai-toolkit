---
name: negotiation
description: >-
  High-stakes negotiation and deal-making (countering RLHF concession bias): principal-agent
  mapping, BATNA/Open/Walk, clock asymmetry, EN/ZH playbooks, no-naked-discount trades, MESO NPV &
  Ackerman math (deal_calc.py). Trigger on 谈判, 谈薪, 议价, 还价, 砍价, 博弈, offer negotiation,
  MESO. Product pricing: pricing.
version: 1.1.0
sources:
  - 'Chris Voss, "Never Split the Difference" (2016) — ideas only, paraphrased: accusation audit, tactical labeling, calibrated How/What questions, 4-step Ackerman concession sequence with non-round final offer and non-monetary chip [port "accusation audit" "calibrated how/what questions" "ackerman concession sequence"]'
  - 'Roger Fisher, William Ury & Bruce Patton, "Getting to Yes" / "Getting Past No" — ideas only, paraphrased: bilateral BATNA, reservation price, Golden Bridge face-saving exit [port "bilateral batna" "golden bridge"]'
  - 'David Lax & James Sebenius, "3-D Negotiation" (2006) — ideas only, paraphrased: away-from-the-table setup, MESO multi-issue packages, sequencing coalitions [port "meso multi-issue packages" "away-from-the-table setup"]'
  - 'Thomas Schelling, "The Strategy of Conflict" (1960); Robert Cialdini, "Pre-Suasion" (2016) & "Influence"; William Ury, "The Power of a Positive No" (2007); Stuart Diamond, "Getting More" (2010) — ideas only, paraphrased: credible commitment, focal points, pre-suasion framing, anti-manipulation shield, Positive No, and using the counterpart''s own standards [port "credible commitment" "focal point (schelling point)" "anti-manipulation defense" "use their standards"]'
  - 'authored for this toolkit — benign/positive-sum scope gate, 3D principal-agent & revealed-preference penetration, clock asymmetry, litmus probe for hidden veto players, EN/ZH high/low-context adaptive scripts, OPC no-naked-discount iron law, deterministic deal_calc.py NPV/margin engine, ./deals/<slug>.md ledger, legal/IP red-flag pause, and hidden-card red/blue sandbox [port "benign / positive-sum scope gate" "clock asymmetry" "litmus probe" "never give a naked discount" "scripts/deal_calc.py"]'
---

# Negotiation

LLMs are trained to be agreeable, which makes them give away margin, split the difference, and
concede unprompted. This skill counters that RLHF concession tax with away-from-the-table setup,
principal-agent analysis, and deterministic deal arithmetic.

## Benign / Positive-Sum Scope Gate (Check First)

Do **not** deploy adversarial, defensive, or zero-sum bargaining tactics on normal collaborative
discussions with aligned teammates, mentors, or cooperative colleagues (that creates distrust
and unnecessary friction). First verify whether genuine conflicting incentives, asymmetric
power, or material commercial/career stakes exist. If the interaction is routine workplace
alignment or 1:1 coaching with no contested terms, hand off to `career-navigator` and keep it
straightforward and collaborative.

## Iron laws

1. **Never give a naked discount or unilateral concession.** Every concession MUST bind a
   reciprocal `If–Then` trade (e.g., annual prepay, narrowed scope, public logo/case study,
   multi-year lock, or faster signature date). If they give nothing, price does not move.
2. **Never negotiate from arithmetic in your head.** Before proposing or accepting a multi-term
   commercial or compensation package, run `<skill-dir>/scripts/deal_calc.py meso` to compute
   true Net Present Value (deducting Net-30/60/90 financing drag, custom engineering hours, and
   variable/AI token cost) and enforce the reservation floor.
3. **Trust revealed preference (skin in the game), never stated preference.** What the other
   side invests time, budget, or political capital into is real; verbal enthusiasm or "we have
   no budget" is a tactic until tested.
4. **Separate the institution from the agent across the table.** Organizations want ROI; the
   individual negotiator wants KPI credit, safety from blame, and face in front of their boss.
   Design terms that protect the agent while defending your floor.
5. **Preserve the persistent board.** For multi-round deals, record and validate the board in
   `./deals/<slug>.md` with `<skill-dir>/scripts/deal_calc.py check-ledger`.
6. **Cite only real constraints.** Never fabricate a finance department, fake competing offer,
   or artificial deadline; solo founders anchor on real unit-economics floors and capacity limits.

## Step 1 — 3D Human Nature & Principal-Agent Penetration

Before drafting a single line of copy, fill the away-from-the-table setup board (full template in
`references/board-and-playbooks.md`):
- **Institutional goal vs Agent's private utility**: what metric is the counterpart judged on
  this quarter? What gets them blamed or fired? Who is the real economic buyer / hidden Veto
  Player behind them?
- **Bilateral BATNA**: what happens to *us* if we walk, and what happens to *them* (delay cost,
  switching cost, internal rebuild, missed OKR) if they walk?
- **Open / Target / Walk (Reservation Floor)**: hard walk-away NPV and gross-margin floor set
  *before* talking, so live pressure cannot drift it.
- **Asymmetric chips**: list items that are **low-cost to us / high-face or high-value to them**
  (onboarding session, roadmap input, flexible title/headline optics, extended support window)
  versus **high-value to us / low-cost to them** (annual upfront cash, logo rights, reference
  call, scope reduction).

## Step 2 — Timing, Framing & Move Decision Gate

Choose the opening posture deliberately rather than reacting:
- **First-mover high anchor vs black-box layered reveal**: anchor first only when you have
  stronger information on market range or want to pull an extreme zone; when their ceiling is
  unknown (e.g. bespoke B2B or senior comp), probe scope/budget first and respond with **MESO
  multi-issue packages** (2–3 equal-NPV options that reveal what they actually value).
- **Clock asymmetry**: identify who carries the hard deadline (quarter-end procurement, fiscal
  budget expiry, launch date, visa/hiring slot). When time favors you, hold tactical silence in
  the final 20% of their clock instead of rushing to fill awkward pauses.
- **Litmus probe**: when a counterpart stalls or claims "my team needs X", offer two equivalent
  options that separate price from approval risk — their reaction exposes the hidden Veto Player
  and real blocker.
- **Coalition sequencing & Golden Bridge**: win key influencers 1:1 *before* the group room;
  always build a **Golden Bridge** so the other side can say yes while saving face with their
  leadership (give them a crisp internal justification memo or headline concession paired with
  your real economic floor).
- **Pre-Suasion, Credible Commitment & Anti-Manipulation Shield**: frame attention *before* terms
  open (anchor on the cost of delay/failure first), use Schelling **credible commitment** and
  face-saving **focal points**, apply **Positive No** (`Yes! → No. → Yes?`) and **Use Their
  Standards**, and pause for qualified legal/CPA review on any equity, IP, liability-cap or
  exclusivity clause (full mechanics in `references/board-and-playbooks.md`, "Advanced Game Mechanics").

## Step 3 — Bilingual (EN/ZH) & High/Low-Context Adaptive Playbooks

Read `references/board-and-playbooks.md` for full templates. Match register to the actual room:
- **Low-context (US / Europe / direct commercial)**:
  - Open tough conversations with an **Accusation Audit** (name their worst fears upfront to defuse them) and **tactical labeling** ("It sounds like you're under pressure to show procurement savings before quarter-end").
  - Replace "No" with **calibrated How/What questions** ("How am I supposed to absorb 25 hours of custom integration and Net-60 terms at a 30% discount?").
  - For single-issue price bargaining, compute the **Ackerman concession sequence** via
    `python3 <skill-dir>/scripts/deal_calc.py ackerman --side <buyer|seller> --target <T>`
    (decreasing step sizes `65-85-95-100` for buyer or `135-115-105-100` for seller, closing on a
    precise non-round figure plus a small non-monetary chip).
- **High-context (Chinese business / East Asian orgs / relationship-heavy rooms)**:
  - **Give full face at the table (台面给足面子)**: never embarrass the counterpart publicly or
    say a blunt flat "不行" in a group meeting.
  - **Self-binding institutional shield (制度唱白脸 — only when that policy genuinely exists)**:
    when representing an org with real finance margin rules, audit/compliance policy, or board
    pricing bands, anchor hard floors to those real rules ("我个人非常想促成，但财务核算红线/合规制度卡死了毛利底线，单靠裸降价审批根本过不去") so refusing stays warm and non-personal.
    **Solo-founder / OPC alternative (never fabricate a finance dept)**: anchor warmly on your
    real unit-economics floor and delivery capacity ("我非常看重这次合作，但这个价格已经贴近我的真实交付成本与算力/工时底线，裸降价会直接影响交付质量；咱们换一个双方都划算的组合").
  - **Private 1:1 channel for real trades (会前 1:1 私下水道)**: align real `If–Then` swaps
    privately before formal sign-off, then let the counterpart present the agreed package as
    their win in the room.

## Step 4 — Deterministic Math, Ledger & Hidden-Card Sandbox

1. **MESO NPV & Margin Check** (exits 1 if any package breaches floor):
   ```bash
   python3 <skill-dir>/scripts/deal_calc.py meso --file packages.json --floor-npv <N> --floor-margin-pct <M>
   ```
2. **Board Ledger Validation**:
   ```bash
   python3 <skill-dir>/scripts/deal_calc.py check-ledger ./deals/<slug>.md
   ```
3. **Hidden-card red/blue rehearsal**: before high-stakes rounds, run a 4–6 turn adversarial
   simulation (protocol in `references/board-and-playbooks.md`) where the AI plays the tough
   counterpart with a hidden reservation limit and hidden veto constraint, then debriefs every
   unreciprocated concession and floor breach.

## Output

```
Scope gate:       contested stakes confirmed (or benign → hand off to career-navigator)
Board summary:    bilateral BATNA · Open/Target/Walk · agent's KPI/fear · hidden veto risk
Math verdict:     deal_calc.py meso / ackerman output (NPV, margin %, floor pass/fail)
Move & timing:    anchor/MESO choice · clock asymmetry · litmus probe / Golden Bridge
Verbatim script:  matched to room language & context (EN low-context / ZH high-context) + If-Then trade
Next step:        update ./deals/<slug>.md · optional red/blue rehearsal · walk-away trigger
```
