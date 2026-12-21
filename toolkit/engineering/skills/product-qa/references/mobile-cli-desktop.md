# Mobile, API, CLI & Desktop Runtime QA Recipes

Load this reference when `product-qa` targets Mobile Web/PWA, native iOS/Android, APIs, CLIs, or
Desktop apps (Tauri/Electron).

## 1. Mobile Web & PWA (automated + `Needs real hardware` split)

Automate everything measurable in Playwright at mobile viewport (`390x844`, `hasTouch: true`):

- Zero horizontal overflow (`scrollWidth <= innerWidth + 1`) on every modified route.
- Zero `console.error`, `pageerror`, or HTTP 5xx.
- Tap targets and sticky bottom bars do not obscure primary actions; modals/drawers open and close
  cleanly.
- Cross-check CSS/meta invariants in `mobile-native` (`100dvh` vs `100vh`, `16px`
  input font size to stop iOS Safari auto-zoom, `env(safe-area-inset-*)`, sticky hover guard,
  `touch-action`).

Because headless Chromium cannot faithfully emulate physical mobile OS quirks, **always** list
untested device behaviors under `Needs real hardware` in your QA summary for human verification:

- Soft keyboard appearance & scroll-into-view on focused inputs inside forms/bottom sheets.
- Physical notch, Dynamic Island, and home-indicator safe-area overlap.
- Pull-to-refresh / overscroll-behavior conflicts on scrollable sheets and horizontal carousels.
- Real iOS Safari / Android Chrome session cookies, passkeys, and PWA install/resume behavior.

## 2. Native iOS / Android (Maestro YAML → JUnit XML)

Use [Maestro](https://maestro.mobile.dev/) (Apache-2.0) for deterministic simulator/emulator flows
and emit JUnit XML directly to `qa_audit.py`:

```yaml
# flows/checkout.yaml
appId: com.example.app
---
- launchApp:
    clearState: true
- assertVisible: "Sign in"
- tapOn: "Email"
- inputText: "qa-tenant-a@example.com"
- tapOn: "Continue"
- assertVisible: "Dashboard"
```

```bash
OUT="${TMPDIR:-/tmp}/qa-artifacts-$(basename "$PWD")"
mkdir -p "$OUT"
maestro test flows/ --format junit --output "$OUT/maestro-junit.xml"
python3 <skill-dir>/scripts/qa_audit.py --mode mobile --tier l2b \
  --report "$OUT/maestro-junit.xml"
```

## 3. API, Webhook & Contract QA (L1 & multi-report L3)

Run against a real started process and test database (not mocked route handlers):

1. **Positive contract**: valid payload returns expected 2xx + schema fields.
2. **Malformed / adversarial inputs**: invalid JSON, missing required fields, wrong types,
   oversized strings, and boundary numbers return **4xx** (never 500 or raw stack trace).
3. **Write-then-read persistence**: `POST`/`PUT` followed by a fresh `GET` confirms real storage.
4. **Auth & two-tenant negative control (L3)**: missing token → 401; Tenant B token on Tenant A
   ID → 403/404; invalid webhook HMAC signature → 400/401.

### Option A: Pytest JUnit

```bash
pytest tests/e2e_api --junitxml="$OUT/api-junit.xml"
python3 <skill-dir>/scripts/qa_audit.py --mode api --tier l1 \
  --report "$OUT/api-junit.xml" [--spec changes/<slug>]
```

### Option B: Hurl (Apache-2.0) black-box HTTP journeys

```hurl
# qa/billing.hurl — [REQ-BILL-001]
POST {{base_url}}/api/invoices
Authorization: Bearer {{token_a}}
{"amount_cents": 1900, "currency": "USD"}
HTTP 201
[Captures]
invoice_id: jsonpath "$.id"

GET {{base_url}}/api/invoices/{{invoice_id}}
Authorization: Bearer {{token_a}}
HTTP 200
[Asserts]
jsonpath "$.amount_cents" == 1900

# Two-tenant negative control (Tenant B must be denied)
GET {{base_url}}/api/invoices/{{invoice_id}}
Authorization: Bearer {{token_b}}
HTTP 403
```

```bash
hurl --test --variable base_url=http://127.0.0.1:8000 \
  --report-junit "$OUT/hurl-junit.xml" qa/*.hurl
python3 <skill-dir>/scripts/qa_audit.py --mode api --report "$OUT/hurl-junit.xml"
```

### Option C: OpenAPI fuzzing with Schemathesis (MIT)

When an OpenAPI spec exists and L1/L3 changes touch public schemas, run targeted property fuzzing
to catch unhandled 500s on edge inputs:

```bash
schemathesis run http://127.0.0.1:8000/openapi.json \
  --checks not_a_server_error,status_code_conformance \
  --report junit --report-junit-path "$OUT/schemathesis-junit.xml"
```

## 4. CLI & Desktop Apps (Tauri / Electron)

- **CLI tools (`--mode cli`)**: invoke the built binary as a black-box subprocess inside an
  isolated temp directory (`--help`, happy path, invalid flags/malformed files returning clean
  non-zero exit code without raw traceback, idempotent re-run). Emit JUnit XML from `pytest`,
  `go test` (`gotestsum --junitfile`), or `vitest --reporter=junit` and verify with
  `qa_audit.py --mode cli --report "$OUT/cli-junit.xml"`.
- **Electron / Tauri**:
  - Electron: drive the packaged or dev app with Playwright `_electron.launch(...)` and reuse the
    same telemetry listener pattern from `web-cuj-and-telemetry.md`.
  - Tauri: drive the compiled binary via `tauri-driver` (WebDriver) or verify the frontend bundle
    plus real Rust IPC commands in integration tests, outputting JUnit XML / Playwright JSON to
    `qa_audit.py`.
