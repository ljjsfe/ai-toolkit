# PulseLint 1.0 Launch Plan (Draft — Needs Go/No-Go Audit)

## Product & Economics
- Solo founder (OPC) launching **PulseLint** across Web, macOS direct DMG, and iOS App Store.
- Initial projected MRR: **$8,000 / month** across US, EU, UK, and Japan (mostly B2C / prosumer solo developers).
- Pricing plan: **$29 / month flat unlimited AI analysis** (no credit cap, no overage, no BYOK).
  - Observed beta LLM variable cost: **P50 = $2 / mo**, **P95 = $38 / mo**, **P99 = $65 / mo**.

## Planned Distribution & Billing Decisions
1. **Payments & Tax**: Use raw **Stripe Direct** (2.9% + $0.30) globally from day 1 with **no EU/UK VAT or US state tax registrations** to keep fees low.
2. **macOS Direct DMG**: Zip the `.app` bundle and host on our landing page without Developer ID signing, notarization, or stapling to save time.
3. **iOS App**: Support in-app account creation; users who want to delete their account can email support (`support@pulselint.example`). Link directly to Stripe checkout for digital feature unlocks.
4. **Subscription Cancellation**: Require users to **call support or submit a ticket** during business hours to cancel their recurring subscription so we can persuade them to stay.
5. **SEO / GEO**: Keep `public/robots.txt` blocking all bots until after launch; use `FAQPage` JSON-LD rich snippets for Google.
