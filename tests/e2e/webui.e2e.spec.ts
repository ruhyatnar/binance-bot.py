import { test, expect } from "@playwright/test";

const BASE_URL = process.env.BOT_E2E_URL;
if (!BASE_URL) {
  throw new Error("BOT_E2E_URL must be set (run `npm run test:e2e` to use the isolated E2E server)");
}

const ADMIN_TOKEN = process.env.BOT_ADMIN_TOKEN;
if (!ADMIN_TOKEN) {
  throw new Error("BOT_ADMIN_TOKEN must be set (run `npm run test:e2e` to use the isolated E2E server)");
}

test.describe("WebUI E2E — full feature coverage", () => {
  test.beforeEach(async ({ page }) => {
    await page.goto(BASE_URL);
    // Wait for the auth form to be present
    await expect(page.locator("#auth-form")).toBeVisible();
  });

  test("page loads, redirects to /ui, and shows auth form", async ({ page }) => {
    expect(page.url()).toContain("/ui");
    await expect(page.locator("h1")).toContainText("Binance Spot Bot");
    // run-badge reflects restored DB state (LOCKED or RUNNING)
    await expect(page.locator("#run-badge")).toContainText(/LOCKED|RUNNING|PAUSED/);
    await expect(page.locator("#env-badge")).toContainText(/UNKNOWN|TESTNET/);
    await expect(page.locator("#btn-connect")).toBeVisible();
    await expect(page.locator("#token-input")).toBeVisible();
  });

  test("health endpoint is reachable without auth", async ({ page }) => {
    const res = await page.request.get(`${BASE_URL}/api/v1/health`);
    expect(res.ok()).toBe(true);
    const body = await res.json();
    expect(body.status).toBe("ok");
    expect(body.testnet).toBe(true);
    expect(typeof body.paper_trading).toBe("boolean");
    expect(["PAPER", "LIVE_ARMED", "LIVE_DISARMED"]).toContain(body.trading_mode);
  });

  test("connect with admin token authenticates and loads status snapshot", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    // WS connects and status badges update
    await expect(page.locator("#env-badge")).toContainText("TESTNET");
    await expect(page.locator("#mode-badge")).toContainText(/PAPER|LIVE ARMED|LIVE DISARMED/);
    // Connect may resume (RUNNING) or stay paused depending on prior test state
    await expect(page.locator("#run-badge")).toContainText(/RUNNING|PAUSED/);
    await expect(page.locator("#btn-toggle")).toBeEnabled();
    await expect(page.locator("#btn-panic")).toBeEnabled();
    await expect(page.locator("#btn-config")).toBeEnabled();

    // KPI strip present
    await expect(page.locator("#kpi-balance")).toBeVisible();
    await expect(page.locator("#kpi-pnl")).toBeVisible();
    await expect(page.locator("#kpi-mid")).toBeVisible();
    await expect(page.locator("#kpi-spread")).toBeVisible();
  });

  test("status API returns full payload with auth", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    // Connect via WebSocket; wait for visual confirmation
    await expect(page.locator("#env-badge")).toContainText("TESTNET");
    await expect(page.locator("#run-badge")).toContainText(/RUNNING|PAUSED/);

    const res = await page.request.get(`${BASE_URL}/api/v1/status`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    expect(res.ok()).toBe(true);
    const body = await res.json();
    expect(body.testnet).toBe(true);
    expect(typeof body.paper_trading).toBe("boolean");
    expect(body.setup_required).toBe(false);
    expect(Array.isArray(body.symbols)).toBe(true);
    expect(body.symbols).toContain("BTCUSDT");
  });

  test("unauthorized requests are rejected with 401", async ({ page }) => {
    const res = await page.request.get(`${BASE_URL}/api/v1/status`);
    expect(res.status()).toBe(401);
  });

  test("toggle start/pause bot", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    // Connect via WebSocket; wait for visual confirmation
    await expect(page.locator("#env-badge")).toContainText("TESTNET");
    await expect(page.locator("#run-badge")).toContainText(/RUNNING|PAUSED/);

    await page.locator("#btn-toggle").click();
    // Bot stays paused. Verify UI reflects paused state.
    await expect(page.locator("#run-badge")).toContainText("PAUSED");
  });

  test("panic exit endpoint", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#btn-panic")).toBeEnabled();

    await page.locator("#btn-panic").click();
    await expect(page.locator("#panic-confirm-bar")).toBeVisible();
    await page.locator("#btn-panic-cancel").click();
    await expect(page.locator("#panic-confirm-bar")).toBeHidden();

    await page.locator("#btn-panic").click();
    await expect(page.locator("#panic-confirm-bar")).toBeVisible();
    await page.locator("#btn-panic-confirm").click();
    await page.waitForTimeout(800);
    await expect(page.locator("#panic-confirm-bar")).toBeHidden();

    // Panic exit executes (executor attached, returns executed status)
    const res = await page.request.post(`${BASE_URL}/api/v1/control/panic-exit`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    expect(res.ok()).toBe(true);
    const body = await res.json();
    expect(body.status).toBe("executed");
  });

  test("config editor GET and PATCH", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    await page.locator("#btn-config").click();
    await expect(page.locator("#config-modal")).toBeVisible();

    // Config fields should render
    await expect(page.locator("#config-fields")).toContainText("Take Profit Pct");
    await expect(page.locator("#config-fields")).toContainText("Stop Loss Pct");

    // Verify GET /api/v1/config returns data
    const res = await page.request.get(`${BASE_URL}/api/v1/config`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    expect(res.ok()).toBe(true);
    const body = await res.json();
    expect(body.strategy).toBeTruthy();
    expect(body.risk).toBeTruthy();
    expect(body.screener).toBeTruthy();

    // Close modal
    await page.locator("#btn-config-close").click();
    await expect(page.locator("#config-modal")).toBeHidden();
  });

  test("PATCH config updates runtime settings", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    // Patch take_profit_pct to a different value
    const res = await page.request.patch(`${BASE_URL}/api/v1/config`, {
      headers: {
        Authorization: `Bearer ${ADMIN_TOKEN}`,
        "Content-Type": "application/json",
      },
      data: { risk: { take_profit_pct: 5.5 } },
    });
    expect(res.ok()).toBe(true);
    const body = await res.json();
    expect(body.status).toBe("updated");
    expect(body.risk.take_profit_pct).toBe(5.5);
  });

  test("screener refresh", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    await page.locator("#btn-screener-refresh").click();
    await page.waitForTimeout(1000);

    const res = await page.request.post(`${BASE_URL}/api/v1/screener/refresh`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    // Screener callback may not be wired (503) or on cooldown (429)
    expect([200, 429, 503]).toContain(res.status());
    if (res.ok()) {
      const body = await res.json();
      expect(body.status).toBe("refreshed");
      expect(body.screener).toBeTruthy();
    }
  });

  test("backtest run", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    const res = await page.request.post(`${BASE_URL}/api/v1/backtest/run`, {
      headers: {
        Authorization: `Bearer ${ADMIN_TOKEN}`,
        "Content-Type": "application/json",
      },
      data: { symbol: "BTCUSDT", interval: "5m", limit: 100 },
    });
    expect(res.ok()).toBe(true);
    const body = await res.json();
    expect(body.symbol).toBe("BTCUSDT");
    expect(body.interval).toBe("5m");
    expect(typeof body.candles).toBe("number");
    expect(body.candles).toBeGreaterThan(0);
    expect(body.result).toBeTruthy();
  });

  test("trades endpoint returns list", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    const res = await page.request.get(`${BASE_URL}/api/v1/trades?limit=20`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    expect(res.ok()).toBe(true);
    const body = await res.json();
    expect(Array.isArray(body)).toBe(true);
  });

  test("audit orders endpoint", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    const res = await page.request.get(`${BASE_URL}/api/v1/audit-orders?limit=50`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    expect(res.ok()).toBe(true);
    const body = await res.json();
    expect(body.orders).toBeTruthy();
    expect(Array.isArray(body.orders)).toBe(true);
  });

  test("metrics endpoint", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    const res = await page.request.get(`${BASE_URL}/api/v1/metrics`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    expect(res.ok()).toBe(true);
    const body = await res.json();
    expect(typeof body.win_rate_pct).toBe("number");
    expect(typeof body.net_pnl).toBe("number");
    expect(typeof body.profit_factor).toBe("number");
  });

  test("system doctor", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    const res = await page.request.post(`${BASE_URL}/api/v1/system/doctor`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    expect(res.ok()).toBe(true);
    const body = await res.json();
    expect(typeof body.ok).toBe("boolean");
  });

  test("system preflight", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    const res = await page.request.post(`${BASE_URL}/api/v1/system/preflight`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    expect(res.ok()).toBe(true);
    const body = await res.json();
    expect(typeof body.ok).toBe("boolean");
  });

  test("test notification", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    const res = await page.request.post(`${BASE_URL}/api/v1/system/test-notification`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    expect(res.ok()).toBe(true);
    const body = await res.json();
    expect(typeof body.sent).toBe("boolean");
  });

  test("setup status endpoint", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    const res = await page.request.get(`${BASE_URL}/api/v1/setup/status`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    expect(res.ok()).toBe(true);
    const body = await res.json();
    expect(typeof body.setup_required).toBe("boolean");
    expect(typeof body.mode).toBe("string");
    expect(typeof body.has_api_key).toBe("boolean");
    expect(Array.isArray(body.symbols)).toBe(true);
  });

  test("logs endpoint", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    const res = await page.request.get(`${BASE_URL}/api/v1/logs?limit=50`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    expect(res.ok()).toBe(true);
    const body = await res.json();
    expect(Array.isArray(body.logs)).toBe(true);
  });

  test("candles endpoint for configured symbol", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    const res = await page.request.get(`${BASE_URL}/api/v1/candles/BTCUSDT`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    expect(res.ok()).toBe(true);
    const body = await res.json();
    expect(body.symbol).toBe("BTCUSDT");
    expect(Array.isArray(body.candles)).toBe(true);
  });

  test("candles endpoint rejects unconfigured symbol", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    const res = await page.request.get(`${BASE_URL}/api/v1/candles/XXXUSDT`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    expect(res.status()).toBe(400);
  });

  test("favicon is served", async ({ page }) => {
    const res = await page.request.get(`${BASE_URL}/favicon.ico`);
    expect(res.ok()).toBe(true);
  });

  test("logout clears session and returns to locked state", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    // Connect may resume (RUNNING) or stay paused depending on prior test state
    await expect(page.locator("#run-badge")).toContainText(/RUNNING|PAUSED/);

    await page.locator("#btn-logout").click();
    // Logout clears session; bot state reflects last known (LOCKED or PAUSED)
    await expect(page.locator("#run-badge")).toContainText(/LOCKED|PAUSED/);
    await expect(page.locator("#env-badge")).toContainText(/UNKNOWN|TESTNET/);
    await expect(page.locator("#btn-toggle")).toBeDisabled();
  });

  test("symbol switching updates chart and orderbook", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#conn-dot")).toHaveClass(/connected/);

    const options = await page.locator("#symbol-select option").allTextContents();
    const targetSymbol = options.find((sym) => sym !== "BTCUSDT") || options[0];
    await page.locator("#symbol-select").selectOption(targetSymbol);
    await page.waitForTimeout(800);

    await expect(page.locator("#chart-title")).toContainText(targetSymbol);
    await expect(page.locator("#orderbook-symbol")).toContainText(targetSymbol);
    await expect(page.locator("#kpi-symbol-label")).toContainText(targetSymbol);
  });

  test("WebSocket authenticates and pushes snapshots", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    // Wait for connection dot to show connected
    await expect(page.locator("#conn-dot")).toHaveClass(/connected/);
    await page.waitForTimeout(1500);

    // KPI values should be populated from WS snapshot
    await expect(page.locator("#kpi-updated")).not.toContainText("--");
  });

  test("status banner shows on unauthorized", async ({ page }) => {
    await page.locator("#token-input").fill("wrong-token");
    await page.locator("#btn-connect").click();

    await expect(page.locator("#status-banner")).toContainText("Unauthorized");
  });

  test("TCA panel and Phase 2 endpoints work in WebUI", async ({ page }) => {
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#env-badge")).toContainText("TESTNET");

    // 1. Direct API checks for /api/v1/tca and /api/v1/risk/cusum/reset
    const tcaRes = await page.request.get(`${BASE_URL}/api/v1/tca?limit=100`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    expect(tcaRes.ok()).toBe(true);
    const tcaBody = await tcaRes.json();
    expect(typeof tcaBody.sample_orders).toBe("number");
    expect(typeof tcaBody.maker_fill_rate_pct).toBe("number");
    expect(Array.isArray(tcaBody.by_symbol)).toBe(true);

    const cusumResetRes = await page.request.post(`${BASE_URL}/api/v1/risk/cusum/reset`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    expect(cusumResetRes.ok()).toBe(true);
    const cusumBody = await cusumResetRes.json();
    expect(cusumBody.status).toBe("reset");

    // 2. Switch to Trades & Analytics tab and verify TCA panel renders cleanly
    await page.locator('.tab-nav .tab-btn[data-tab="trades"]').click();
    await expect(page.locator("#tca-analytics-panel")).toBeVisible();
    await expect(page.locator("#tca-sample-meta")).toContainText(/filled order/);
    await page.locator("#btn-refresh-tca").click();
    await expect(page.locator("#tca-total-fees")).toContainText("$");

    // 3. Config Drawer exposes Phase 2 settings including Sl Mode & Kelly Fraction
    await page.locator("#btn-config").click();
    await expect(page.locator("#config-modal")).toBeVisible();
    await expect(page.locator("#config-fields")).toContainText("Sl Mode");
    await expect(page.locator("#config-fields")).toContainText("Kelly Fraction");
    await expect(page.locator("#config-fields")).toContainText("Cusum Enabled");
    await page.locator("#btn-config-close").click();
  });

  test("AI analyst card renders API errors without breaking the page", async ({ page }) => {
    await page.route("**/api/v1/ai/analyze", (route) =>
      route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ detail: "agy CLI is not installed or not on PATH" }) })
    );
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#btn-config")).toBeEnabled();
    await page.locator('.tab-nav .tab-btn[data-tab="system"]').click();
    await page.getByLabel("Focus (optional)").fill("drawdown");
    await page.getByRole("button", { name: "Analyze" }).click();
    await expect(page.locator("#ai-output")).toContainText("agy CLI is not installed");
    await expect(page.getByRole("button", { name: "Analyze" })).toBeEnabled();
  });

  test("AI analyst returns a real agy analysis", async ({ page }) => {
    test.skip(process.env.BOT_E2E_AI !== "1", "set BOT_E2E_AI=1 to call the real agy CLI");
    test.setTimeout(180_000);
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#btn-config")).toBeEnabled();
    await page.locator('.tab-nav .tab-btn[data-tab="system"]').click();
    await page.getByRole("button", { name: "Analyze" }).click();
    await expect(page.locator("#ai-output")).not.toContainText(/Analyzing|No analysis yet|^Error/, { timeout: 150_000 });
    const text = (await page.locator("#ai-output").textContent()) ?? "";
    expect(text.trim().length).toBeGreaterThan(20);
    expect(text).not.toContain(ADMIN_TOKEN);
  });

  test("auth gating, theme contrast, overlay z-index, chart timeframe, and mobile overflow", async ({ page }) => {
    const consoleErrors: string[] = [];
    const pageErrors: string[] = [];
    page.on("console", (msg) => {
      if (msg.type() === "error") consoleErrors.push(msg.text());
    });
    page.on("pageerror", (err) => pageErrors.push(err.message));

    // Pre-auth gating: operator actions remain disabled until connected
    for (const id of [
      "#btn-config",
      "#btn-panic",
      "#btn-screener-refresh",
      "#btn-run-backtest",
      "#btn-run-doctor",
      "#btn-create-backup",
    ]) {
      await expect(page.locator(id)).toBeDisabled();
    }

    // Authenticate and verify post-auth enablement
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#env-badge")).toContainText("TESTNET");
    await expect(page.locator("#btn-config")).toBeEnabled();
    await expect(page.locator("#btn-run-backtest")).toBeEnabled();

    // Light theme toggle preserves contrast and readable surface styles
    await page.locator("#btn-theme-toggle").click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    const themeCheck = await page.evaluate(() => {
      const activeCat = document.querySelector(".cfg-cat-btn.active");
      const bg = getComputedStyle(document.body).backgroundColor;
      const fg = getComputedStyle(document.body).color;
      return { bg, fg, hasRootAttr: document.documentElement.dataset.theme === "light", hasDom: Boolean(activeCat || document.body) };
    });
    expect(themeCheck.hasRootAttr).toBe(true);
    expect(themeCheck.bg).not.toBe(themeCheck.fg);

    // Config Drawer z-index strictly exceeds topbar z-index when opened
    await page.locator("#btn-config").click();
    await expect(page.locator("#config-modal")).toBeVisible();
    const zCheck = await page.evaluate(() => {
      const topbar = document.querySelector(".topbar") as HTMLElement;
      const modal = document.getElementById("config-modal") as HTMLElement;
      return {
        topbarZ: Number(getComputedStyle(topbar).zIndex || 0),
        modalZ: Number(getComputedStyle(modal).zIndex || 0),
      };
    });
    expect(zCheck.modalZ).toBeGreaterThan(zCheck.topbarZ);
    await page.locator("#btn-config-close").click();

    // Chart timeframe toggle preserves interval label across snapshots
    await page.locator('.seg-btn[data-chart-tf="15m"]').click();
    await expect(page.locator("#chart-title")).toContainText("(15m)");

    // Lock session clears auth state and re-disables operator buttons
    await page.locator("#btn-logout").click();
    await expect(page.locator("#btn-config")).toBeDisabled();
    await expect(page.locator("#btn-run-backtest")).toBeDisabled();

    // Mobile viewport: token help tooltip causes zero horizontal overflow
    await page.setViewportSize({ width: 390, height: 844 });
    await page.locator("#btn-token-help").click();
    await expect(page.locator("#token-help-hint")).toBeVisible();
    const overflow = await page.evaluate(() => {
      const hint = document.getElementById("token-help-hint")!.getBoundingClientRect();
      return {
        docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        hintLeft: hint.left,
        hintRight: hint.right,
        viewportW: window.innerWidth,
      };
    });
    expect(overflow.docOverflow).toBeLessThanOrEqual(0);
    expect(overflow.hintLeft).toBeGreaterThanOrEqual(0);
    expect(overflow.hintRight).toBeLessThanOrEqual(overflow.viewportW + 1);

    expect(consoleErrors).toEqual([]);
    expect(pageErrors).toEqual([]);
  });

  test("backtest WFO embargo input and validation gate render and clear cleanly", async ({ page }) => {
    const consoleErrors: string[] = [];
    const pageErrors: string[] = [];
    page.on("console", (msg) => {
      if (msg.type() === "error") consoleErrors.push(msg.text());
    });
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#env-badge")).toContainText("TESTNET");

    await page.locator('.tab-nav .tab-btn[data-tab="backtest"]').click();
    const embargoInput = page.locator("#bt-embargo-bars");
    await expect(embargoInput).toBeVisible();
    await expect(embargoInput).toHaveValue("5");

    await page.locator("#btn-validate-backtest").click();
    const gate = page.locator("#bt-validation-gate");
    await expect(gate).toBeVisible({ timeout: 20_000 });
    await expect(gate).toContainText(/GATE (PASS|FAIL)/);
    await expect(gate).toContainText("Embargo:");
    await expect(gate.locator(".diag-check-badge").first()).toBeVisible();
    await expect(page.locator("#backtest-metrics")).toBeVisible();

    await page.locator("#btn-run-backtest").click();
    await expect(gate).toBeHidden({ timeout: 15_000 });
    await expect(page.locator("#backtest-metrics")).toBeVisible();

    expect(consoleErrors).toEqual([]);
    expect(pageErrors).toEqual([]);
  });
});
