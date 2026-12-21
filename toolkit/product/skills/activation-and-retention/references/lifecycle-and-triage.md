# Lifecycle, Cancellation Compliance & OPC Triage Reference

## 1. Cancellation Compliance Baseline (Federal ROSCA & California ARL)

- **Legal status note**: While the FTC's 2024 Click-to-Cancel rule was vacated by the Eighth Circuit
  in July 2025 (with the FTC restarting rulemaking in March 2026), **Federal ROSCA** (`15 U.S.C. § 8403`,
  Restore Online Shoppers' Confidence Act) and **California's Automatic Renewal Law (ARL, 2025 amendments)**
  plus equivalent state/EU consumer rules remain actively enforced.
- **Non-negotiable requirements**:
  1. Disclose recurring price, billing frequency, and renewal terms clearly *before* payment.
  2. Obtain affirmative consent to auto-renewal and send a written confirmation with cancel instructions.
  3. If the user signed up online, provide an online self-serve cancel mechanism in the same
     medium (no mandatory phone call, chat queue, or support ticket to cancel).
  4. You may show *one* concise reason-capture + save-offer step (pause or downgrade), provided
     a clear "Continue to cancel" action remains unobstructed and confirms cancellation immediately.
  5. Send an explicit cancellation confirmation email showing the end-of-access date.

## 2. Dynamic Save Offer Matrix

| Exit reason | Wrong response | Effective dynamic save offer |
|---|---|---|
| "Too expensive / budget tight" | Permanent unconditioned 50% off | Downgrade to lower tier, or time-boxed 2-month retention credit tied to annual option |
| "Not using it enough / seasonal" | Discount | **Pause subscription** for 1–3 months with data preserved |
| "Couldn't get it set up" | Discount | Offer 15-minute async setup fix or template import + 14-day extension |
| "Missing feature X" | Promise an unscheduled ETA | Be honest; log in `customer-discovery`; offer notify-when-shipped + clean exit |
| "Switched to competitor Y" | Argue | Capture the exact switching trigger; let them leave cleanly |

## 3. Dunning Recovery Cadence (Failed Payments)

1. **Before failure**: send a gentle card-expiring notice 14 days ahead; enable Stripe/Paddle Smart Retries and card-updater.
2. **Day 0 (first failure)**: silent retry + in-app top banner with direct billing portal link.
3. **Day 2–3**: plain-text email from founder/billing explaining service continues during grace period + direct update link (no password wall if tokenized safely).
4. **Day 7**: second reminder stating exact downgrade/pause date.
5. **Day 14 (grace end)**: downgrade to read-only/free tier rather than deleting user data; keep 1-click reactivate intact.

## 4. B2B Cold Outreach Deliverability Checklist

- Dedicated sending domain (never send cold campaigns from the root product/transactional domain).
- Valid SPF, 2048-bit DKIM, DMARC aligned; custom tracking domain off; **no open-tracking pixels**.
- Cap daily volume per mailbox (`<= 30–50/day` after warm-up); keep bounce rate `< 2%` and spam complaints `< 0.1%`.
- Copy discipline: 1-line observed trigger (real company/repo/hiring signal), 1-line concrete problem & outcome, 1 low-friction question (no calendar link ambush on email 1).

## 5. Solo-Founder 4-Way Support Triage Cadence

Review every ticket weekly in a 20-minute batch:
- **Repeated activation tickets (>= 2 users hit the same step)**: fix the product/empty-state UI immediately instead of writing a longer help doc.
- **Feature requests**: never commit in a reply; ask what they do today and what it costs (`customer-discovery`).
- **Bugs**: reproduce with a test first (`debugging`), ship the fix, and close the loop personally (high-trust retention moment).
- **Price pushback**: log the segment and the alternative they compared against (`pricing`).
