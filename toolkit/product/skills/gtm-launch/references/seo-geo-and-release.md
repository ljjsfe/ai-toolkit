# SEO, 2026 GEO/AEO & OPC Release Preflight Reference

## 1. 2026 GEO / AEO — AI Search vs Training Crawler Matrix

Do not write a blind `Disallow: /` across AI user-agents — blocking search crawlers erases your
product from ChatGPT Search, Claude Search, and Perplexity shortlists.

| Crawler | Role | Recommended default |
|---|---|---|
| `OAI-SearchBot` | OpenAI Search / citations | `Allow: /` |
| `Claude-SearchBot` | Anthropic web search | `Allow: /` |
| `PerplexityBot` | Perplexity search index | `Allow: /` |
| `GPTBot` / `ClaudeBot` / `CCBot` | Foundation model training | Decide explicitly per IP policy (`Disallow: /` does not block search bots above) |

### Machine-readable fact surfaces
- Put pricing, tier limits, supported platforms, and comparison tables directly in SSR HTML
  (avoid image-only pricing cards or client-only hydration behind auth).
- Embed valid JSON-LD (`SoftwareApplication`, `Product`, `Offer`, `BreadcrumbList`,
  `Organization`) with exact price, currency, and category (skip `FAQPage`, retired by Google
  in May 2026; keep visible Q&A in plain HTML).
- Publish crisp `<product> vs <competitor>` pages with verifiable rows and explicit "when NOT to
  choose us" boundaries — honest qualification increases both human conversion and AI citation trust.

## 2. Programmatic Comparison Page Blueprint

Every comparison page must answer five buyer questions without fluff:
1. **Who each tool is built for** (one-sentence verdict at the top).
2. **Side-by-side factual matrix** (pricing model, deployment/privacy, key limits, integrations — dated).
3. **Where the competitor wins** (concrete scenarios; builds credibility).
4. **Where we win** (measurable workflow difference).
5. **Migration friction & risk reversal** (import path, time to switch, refund/trial terms).

## 3. OPC Platform Distribution Go/No-Go Checklist

### macOS (Direct DMG / ZIP outside Mac App Store)
1. Sign with Developer ID Application + hardened runtime (`--options runtime --timestamp`).
2. Notarize with `xcrun notarytool submit <archive> --keychain-profile <profile> --wait`.
3. Staple the ticket (`xcrun stapler staple <app-or-dmg>`) so Gatekeeper verifies offline.
4. Smoke-test on a clean user account or VM by downloading over HTTPS (triggers quarantine xattr).

### iOS / macOS App Store
1. **`PrivacyInfo.xcprivacy`**: declare `NSPrivacyTracking`, `NSPrivacyTrackingDomains`,
   `NSPrivacyCollectedDataTypes`, and every Required Reason API in `NSPrivacyAccessedAPITypes`
   (e.g., `UserDefaults`, file timestamps, disk space, system boot time).
2. **Guideline 3.1.1 (Payments)**: digital features unlocked inside iOS must use StoreKit IAP
   unless explicitly qualifying under reader/multiplatform/approved external-link rules for the
   target storefront. Never ship surprise Stripe checkout links inside iOS without checking current
   storefront entitlement rules.
3. **Guideline 5.1.1(v) (Account Deletion)**: if the app supports account creation, it MUST
   provide in-app self-serve account deletion (not "email support to delete").

### Launch & Marketing Email Deliverability (Gmail / Yahoo / Outlook bulk rules)
1. Valid SPF, DKIM (2048-bit), and DMARC (`p=none` minimum, `p=quarantine`/`reject` preferred).
2. **RFC 8058 one-click unsubscribe**: both headers present on bulk/marketing mail:
   - `List-Unsubscribe: <https://yourdomain.example/unsub?token=...>`
   - `List-Unsubscribe-Post: List-Unsubscribe=One-Click`
3. Honor one-click POST requests within 48 hours without requiring login.
4. Keep spam complaint rate strictly `< 0.1%` (hard danger line `0.3%`).

## 4. Referral & Review Loop Guardrails

- **Two-sided credit formula**: `total_reward = referrer_credit + referee_discount`; require
  `total_reward <= 0.30 * Gross_LTV` and trigger only after the referee completes a non-refunded
  first payment (or verified activation milestone).
- **Anti-abuse minimum**: block self-referrals (same payment method / domain / device fingerprint)
  and cap monthly free-credit accrual.
- **Review campaigns**: ask right after a concrete value moment (successful export, milestone
  completed, resolved support ticket) — never gate features or pay for positive reviews.
