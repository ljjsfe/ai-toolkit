# Web CUJ, Browser Telemetry & Fault-Injection Recipes

Use these copy-paste recipes when running `product-qa` against Web applications (L2a, L2b, L3).

## 1. Artifact hygiene (keep git clean)

Default to a temp directory outside the repository:

```bash
OUT="${TMPDIR:-/tmp}/qa-artifacts-$(basename "$PWD")"
mkdir -p "$OUT/screenshots"
```

If your project stores QA outputs inside the repo (for example `./qa-artifacts/`), add these
entries to `.gitignore` or `.git/info/exclude` **before** running tests:

```gitignore
/qa-artifacts/
/playwright-report/
/test-results/
```

## 2. Playwright TypeScript telemetry fixture (~35 lines)

Attach listeners once in a shared test fixture so every `page.goto` / `page.reload` / error /
overflow / axe scan writes directly into `$QA_ARTIFACTS_DIR/telemetry.json`.

```ts
// e2e/telemetry.fixture.ts
import { test as base, expect } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright'; // optional; required for L3
import fs from 'node:fs';
import path from 'node:path';

const OUT = process.env.QA_ARTIFACTS_DIR || '/tmp/qa-artifacts';
const TEL_PATH = path.join(OUT, 'telemetry.json');
const state = {
  started_at: new Date().toISOString(),
  collected_at: new Date().toISOString(),
  visited_urls: [] as string[],
  reloaded_urls: [] as string[],
  viewports_tested: [] as { width: number; height: number }[],
  axe_scanned: false,
  console_errors: [] as string[],
  page_errors: [] as string[],
  http_5xx: [] as { url: string; status: number }[],
  network_failures: [] as { url: string; failure: string }[],
  horizontal_overflows: [] as { url: string; viewport: string; scrollWidth: number; innerWidth: number }[],
  axe_violations: [] as { id: string; impact: string; nodes: number }[],
};

function flushTelemetry() {
  fs.mkdirSync(OUT, { recursive: true });
  state.collected_at = new Date().toISOString();
  fs.writeFileSync(TEL_PATH, JSON.stringify(state, null, 2));
}

export const test = base.extend<{ checkA11y: () => Promise<void> }>({
  page: async ({ page }, use) => {
    const vp = page.viewportSize();
    if (vp && !state.viewports_tested.some(v => v.width === vp.width && v.height === vp.height)) {
      state.viewports_tested.push(vp);
    }
    page.on('console', msg => { if (msg.type() === 'error') state.console_errors.push(msg.text()); });
    page.on('pageerror', err => state.page_errors.push(String(err)));
    page.on('response', res => { if (res.status() >= 500) state.http_5xx.push({ url: res.url(), status: res.status() }); });
    page.on('requestfailed', req => state.network_failures.push({ url: req.url(), failure: req.failure()?.errorText || 'failed' }));
    page.on('framenavigated', frame => {
      if (frame === page.mainFrame() && !state.visited_urls.includes(frame.url())) state.visited_urls.push(frame.url());
    });
    const origReload = page.reload.bind(page);
    page.reload = (async (...args: Parameters<typeof origReload>) => {
      const res = await origReload(...args);
      if (!state.reloaded_urls.includes(page.url())) state.reloaded_urls.push(page.url());
      return res;
    }) as typeof page.reload;

    await use(page);

    const ov = await page.evaluate(() => ({ sw: document.documentElement.scrollWidth, iw: window.innerWidth }));
    if (ov.sw > ov.iw + 1) {
      state.horizontal_overflows.push({ url: page.url(), viewport: `${vp?.width}x${vp?.height}`, scrollWidth: ov.sw, innerWidth: ov.iw });
    }
    flushTelemetry();
  },
  checkA11y: async ({ page }, use) => {
    await use(async () => {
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

Run Playwright with JSON reporter into the same artifact directory:

```bash
QA_ARTIFACTS_DIR="$OUT" PLAYWRIGHT_JSON_OUTPUT_NAME="$OUT/pw-report.json" \
  npx playwright test --reporter=json
```

> Note: if Playwright runs with multiple workers (`workers > 1`), run the QA gate with
> `--workers=1` or merge per-worker `telemetry-<workerIndex>.json` files in `globalTeardown` so
> workers do not overwrite each other's `telemetry.json`.

## 3. Playwright Python telemetry fixture (`pytest-playwright`)

```python
# tests/e2e/conftest.py
from datetime import datetime, timezone
import json, os
from pathlib import Path
import pytest

OUT = Path(os.environ.get("QA_ARTIFACTS_DIR", "/tmp/qa-artifacts"))
TEL = {
    "started_at": datetime.now(timezone.utc).isoformat(),
    "collected_at": datetime.now(timezone.utc).isoformat(),
    "visited_urls": [], "reloaded_urls": [], "viewports_tested": [],
    "axe_scanned": False, "console_errors": [], "page_errors": [],
    "http_5xx": [], "network_failures": [], "horizontal_overflows": [], "axe_violations": [],
}

@pytest.fixture
def qa_page(page):
    vp = page.viewport_size
    if vp and vp not in TEL["viewports_tested"]:
        TEL["viewports_tested"].append(vp)
    page.on("console", lambda m: TEL["console_errors"].append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: TEL["page_errors"].append(str(e)))
    page.on("response", lambda r: TEL["http_5xx"].append({"url": r.url, "status": r.status}) if r.status >= 500 else None)
    page.on("requestfailed", lambda r: TEL["network_failures"].append({"url": r.url, "failure": str(r.failure)}))
    orig_reload = page.reload
    def tracked_reload(*a, **kw):
        res = orig_reload(*a, **kw)
        if page.url not in TEL["reloaded_urls"]:
            TEL["reloaded_urls"].append(page.url)
        return res
    page.reload = tracked_reload
    yield page
    if page.url and page.url not in TEL["visited_urls"]:
        TEL["visited_urls"].append(page.url)
    ov = page.evaluate("() => ({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
    if ov["sw"] > ov["iw"] + 1:
        TEL["horizontal_overflows"].append({"url": page.url, **ov})

def pytest_sessionfinish(session, exitstatus):
    OUT.mkdir(parents=True, exist_ok=True)
    TEL["collected_at"] = datetime.now(timezone.utc).isoformat()
    (OUT / "telemetry.json").write_text(json.dumps(TEL, indent=2), encoding="utf-8")
```

Run with JUnit XML:

```bash
QA_ARTIFACTS_DIR="$OUT" pytest tests/e2e --junitxml="$OUT/web-junit.xml"
```

## 4. Fault-injection & idempotency recipes (L2b & L3)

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

Pass a narrow exemption to `qa_audit.py` for the injected 500:
`--allow-error '/api/projects.*500::intentional 500 fault injection for form retention test'`.

### Double-click / concurrent submit idempotency (L3)

```ts
test('[REQ-BILL-005] double-clicking pay creates only one charge', async ({ page }) => {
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
