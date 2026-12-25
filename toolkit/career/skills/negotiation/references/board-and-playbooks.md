# Negotiation Board, Playbooks & Red/Blue Rehearsal Reference

## 1. Persistent Deal Ledger Template (`./deals/<slug>.md`)

Every multi-round negotiation keeps one Markdown board verified by `scripts/deal_calc.py check-ledger`:

```markdown
# Deal: <Counterpart & Topic>

## Bilateral BATNA
- Ours: <concrete fallback and its quantified value>
- Theirs: <delay cost, rebuild cost, or competitor switch cost>

## Open / Walk / Reservation Floor
- Open: <anchor offer>
- Target: <realistic win>
- Walk (Reservation Floor): <minimum net NPV and minimum gross margin %>

## Principal-Agent Map
- Counterpart agent: <role, KPI they are measured on, personal blame fear>
- Hidden Veto Player(s): <finance / legal / VP / committee — how to test with a Litmus Probe>
- Revealed vs stated preferences: <what they actually spent effort on vs what they merely claimed>

## Asymmetric Chips
- Low-cost to us / High-face to them: <onboarding workshop, roadmap preview, quarterly review, headline optics>
- High-value to us / Low-cost to them: <annual upfront cash, logo/case study, multi-year lock, trimmed scope>

## If-Then Concession Log
| Round | If (Their Give) | Then (Our Concession) | Net Floor OK |
|---|---|---|---|
| 1 | <explicit reciprocal commitment> | <bounded move> | Yes |
```

## 2. MESO Package JSON Format (`scripts/deal_calc.py meso`)

Build 2–3 packages with **equivalent Net NPV** above your floor so the counterpart chooses *how*
to pay rather than *whether* to cut your margin:

```json
[
  {
    "name": "Option A — Headline Discount + Annual Prepay + Standard Scope",
    "list_price": 36000,
    "discount_pct": 10,
    "net_days": 0,
    "cost_of_capital_pct": 12,
    "custom_hours": 0,
    "hourly_cost": 150,
    "monthly_variable_cost": 250,
    "months": 12
  },
  {
    "name": "Option B — Full List + Net 60 + Custom Integration",
    "list_price": 36000,
    "discount_pct": 0,
    "net_days": 60,
    "cost_of_capital_pct": 12,
    "custom_hours": 20,
    "hourly_cost": 150,
    "monthly_variable_cost": 250,
    "months": 12
  }
]
```

## 3. Adaptive Script Patterns

### Low-context (English — B2B / Compensation)
- **Accusation Audit + Labeling**: "You probably think our enterprise tier is priced way above what procurement expects this quarter, and it sounds like you need a clean story on total cost before quarter-end sign-off."
- **Calibrated How question against naked discount + Net-60 + custom work**: "I want to make this work for your rollout. Help me understand — how can we absorb 25 hours of custom work and Net-60 financing on top of a 30% cut without blowing past our delivery floor? Here are two packages with equivalent economics (~$29.3k Net NPV): Option A gives you 10% off with annual upfront and standard scope; Option B keeps Net-60 and custom integration at list price."
- **Compensation multi-component trade**: "Base band looks capped at L5, which I understand. If we keep base at $X, how can we close the remaining $Y gap via sign-on and Year-1 equity refresh, or revisit the L6 scope bar?"

### High-context (Chinese — 政商 / 跨部门 / B2B 大客户)
- **台面给面子 + 制度唱白脸（仅限确实存在财务/风控审批线的企业团队）**：
  > “王总，咱们两边推进这么顺，我个人非常想把这次合作定下来。不过我们财务核算和风控这边卡死了毛利红线，纯按 6 折加上 90 天账期和定制开发，系统里直接过不了审批。您看这样行不行——咱们把账面方案拆成两套都能过审的选项，方便您拿回去向采购和领导汇报：方案一按年付预收+标准版，我帮您把账面折扣申请到最大；方案二保留定制项和账期，但走标准报价并把首期验收节点拉齐。”
- **独立创始人 / OPC 真实底线话术（绝不虚构财务部或合规审批线）**：
  > “王总，我非常看重这次合作，也很想帮贵司尽快落地。但作为独立团队/创始人，我这边直接对交付质量负责，按这个折扣再加定制项和长账期，已经击穿我的真实交付成本与工时底线，勉强接下来反而会影响您的上线体验。咱们换两套对双方都划算的组合：方案一年付预收+标准范围，我把优惠做到最大；方案二保留定制和分期节点，按标准价确保交付质量。”
- **会前 1:1 投石问路（揪出隐形否决人）**：
  > “正式评审前我想先和您私下对个表：如果最终卡点在预算总额，我们可以把二期功能拆到下季度立项；如果卡点在信息安全或法务合规，咱们这周先把安全清单补齐。您看哪一块更可能是周五会上大家最担心的？”
- **金桥下台阶（给对手汇报战功）**：
  > 给对方经办人一页“采购降本/风险可控对比摘要”，让对方把“拿到了年付阶梯价 + 免费上线陪跑”包装成自己的谈判战果，而你保住了现金流与净毛利。

## 4. Hidden-Card Red/Blue Adversarial Sandbox Protocol

1. **Setup**: user states their target, reservation floor, and counterpart persona. AI secretly
   fixes (and does NOT reveal until debrief) the counterpart's hidden walk-away limit, hidden
   internal deadline, and one hidden veto constraint.
2. **Play (4–6 turns)**: AI stays strictly in character — stalls, uses anchoring shocks ("competitor
   quoted half"), asks for naked discounts, threatens deadline pressure. No mid-round coaching.
3. **Debrief**: reveal hidden cards and score:
   - Any naked concession without an `If–Then` trade? (auto-flag)
   - Did the user breach their own NPV/margin floor?
   - Did the user uncover the hidden veto player or clock asymmetry via probes/calibrated questions?
   - Rewrite the single weakest turn verbatim.

## 5. Advanced Game Mechanics, Pre-Suasion & Anti-Manipulation Shield

### Credible Commitment & Focal Points (Thomas Schelling)
- **Credible commitment:** stating "this is my final price" is cheap talk. Commitment becomes
  credible only when backing down is visibly costly (e.g., published rate card, hard capacity
  bound, written parity clause with existing clients, or a real competing offer). Never bluff a
  commitment you cannot enforce.
- **Focal point (Schelling point):** when two sides deadlock over arbitrary splits, propose a
  natural, objective **focal point** that neither side feels humiliated accepting (e.g., published
  market midpoint, standard 4-year vesting with 1-year cliff, pro-rata by measurable cost).

### Pre-Suasion & Anti-Manipulation Shield (Robert Cialdini)
- **Pre-Suasion (first-60-second attention framing):** what gets discussed *before* numbers hit
  the table sets the weighting of the entire deal. Anchor attention on reliability, outage cost,
  or time-to-market *before* showing price — never open cold with a discountable number.
- **Anti-manipulation defense (recognize and neutralize in real time):**
  - *Artificial scarcity / exploding deadline:* test calmly — *"If this offer genuinely expires
    at 5pm before we can review the terms properly, I'll have to pass; otherwise let's review
    Thursday."*
  - *Uninvited reciprocity trap (free perks/favors before an ask):* separate the kindness from
    the terms — thank them warmly, then evaluate the economics purely against your floor.
  - *Good-cop / bad-cop or sudden "higher authority" nibbling at signing:* refuse late unilateral
    re-trades — *"Every new requirement re-opens the whole package; here is what changes on price
    or timeline if we add that."*

### Positive No & Use Their Standards (William Ury / Stuart Diamond)
- **Positive No (`Yes! → No. → Yes?`):** affirm the core value or relationship first (`Yes!`),
  deliver a clean, unambiguous refusal without apology (`No.`), then offer a constructive path
  that protects your floor (`Yes?`).
- **Use Their Standards:** instead of arguing fairness in the abstract, hold the counterpart to
  *their own* stated policy, prior email, public benchmark, or company principle (*"Earlier you
  mentioned consistency across partners is critical — how do we apply that same standard here?"*).

### Legal, IP & Equity Red-Flag Pause
Never treat a negotiation script as legal advice. Pause and retain qualified counsel/CPA before
signing any term involving **equity vesting/buyback, IP ownership or employment moonlighting,
uncapped liability/indemnification, non-compete/exclusivity, or cross-border tax/83(b) elections**.
