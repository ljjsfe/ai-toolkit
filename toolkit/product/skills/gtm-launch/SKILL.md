---
name: gtm-launch
description: >-
  Plan and ship launches: positioning (.agents/product-marketing.md), SEO/GEO/AEO (2026 crawler &
  live-URL audit), comparisons, ASO, cadence, referral math, OPC preflight (codesign, PrivacyInfo,
  RFC 8058). Trigger on 发布, 上架, SEO, GEO, 推荐裂变, launch.
version: 1.1.0
sources:
  - upstream/marketingskills/skills/{product-marketing,launch,referrals}/SKILL.md (MIT) — positioning context doc, staged launch cadence, referral economics and review campaigns [port ".agents/product-marketing.md" "staged launch cadence" "referral economics"]
  - authored for this toolkit — 2026 GEO/AEO crawler split (OAI-SearchBot/Claude-SearchBot/PerplexityBot vs training crawlers), OPC Go/No-Go release preflight (macOS notarization, iOS PrivacyInfo.xcprivacy & 5.1.1(v), RFC 8058), and launch_audit.py static checker [port "oai-searchbot" "privacyinfo.xcprivacy" "rfc 8058 one-click" "scripts/launch_audit.py"]
  - authored for this toolkit (live URL GEO/SEO audit, visual proof & HTML report) — launch_audit.py --url live-site mode (robots/sitemap/canonical/meta/OG/SSR/JSON-LD/FAQPage) with --report-html output, plus Visual Proof & Blind Critic checklist [port "launch_audit.py --url" "--report-html" "visual proof & blind critic"]
---

# GTM Launch

A launch is an acquisition and distribution system, not a single posting day. Evidence on demand
comes from `customer-discovery`, price from `pricing`, and post-launch metric reads from
`experiment-readout`.

## Iron laws

1. **Ground positioning before writing launch copy.** Check `.agents/product-marketing.md`
   first. If it is missing or stale, create or refresh it with ICP, competitive alternatives,
   unique capabilities, proof points, and customer language before drafting assets.
2. **One primary acquisition channel per launch stage.** Solo founders and small teams lose
   momentum when they split across six channels at once; commit to one primary channel and one
   secondary reinforcement loop.
3. **Never ship without running the Go/No-Go preflight.** Static release invariants — AI search
   crawler access, structured Schema, Apple signing/privacy manifests, and email one-click
   unsubscribe — are verified mechanically with `<skill-dir>/scripts/launch_audit.py`, not by memory.
4. **Reward verified value, not empty signups.** Referral incentives must sit below customer
   acquisition payback and trigger only on activated or paid milestones, never raw account creation.

## Step 1 — Positioning context (`.agents/product-marketing.md`)

Keep one repo-local positioning file at `.agents/product-marketing.md` covering:
- **Competitive alternatives**: what the buyer actually does today if you do not exist.
- **Unique attributes & value**: concrete capabilities and measurable outcomes.
- **Best-fit ICP & verbatim language**: exact phrases from users (`customer-discovery`), no jargon.
- **Brand values with cost**: only list values that name what they cost us or what features/tactics we refuse.
- **Proof & boundaries**: what is verified today vs explicitly out of scope.

## Step 2 — Discoverability: Technical SEO, Programmatic Comparisons, 2026 GEO/AEO & ASO

Read `references/seo-geo-and-release.md` before building launch pages or store listings. Core gates:
- **Technical SEO & Programmatic Comparisons**: build high-intent `<product> vs <alternative>`
  and `<alternative> alternatives` pages grounded in verifiable feature tables and honest
  trade-offs ("choose X if..., choose us if..."), with clean canonicals, sitemap, and SSR HTML.
- **2026 GEO / AEO (AI Search Visibility)**: explicitly separate AI **search** crawlers
  (`OAI-SearchBot`, `Claude-SearchBot`, `PerplexityBot` — allow so buyers find you in AI answers)
  from model **training** crawlers (`GPTBot`, `ClaudeBot`, `CCBot` — allow or block per IP policy).
  Render pricing, limits, and comparison facts in server-rendered HTML tables plus valid JSON-LD
  (`SoftwareApplication` / `Product` / `Offer` / `Organization`; note Google retired FAQ rich
  results on May 7, 2026 — keep visible Q&A in HTML for readers/AI, skip `FAQPage` schema).
- **ASO (App Store / Mac App Store)**: lead subtitle and first two screenshots with the primary
  job-to-be-done, localize high-intent keywords, and match store promises to first-run onboarding.

## Step 3 — Staged launch cadence & referral economics

- **Staged launch cadence**:
  1. *Quiet beta (10–30 ICP users)*: validate activation and fix onboarding friction (`activation-and-retention`).
  2. *Owned + community launch*: changelog, founder demo video, targeted communities (HN/Reddit/niche forums) where the pain is already discussed.
  3. *Directory & Product Hunt wave*: coordinate assets, first comment, and live Q&A only after the funnel converts cold traffic.
  4. *Post-launch momentum*: weekly shipped-changes notes and customer case studies.
- **Referral economics**: verify `Incentive_A + Incentive_B <= 0.30 * Gross_LTV` (or payback < 1
  billing cycle). Prefer two-sided product credits (extra usage/months) over cash until fraud
  controls exist; gate payout on the referred user's first paid invoice or verified activation.

## Step 4 — OPC Go/No-Go release preflight & Visual Proof

Run the deterministic preflight against built assets (`--dir`) or a live staging/production site (`--url`), optionally emitting a standalone visual HTML report (`--report-html`):

```bash
python3 <skill-dir>/scripts/launch_audit.py --dir <build-or-public-dir> [--privacy path/to/PrivacyInfo.xcprivacy] [--email path/to/campaign.eml]
python3 <skill-dir>/scripts/launch_audit.py --url https://example.com [--report-html launch-audit.html] [--json]
```

**Visual Proof & Blind Critic** (pair machine crawlability with human visual trust via existing browser tooling):
- Capture **desktop + mobile above-the-fold screenshots** and confirm clear headline hierarchy, primary CTA visibility, and zero horizontal overflow.
- Verify **OG social card** metadata (`og:title`, `og:description`, `og:image`) renders cleanly for link previews.
- Run a brief **blind visual critique** against a Golden Master or reference landing page (`impeccable`) to catch generic AI template clutter or broken contrast before launch.

For interactive web or app launches, pair this preflight with runtime L3 E2E sign-off
(`product-qa`, `qa_audit.py --tier l3`) before customer delivery or public launch (static marketing
or content-only launches need only an L2a display check). Confirm platform distribution gates from
`references/seo-geo-and-release.md`:
- **macOS direct distribution**: hardened runtime `codesign` + `xcrun notarytool submit --wait` + `xcrun stapler staple`.
- **iOS / App Store**: complete `PrivacyInfo.xcprivacy`, Apple Guideline 3.1.1 in-app purchase vs reader/external-link boundaries, and Guideline 5.1.1(v) in-app self-serve account deletion.
- **Lifecycle & launch email**: SPF/DKIM/DMARC aligned, plus **RFC 8058 one-click** `List-Unsubscribe` (`https://`) and `List-Unsubscribe-Post: List-Unsubscribe=One-Click`.

## Output

```
Positioning doc:   .agents/product-marketing.md (present / updated / gaps)
Primary channel:   <one primary channel> + <one reinforcement loop>
SEO / GEO / ASO:   robots.txt crawler split · comparison pages · JSON-LD · store metadata
Launch cadence:    stage 1 (beta) → stage 2 (community) → stage 3 (directory) → stage 4 (weekly)
Referral math:     two-sided incentive vs LTV/payback + anti-fraud trigger
Go/No-Go preflight: launch_audit.py exit status + macOS/iOS/email checklist
Hand-offs:         runtime E2E Go/No-Go → product-qa · activation/retention → activation-and-retention · pricing → pricing · post-launch lift → experiment-readout
```
