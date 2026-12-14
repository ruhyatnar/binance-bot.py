import { expect, test } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";

const BASE_URL = process.env.BOT_E2E_URL || "http://127.0.0.1:8000";

function readAdminToken(): string {
  if (process.env.BOT_ADMIN_TOKEN) return process.env.BOT_ADMIN_TOKEN;
  const envPath = path.resolve(process.cwd(), ".env");
  if (!fs.existsSync(envPath)) {
    throw new Error("Set BOT_ADMIN_TOKEN in environment or .env to run WebUI E2E tests");
  }
  const raw = fs.readFileSync(envPath, "utf-8");
  const line = raw.split(/\r?\n/).find((l) => l.startsWith("BOT_ADMIN_TOKEN="));
  if (!line) throw new Error("BOT_ADMIN_TOKEN not found in .env");
  return line.slice("BOT_ADMIN_TOKEN=".length).trim().replace(/^['"]|['"]$/g, "");
}

const ADMIN_TOKEN = readAdminToken();

test.describe("WebUI Modular SPA, Smoothness & Live Config E2E", () => {
  test("loads ES modules without console errors and authenticates via delta WS", async ({ page }) => {
    const consoleErrors: string[] = [];
    const pageErrors: string[] = [];
    const failedReqs: string[] = [];

    page.on("console", (msg) => {
      if (msg.type() === "error") consoleErrors.push(msg.text());
    });
    page.on("pageerror", (err) => pageErrors.push(String(err)));
    page.on("requestfailed", (req) => failedReqs.push(`${req.url()} (${req.failure()?.errorText})`));

    await page.goto(BASE_URL);
    await expect(page.locator("#auth-form")).toBeVisible();

    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    await expect(page.locator("#conn-dot")).toHaveClass(/connected/);
    await expect(page.locator("#kpi-updated")).not.toContainText("--");
    await expect(page.locator("#operator-auth-bar")).toHaveClass(/is-authenticated/);
    await expect(page.locator("#exposure-horizon")).toBeVisible();
    await expect(page.locator("#dd-rail-fill")).toBeVisible();

    // Dual-theme instant toggle without errors or CSP violations
    expect(await page.evaluate(() => document.documentElement.dataset.theme)).toBe("dark");
    await page.locator("#btn-theme-toggle").click();
    expect(await page.evaluate(() => document.documentElement.dataset.theme)).toBe("light");
    expect(await page.evaluate(() => localStorage.getItem("bb_theme"))).toBe("light");
    await page.locator("#btn-theme-toggle").click();
    expect(await page.evaluate(() => document.documentElement.dataset.theme)).toBe("dark");

    // WS RTT ping/pong & latency threshold popover
    await page.waitForTimeout(400);
    await expect(page.locator("#ws-rtt-label")).toContainText(/ms/);
    await page.locator("#btn-ws-telemetry").click();
    await expect(page.locator("#ws-latency-popover")).toBeVisible();
    await page.locator('#ws-latency-popover [data-ws-preset="strict"]').click();
    await expect(page.locator("#ws-latency-popover")).toBeHidden();

    // Phase 2 Bento situational cards, Chart overlays, 5-cell indicator strip, Signal Gate cards & Execution Tape
    await expect(page.locator("#bento-situational-row")).toBeVisible();
    await expect(page.locator("#widget-perf-card")).toBeVisible();
    await expect(page.locator("#widget-portfolio-card")).toBeVisible();
    await expect(page.locator("#widget-heatmap-card .heatmap-tile").first()).toBeVisible();

    await expect(page.locator("#chart-indicator-strip")).toBeVisible();
    const volToggle = page.locator('[data-chart-overlay="vol"]');
    await expect(volToggle).toHaveClass(/active/);
    await volToggle.click();
    await expect(volToggle).not.toHaveClass(/active/);
    await volToggle.click();
    await expect(volToggle).toHaveClass(/active/);

    await expect(page.locator("#signal-diagnostics-cards")).toBeVisible();
    await page.locator("#btn-diag-view-table").click();
    await expect(page.locator("#signal-diagnostics-table-wrap")).toBeVisible();
    await page.locator("#btn-diag-view-cards").click();
    await expect(page.locator("#signal-diagnostics-cards")).toBeVisible();

    await expect(page.locator("#execution-tape-panel")).toBeVisible();
    await page.locator('#execution-tape-panel [data-tape-filter="blocks"]').click();
    await page.locator('#execution-tape-panel [data-tape-filter="all"]').click();

    await page.getByRole("button", { name: "Trades & Audit" }).click();
    await expect(page.locator("#trades-analytics-panel")).toBeVisible();
    await expect(page.locator("#an-sharpe")).toBeVisible();
    await page.getByRole("button", { name: "Live Terminal" }).click();

    expect(consoleErrors).toEqual([]);
    expect(pageErrors).toEqual([]);
    expect(failedReqs).toEqual([]);
  });

  test("orderbook uses zero-allocation pooled DOM rows during live WS updates", async ({ page }) => {
    await page.goto(BASE_URL);
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#conn-dot")).toHaveClass(/connected/);
    await expect(page.locator("#orderbook-bids .ob-row").first()).toBeVisible();

    const childMutations = await page.evaluate(async () => {
      const asks = document.getElementById("orderbook-asks");
      const bids = document.getElementById("orderbook-bids");
      if (!asks || !bids) return -1;
      let count = 0;
      const obs = new MutationObserver((records) => {
        for (const rec of records) {
          if (rec.type === "childList") count += 1;
        }
      });
      obs.observe(asks, { childList: true });
      obs.observe(bids, { childList: true });
      await new Promise((r) => setTimeout(r, 1500));
      obs.disconnect();
      return count;
    });

    expect(childMutations).toBe(0);
  });

  test("System Resources card displays live telemetry and delta WS mode", async ({ page }) => {
    await page.goto(BASE_URL);
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#conn-dot")).toHaveClass(/connected/);

    await page.locator('.tab-btn[data-tab="system"]').click();
    await expect(page.locator("#sys-rss")).toContainText(/MB/);
    await expect(page.locator("#sys-loop")).toContainText(/orjson|stdjson/);
    await expect(page.locator("#sys-ws")).toContainText(/delta/);
  });

  test("Slide-over Config Drawer supports search, dirty-only PATCH, and restores clean state", async ({ page }) => {
    await page.goto(BASE_URL);
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#conn-dot")).toHaveClass(/connected/);

    await page.locator("#btn-config").click();
    await expect(page.locator("#config-modal")).toBeVisible();
    await expect(page.locator("#config-dirty-badge")).toContainText("No changes");
    await expect(page.locator('#config-fields .config-category[data-group="other"]')).toHaveCount(0);
    await expect(
      page.locator('#config-fields input[data-section="risk"][data-key="trailing_rsi_exhaustion_threshold"]')
    ).toBeVisible();

    // Search filter isolates Take Profit Pct
    await page.locator("#config-search").fill("take profit");
    const tpInput = page.locator('#config-fields input[data-section="risk"][data-key="take_profit_pct"]');
    await expect(tpInput).toBeVisible();
    await expect(
      page.locator('#config-fields input[data-section="strategy"][data-key="gain_threshold_pct"]')
    ).toBeHidden();

    const originalVal = await tpInput.inputValue();
    const nextVal = String(Number(originalVal) + 0.5);

    const patchBodies: Array<Record<string, unknown>> = [];
    page.on("request", (req) => {
      if (req.url().endsWith("/api/v1/config") && req.method() === "PATCH") {
        const body = req.postDataJSON();
        if (body) patchBodies.push(body);
      }
    });

    await tpInput.fill(nextVal);
    await expect(page.locator("#config-dirty-badge")).toContainText("1 modified");
    await page.locator("#btn-config-save").click();
    await expect(page.locator("#config-status")).toContainText("Saved and applied live");
    await expect(page.locator("#config-dirty-badge")).toContainText("No changes");

    // Dirty-only PATCH sends only the modified field
    expect(patchBodies.length).toBeGreaterThanOrEqual(1);
    expect(patchBodies[0]).toEqual({ risk: { take_profit_pct: Number(nextVal) } });

    // Restore original value cleanly
    await tpInput.fill(originalVal);
    await page.locator("#btn-config-save").click();
    await expect(page.locator("#config-status")).toContainText("Saved and applied live");

    await page.locator("#btn-config-close").click();
    await expect(page.locator("#config-modal")).toBeHidden();
  });

  test("Circuit Breaker banner & Risk Guards render live state and open Circuit Settings", async ({ page }) => {
    await page.goto(BASE_URL);
    await page.getByLabel("Admin token").fill(ADMIN_TOKEN);
    await page.getByRole("button", { name: "Connect" }).click();
    await expect(page.locator("#conn-dot")).toHaveClass(/connected/);

    await expect(page.locator("#rg-daily-loss")).not.toHaveText("--");
    await expect(page.locator("#rg-rolling-dd")).not.toHaveText("--");

    const statusRes = await page.request.get(`${BASE_URL}/api/v1/status`, {
      headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
    });
    expect(statusRes.ok()).toBe(true);
    const statusJson = await statusRes.json();
    const guards = statusJson.risk_guards || {};

    const cbBanner = page.locator("#circuit-breaker-banner");
    if (guards.circuit_breaker_active) {
      await expect(cbBanner).toBeVisible();
      await expect(cbBanner).toContainText(String(guards.active_breakers[0].label));

      // Persistent across tab switches
      await page.getByRole("button", { name: "System & Diagnostics" }).click();
      await expect(cbBanner).toBeVisible();

      // Clicking "Circuit Settings" opens Config Drawer pre-filtered to Circuit
      await page.getByRole("button", { name: "Circuit Settings" }).click();
      await expect(page.getByRole("dialog", { name: "Live Config Editor" })).toBeVisible();
      await expect(page.locator('#config-filter-tabs .cfg-cat-btn[data-group="circuit"]')).toHaveClass(/active/);
      await expect(page.locator('#config-fields input[data-section="risk"][data-key="daily_max_loss_usdt"]')).toBeVisible();
      await expect(page.locator('#config-fields input[data-section="risk"][data-key="take_profit_pct"]')).toBeHidden();
      await page.getByRole("button", { name: "Close" }).click();
    } else {
      await expect(cbBanner).toBeHidden();
    }
  });

  test("Circuit Breaker banner activates & clears dynamically via WebSocket delta", async ({ page }) => {
    const baseSnapshot = {
      is_running: true,
      testnet: true,
      paper_trading: false,
      armed_for_live_orders: true,
      has_credentials: true,
      setup_required: false,
      trading_mode: "LIVE_ARMED",
      symbols: ["BTCUSDT", "SOLUSDT"],
      daily_pnl: -0.25,
      balance_usdt: 20.0,
      asset_balances: { USDT: 20.0 },
      positions: [],
      open_orders: [],
      depth_by_symbol: {},
      latest_candles: {},
      signal_diagnostics: {},
      screener: { enabled: false, candidates: [] },
      logs: [],
      log_seq: 0,
      config_version: 1,
      timestamp: Date.now() / 1000,
      risk_guards: {
        loss_streak: 0,
        max_loss_streak: 3,
        loss_streak_paused: false,
        loss_streak_pause_remaining_s: 0,
        daily_entries: 1,
        max_trades_per_day: 10,
        max_trades_reached: false,
        daily_pnl: -0.25,
        daily_max_loss_usdt: 1.0,
        daily_loss_breaker_active: false,
        rolling_drawdown_usdt: 0.25,
        rolling_drawdown_limit_usdt: 2.0,
        rolling_drawdown_active: false,
        pair_quarantined: [],
        active_cooldowns: {},
        btc_crash_active: false,
        in_utc_session: true,
        circuit_breaker_active: false,
        active_breakers: [],
      },
    };

    let wsServer: import("@playwright/test").WebSocketRoute | null = null;
    let wsAuthed = false;
    await page.route("**/api/v1/status", (route) =>
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(baseSnapshot) })
    );
    await page.route("**/api/v1/metrics", (route) =>
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ win_rate_pct: 50, profit_factor: 1.2, net_pnl: 0, max_drawdown: 0 }) })
    );
    await page.route("**/api/v1/trades**", (route) =>
      route.fulfill({ status: 200, contentType: "application/json", body: "[]" })
    );
    await page.route("**/api/v1/candles/**", (route) =>
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ candles: [] }) })
    );
    await page.routeWebSocket("/ws/stream", (ws) => {
      wsServer = ws;
      ws.onMessage((raw) => {
        try {
          const msg = JSON.parse(String(raw));
          if (msg.type === "auth") {
            ws.send(JSON.stringify({ ...baseSnapshot, frame: "full" }));
            wsAuthed = true;
          }
        } catch {
          // ignore
        }
      });
    });

    await page.goto(BASE_URL);
    await page.getByLabel("Admin token").fill(ADMIN_TOKEN);
    await page.getByRole("button", { name: "Connect" }).click();

    const cbBanner = page.locator("#circuit-breaker-banner");
    await expect(page.locator("#conn-dot")).toHaveClass(/connected/);
    await expect.poll(() => wsAuthed).toBe(true);
    await expect(page.locator("#rg-daily-loss")).toContainText("-$0.25 / -$1.00");
    await expect(cbBanner).toBeHidden();

    // Emit WS delta triggering Daily Loss Circuit Breaker
    expect(wsServer).not.toBeNull();
    wsServer!.send(
      JSON.stringify({
        frame: "delta",
        daily_pnl: -1.35,
        risk_guards: {
          ...baseSnapshot.risk_guards,
          daily_pnl: -1.35,
          daily_loss_breaker_active: true,
          circuit_breaker_active: true,
          active_breakers: [
            {
              code: "daily_loss_circuit_breaker",
              label: "Daily Loss Circuit Breaker",
              severity: "critical",
              detail: "Daily PnL -$1.35 <= limit -$1.00",
              reset_hint: "Resets at 00:00 UTC or raise daily_max_loss_usdt",
            },
          ],
        },
      })
    );

    await expect(cbBanner).toBeVisible();
    await expect(cbBanner).toHaveClass(/cb-critical/);
    await expect(cbBanner).toContainText("Daily Loss Circuit Breaker");
    await expect(cbBanner).toContainText("-$1.35 <= limit -$1.00");
    await expect(page.locator("#rg-daily-loss")).toHaveClass(/rg-block/);
    await expect(page.locator("#toast-stack")).toContainText("Daily Loss Circuit Breaker");

    // Emit WS delta clearing breaker
    wsServer!.send(
      JSON.stringify({
        frame: "delta",
        daily_pnl: 0.0,
        risk_guards: baseSnapshot.risk_guards,
      })
    );
    await expect(cbBanner).toBeHidden();
    await expect(page.locator("#rg-daily-loss")).toHaveClass(/rg-ok/);
  });

  test("System tab Phase 4 panels: Readiness Scorecard, Hardening, Backups & Pair Locks", async ({ page }) => {
    await page.goto(BASE_URL);
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#conn-dot")).toHaveClass(/connected/);

    await page.locator('.tab-btn[data-tab="system"]').click();

    await expect(page.locator("#system-readiness-panel")).toBeVisible();
    await expect(page.locator("#readiness-score-badge")).toContainText(/\/\s*100/);
    await expect(page.locator("#readiness-status-badge")).toContainText(/READY|CAUTION|BLOCKED/);
    await expect(page.locator("#readiness-checks-grid .readiness-card")).toHaveCount(8);

    // Go-Live Checklist interactive toggle + cleanup
    const firstCheck = page.locator('#golive-checklist input[type="checkbox"]').first();
    await firstCheck.check();
    await expect(page.locator("#golive-checklist-count")).toContainText("1/7 verified");
    await firstCheck.uncheck();
    await expect(page.locator("#golive-checklist-count")).toContainText("0/7 verified");

    // Hardening telemetry
    await expect(page.locator("#system-hardening-panel")).toBeVisible();
    await expect(page.locator("#hardening-weight-label")).toContainText(/\/\s*1200/);
    await expect(page.locator("#hardening-orders-label")).toContainText("Orders 10s/1m:");

    // SQLite WAL + Online Backup
    await expect(page.locator("#system-backup-panel")).toBeVisible();
    await expect(page.locator("#sys-db-size")).toContainText(/MB/);
    await expect(page.locator("#sys-db-latency")).toContainText(/ms avg/);
    await page.locator("#btn-create-backup").click();
    await expect(page.locator("#backups-list .ops-list-row").first()).toBeVisible();

    // Pair Locks Create + Unlock
    await page.locator("#lock-symbol-input").fill("DOGEUSDT");
    await page.locator("#lock-minutes-input").fill("15");
    await page.locator("#lock-reason-input").fill("e2e_test");
    await page.locator("#btn-add-pair-lock").click();
    await expect(page.locator("#pair-locks-list")).toContainText("DOGEUSDT");
    const dogeRow = page.locator("#pair-locks-list .ops-list-row", { hasText: "DOGEUSDT" });
    await dogeRow.getByRole("button", { name: "Unlock" }).click();
    await expect(page.locator("#pair-locks-list")).not.toContainText("DOGEUSDT");
  });

  test("Backtest tab compares 3 strategy presets interactively", async ({ page }) => {
    await page.goto(BASE_URL);
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#conn-dot")).toHaveClass(/connected/);

    await page.locator('.tab-btn[data-tab="backtest"]').click();
    await expect(page.locator("#bt-compare-panel")).toBeHidden();
    await page.locator("#bt-limit").fill("100");
    await page.locator("#btn-compare-presets").click();

    await expect(page.locator("#bt-compare-panel")).toBeVisible({ timeout: 20000 });
    await expect(page.locator("#bt-compare-body tr")).toHaveCount(3);
  });

  test("Backtest tab exposes fee/slippage/LIMIT/cache inputs and runs WFO + Monte Carlo validation", async ({
    page,
  }) => {
    await page.goto(BASE_URL);
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#conn-dot")).toHaveClass(/connected/);

    await page.locator('.tab-btn[data-tab="backtest"]').click();
    await expect(page.locator("#bt-fee-pct")).toBeVisible();
    await expect(page.locator("#bt-slippage-bps")).toBeVisible();
    await expect(page.locator("#bt-simulate-limit")).toBeVisible();
    await expect(page.locator("#bt-use-cache")).toBeVisible();

    await page.locator("#bt-limit").fill("200");
    await page.locator("#bt-fee-pct").fill("0.1");
    await page.locator("#bt-slippage-bps").fill("5");
    await page.locator("#bt-simulate-limit").check();

    await page.locator("#btn-run-backtest").click();
    await expect(page.locator("#backtest-metrics")).toContainText("Sharpe", { timeout: 20000 });
    await expect(page.locator("#backtest-metrics")).toContainText("Sortino");
    await expect(page.locator("#backtest-metrics")).toContainText("Max DD %");

    await page.locator("#btn-validate-backtest").click();
    await expect(page.locator("#backtest-metrics")).toContainText("WFE", { timeout: 20000 });
    await expect(page.locator("#backtest-metrics")).toContainText("DSR Prob");
    await expect(page.locator("#backtest-metrics")).toContainText("MC 95% DD");
    await expect(page.locator("#backtest-metrics")).toContainText("Plateau %");
  });
});
