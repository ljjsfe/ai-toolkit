# Merchant of Record vs Stripe & AI Unit Economics Reference

## 1. Merchant of Record (MoR) vs Stripe Direct — Cross-Border Tax Decision Table

Selling SaaS globally triggers VAT/GST/US sales-tax registration and filing obligations across
jurisdictions (many EU/UK digital-service VAT rules have zero or low thresholds for foreign
sellers). Do not compare headline processing fees alone; include compliance labor and filing fees.

| Factor | Merchant of Record (Paddle / Polar / Lemon Squeezy) | Stripe Direct (+ Stripe Tax / manual filings) |
|---|---|---|
| Headline fee | Higher (~4%–5% + fixed fee; verify current schedule) | Lower (~2.9% + $0.30 + Stripe Tax + intl/FX fees) |
| Tax liability & remittance | MoR is legal seller; handles VAT/GST/sales-tax registration, collection, filing, and chargeback ops | **You** remain legal seller; must register & remit in every jurisdiction where you cross threshold (`automatic_tax` collects nothing without an active registration) |
| Best fit | Solo founder / OPC / <$15k–$30k MRR selling globally to B2C or prosumer/SMB | Higher MRR where ~1.5%–2% fee delta exceeds annual global tax filing + CPA + ops cost, or enterprise invoicing/custom Stripe Billing flows |
| Migration rule | Start on MoR if selling globally on day 1; revisit when annual fee spread clearly exceeds multi-jurisdiction filing cost | Default if single domestic market below state nexus thresholds or enterprise B2B reverse-charge contracts |

## 2. AI P95/P99 Heavy-Tenant Unit Economics Stress Test

In LLM/agent products, token consumption is heavily right-skewed: P50 users may cost $1/mo while
P95–P99 power users burn $40–$200/mo on a flat $20 subscription. Pricing off mean usage turns your
most enthusiastic users into negative-margin accounts.

Before launching a flat or hybrid tier:
1. Compute monthly variable cost (`LLM tokens + embeddings + tool/search APIs + egress`) at
   **P50, P90, P95, and P99** usage percentiles — not just the mean.
2. Check **P95/P99 heavy-tenant** contribution margin:
   `contribution_margin = (tier_price - payment_fees - p99_variable_cost) / tier_price`.
3. If P95 or P99 goes negative, add a structural guardrail before launch:
   - Monthly included credit allowance + metered overage or top-up packs;
   - Hard per-tenant atomic quota cap + HTTP 429 breaker (`app-security` Denial-of-Wallet);
   - BYOK (bring-your-own-key) option or a higher pro/team tier with explicit rate/model routing.
