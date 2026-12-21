# Web CUJ, Browser Telemetry & Fault-Injection Recipes

Use these copy-paste recipes when running `product-qa` against Web applications (L2a, L2b, L3).

## 1. Artifact hygiene (keep git clean)

Default to a fresh temp directory outside the repository before every run so stale worker
telemetry files never linger:

```bash
OUT="${TMPDIR:-/tmp}/qa-artifacts-$(basename "$PWD")"
rm -rf "$OUT/telemetry"
mkdir -p "$OUT/telemetry" "$OUT/screenshots"
```

Always pass `--output "$OUT/test-results"` to Playwright **and** ensure these entries exist in
`.gitignore` or `.git/info/exclude` before running (otherwise Playwright's default
`test-results/.last-run.json` can dirty `git status` and trigger Tier 0 / `spec_check.py drift`):

```gitignore
/qa-artifacts/
/playwright-report/
/test-results/
```

## 2. Playwright TypeScript telemetry fixture (multi-worker & multi-project safe)

Each worker process writes its own `telemetry-<pid>.json` inside `$QA_ARTIFACTS_DIR/telemetry/`,
and `qa_audit.py --telemetry "$OUT/telemetry"` merges every file — so parallel workers, Desktop +
Mobile projects, and retry worker restarts never overwrite each other's viewports or errors.
`@axe-core/playwright` is imported dynamically inside `checkA11y` so L2a/L2b suites work without
installing it.

```ts
// e2e/telemetry.fixture.ts
import { test as base, expect } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';

const OUT = process.env.QA_ARTIFACTS_DIR || '/tmp/qa-artifacts';
const TEL_DIR = path.join(OUT, 'telemetry');
const TEL_PATH = path.join(TEL_DIR, `telemetry-${process.pid}.json`);
const state = {
  started_at: new Date().toISOString(),
  collected_at: new Date().toISOString(),
  visited_urls: [] as string[],
  reloaded_urls: [] as string[],
  viewports_tested: [] as { width: number; height: number }[],
  axe_scanned: false,
  console_errors: [] as { text: string; url: string }[],
  page_errors: [] as string[],
  http_5xx: [] as { url: string; status: number }[],
  network_failures: [] as { url: string; failure: string }[],
  horizontal_overflows: [] as { url: string; viewport: string; scrollWidth: number; innerWidth: number }[],
  axe_violations: [] as { id: string; impact: string; nodes: number }[],
};

function recordViewport(vp: { width: number; height: number } | null) {
  if (vp && !state.viewports_tested.some(v => v.width === vp.width && v.height === vp.height)) {
    state.viewports_tested.push(vp);
  }
}

function flushTelemetry() {
  fs.mkdirSync(TEL_DIR, { recursive: true });
  state.collected_at = new Date().toISOString();
  fs.writeFileSync(TEL_PATH, JSON.stringify(state, null, 2));
}

export const test = base.extend<{ checkA11y: () => Promise<void> }>({
  page: async ({ page }, use) => {
    recordViewport(page.viewportSize());
    page.on('console', msg => {
      if (msg.type() === 'error') {
        state.console_errors.push({ text: msg.text(), url: msg.location()?.url || page.url() });
      }
    });
    page.on('pageerror', err => state.page_errors.push(String(err)));
    page.on('response', res => { if (res.status() >= 500) state.http_5xx.push({ url: res.url(), status: res.status() }); });
    page.on('requestfailed', req => state.network_failures.push({ url: req.url(), failure: req.failure()?.errorText || 'failed' }));
    page.on('framenavigated', frame => {
      if (frame === page.mainFrame() && !state.visited_urls.includes(frame.url())) state.visited_urls.push(frame.url());
    });
    const origSetViewport = page.setViewportSize.bind(page);
    page.setViewportSize = (async (size: { width: number; height: number }) => {
      await origSetViewport(size);
      recordViewport(size);
    }) as typeof page.setViewportSize;
    const origReload = page.reload.bind(page);
    page.reload = (async (...args: Parameters<typeof origReload>) => {
      const res = await origReload(...args);
      recordViewport(page.viewportSize());
      if (!state.reloaded_urls.includes(page.url())) state.reloaded_urls.push(page.url());
      return res;
    }) as typeof page.reload;

    try {
      await use(page);
      if (!page.isClosed()) {
        recordViewport(page.viewportSize());
        const ov = await page.evaluate(() => ({ sw: document.documentElement.scrollWidth, iw: window.innerWidth }));
        const vp = page.viewportSize();
        if (ov.sw > ov.iw + 1) {
          state.horizontal_overflows.push({ url: page.url(), viewport: `${vp?.width}x${vp?.height}`, scrollWidth: ov.sw, innerWidth: ov.iw });
        }
      }
    } finally {
      flushTelemetry();
    }
  },
  checkA11y: async ({ page }, use) => {
    await use(async () => {
      const { default: AxeBuilder } = await import('@axe-core/playwright');
      const res = await new AxeBuilder({ page }).analyze();
      state.axe_scanned = true;
      for (const v of res.violations) {
        state.axe_violations.push({ id: v.id, impact: v.impact || 'minor', nodes: v.nodes.length });
      }
      flushTelemetry();
    });
  },
});
export { expect };
```

Run Playwright cleanly into `$OUT` (never polluting the repo root):

```bash
rm -rf "$OUT/telemetry" && mkdir -p "$OUT/telemetry"
QA_ARTIFACTS_DIR="$OUT" PLAYWRIGHT_JSON_OUTPUT_NAME="$OUT/pw-report.json" \
  npx playwright test --reporter=json --output "$OUT/test-results"
python3 <skill-dir>/scripts/qa_audit.py --mode web --tier l2b \
  --report "$OUT/pw-report.json" --telemetry "$OUT/telemetry"
```

## 3. Playwright Python telemetry fixture (`pytest-playwright`, `pytest-xdist` safe)

```python
# tests/e2e/conftest.py
from datetime import datetime, timezone
import json, os
from pathlib import Path
import pytest

OUT = Path(os.environ.get("QA_ARTIFACTS_DIR", "/tmp/qa-artifacts"))
TEL_DIR = OUT / "telemetry"
TEL = {
    "started_at": datetime.now(timezone.utc).isoformat(),
    "collected_at": datetime.now(timezone.utc).isoformat(),
    "visited_urls": [], "reloaded_urls": [], "viewports_tested": [],
    "axe_scanned": False, "console_errors": [], "page_errors": [],
    "http_5xx": [], "network_failures": [], "horizontal_overflows": [], "axe_violations": [],
}

def _record_vp(vp):
    if vp and vp not in TEL["viewports_tested"]:
        TEL["viewports_tested"].append(vp)

@pytest.fixture
def qa_page(page):
    _record_vp(page.viewport_size)
    page.on(
        "console",
        lambda m: TEL["console_errors"].append({"text": m.text, "url": (m.location or {}).get("url") or page.url})
        if m.type == "error" else None,
    )
    page.on("pageerror", lambda e: TEL["page_errors"].append(str(e)))
    page.on("response", lambda r: TEL["http_5xx"].append({"url": r.url, "status": r.status}) if r.status >= 500 else None)
    page.on("requestfailed", lambda r: TEL["network_failures"].append({"url": r.url, "failure": str(r.failure)}))
    orig_set_vp = page.set_viewport_size
    def tracked_set_vp(size):
        orig_set_vp(size)
        _record_vp(size)
    page.set_viewport_size = tracked_set_vp
    orig_reload = page.reload
    def tracked_reload(*a, **kw):
        res = orig_reload(*a, **kw)
        _record_vp(page.viewport_size)
        if page.url not in TEL["reloaded_urls"]:
            TEL["reloaded_urls"].append(page.url)
        return res
    page.reload = tracked_reload
    try:
        yield page
        if not page.is_closed():
            _record_vp(page.viewport_size)
            if page.url and page.url not in TEL["visited_urls"]:
                TEL["visited_urls"].append(page.url)
            ov = page.evaluate("() => ({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
            if ov["sw"] > ov["iw"] + 1:
                TEL["horizontal_overflows"].append({"url": page.url, **ov})
    finally:
        TEL_DIR.mkdir(parents=True, exist_ok=True)
        TEL["collected_at"] = datetime.now(timezone.utc).isoformat()
        (TEL_DIR / f"telemetry-{os.getpid()}.json").write_text(json.dumps(TEL, indent=2), encoding="utf-8")

@pytest.fixture
def check_a11y(qa_page):
    """Optional L3 accessibility scan (requires axe-playwright-python)."""
    def _run():
        from axe_playwright_python.sync_playwright import Axe
        res = Axe().run(qa_page)
        TEL["axe_scanned"] = True
        for v in res.response.get("violations", []):
            TEL["axe_violations"].append({"id": v["id"], "impact": v.get("impact") or "minor", "nodes": len(v.get("nodes", []))})
    return _run
```

Run with JUnit XML:

```bash
rm -rf "$OUT/telemetry" && mkdir -p "$OUT/telemetry"
QA_ARTIFACTS_DIR="$OUT" pytest tests/e2e --junitxml="$OUT/web-junit.xml"
python3 <skill-dir>/scripts/qa_audit.py --mode web --tier l2b \
  --report "$OUT/web-junit.xml" --telemetry "$OUT/telemetry"
```

## 4. Fault-injection, common noise exemptions & idempotency recipes (L2b & L3)

### Form-value retention on HTTP 500 (L2b / L3)

```ts
test('[REQ-PROJ-002] keeps filled form values when submit hits 500', async ({ page }) => {
  await page.goto('/projects/new');
  await page.getByLabel('Project name').fill('Acme Enterprise Migration');
  await page.route('**/api/projects', route =>
    route.fulfill({ status: 500, contentType: 'application/json', body: '{"error":"db busy"}' }),
  );
  await page.getByRole('button', { name: 'Create project' }).click();
  await expect(page.getByRole('alert')).toBeVisible();
  await expect(page.getByLabel('Project name')).toHaveValue('Acme Enterprise Migration');
});
```

Pass a narrow exemption to `qa_audit.py` — because `qa_audit.py` formats `http_5xx` as
`<url> status=<status>` and console errors as `[<url>] <text>`, one narrow regex covers both
the injected HTTP 500 and Chromium's companion `Failed to load resource ... status of 500`
console entry:

```bash
--allow-error '/api/projects.*500::intentional 500 fault injection for form retention test'
```

### Common legitimate noise exemptions

Keep exemptions scoped to the exact endpoint or asset (never broad wildcards):
- Intentional L3 two-tenant 403/404 browser fetch: `--allow-error '/api/invoices/.*403::expected tenant-B negative control'`
- Known missing favicon in local dev server: `--allow-error 'favicon\.ico.*404::local dev server has no favicon'`

### Double-click / concurrent submit idempotency (L3)

Verify **both** client de-duplication and persisted backend count after `page.reload()` (and for
payment/billing APIs, also send two direct API `POST` calls with the same `Idempotency-Key` in
your L1/L3 API suite to verify server-side idempotency independently of UI button disabling):

```ts
test('[REQ-BILL-005] double-clicking pay creates only one charge', async ({ page, request }) => {
  await page.goto('/checkout');
  let postCount = 0;
  await page.route('**/api/charges', async route => {
    postCount += 1;
    await new Promise(r => setTimeout(r, 300));
    await route.continue();
  });
  const btn = page.getByRole('button', { name: 'Pay now' });
  await Promise.all([btn.click(), btn.click({ force: true }).catch(() => {})]);
  await expect(page.getByText('Payment confirmed')).toBeVisible();
  await page.reload();
  expect(postCount).toBe(1);
  const charges = await (await request.get('/api/charges?order=current')).json();
  expect(charges.items).toHaveLength(1);
});
```

## 5. Seed state, semantic locators & anti-healer guard

- **Auth state reuse**: authenticate once in a `seed` setup test (`storageState`) and create a
  second `storageState` for Tenant B in L3 two-tenant negative tests.
- **Locators**: prefer `getByRole`, `getByLabel`, `getByPlaceholder`, `getByText`, `getByTestId`.
  Avoid brittle CSS/XPath chains and never wrap assertions in fuzzy LLM clickers.
- **Healer rule**: AI test generators are useful for drafting initial `.spec.ts` files, but never
  auto-accept an auto-healer diff that widens selectors, removes assertions, or inserts
  `test.skip` / `test.fixme` to make a broken product appear green.
