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

function makeBaseSnapshot(overrides: Record<string, unknown> = {}) {
  return {
    is_running: true,
    testnet: true,
    paper_trading: true,
    armed_for_live_orders: false,
    has_credentials: true,
    setup_required: false,
    trading_mode: "PAPER",
    symbols: ["BTCUSDT", "SOLUSDT"],
    daily_pnl: 0.0,
    balance_usdt: 1000.0,
    asset_balances: { USDT: 1000.0, BTC: 0.5 },
    positions: [],
    open_orders: [],
    depth_by_symbol: {
      BTCUSDT: {
        best_bid: 50000.0,
        best_ask: 50010.0,
        mid_price: 50005.0,
        spread_pct: 0.02,
        bids: [["50000", "1.0"]],
        asks: [["50010", "1.0"]],
      },
      SOLUSDT: {
        best_bid: 150.0,
        best_ask: 150.1,
        mid_price: 150.05,
        spread_pct: 0.06,
        bids: [["150.0", "5.0"]],
        asks: [["150.1", "5.0"]],
      },
    },
    latest_candles: {},
    signal_diagnostics: {
      BTCUSDT: {
        symbol: "BTCUSDT",
        reason: "gain_below_threshold",
        feed_status: "stale",
        gain_pct: 0.1,
        volume_ratio: 1.1,
        spread_pct: 0.02,
        checks: [{ label: "gain", ok: false, detail: "0.1% < 2.5%" }],
      },
    },
    screener: { enabled: false, mode: "STATIC", scan_interval_minutes: 15, candidates: [] },
    logs: [],
    log_seq: 0,
    config_version: 1,
    timestamp: Date.now() / 1000,
    risk_guards: {
      loss_streak: 0,
      max_loss_streak: 3,
      loss_streak_paused: false,
      daily_entries: 0,
      max_trades_per_day: 10,
      daily_pnl: 0.0,
      daily_max_loss_usdt: 50.0,
      daily_loss_breaker_active: false,
      rolling_drawdown_usdt: 0.0,
      rolling_drawdown_limit_usdt: 0.0,
      pair_quarantined: [],
      active_cooldowns: {},
      btc_crash_active: false,
      in_utc_session: true,
      circuit_breaker_active: false,
      active_breakers: [],
    },
    ...overrides,
  };
}

async function mockCoreRoutes(page: import("@playwright/test").Page, snapshot: Record<string, unknown>) {
  await page.route("**/api/v1/status", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(snapshot) })
  );
  await page.route("**/api/v1/metrics", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ total_trades: 0, win_rate_pct: 0, profit_factor: 0, net_pnl: 0, max_drawdown: 0, equity_curve: [] }),
    })
  );
  await page.route("**/api/v1/trades**", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: "[]" })
  );
  await page.route("**/api/v1/audit-orders**", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ orders: [] }) })
  );
  await page.route("**/api/v1/tca**", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ sample_orders: 0, maker_fill_rate_pct: 0, by_symbol: [], by_order_type: [] }) })
  );
  await page.route("**/api/v1/system/readiness", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "READY", score: 100, checks: [] }) })
  );
  await page.route("**/api/v1/system/hardening", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ weight: { used_weight_1m: 0, max_weight_1m: 1200, weight_pct: 0 }, orders: { order_count_10s: 0, order_count_1m: 0 }, filters: [], storage_health: { status: "ok", total_mb: 0.1, avg_write_ms: 0.1 } }) })
  );
  await page.route("**/api/v1/system/backups", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ backups: [] }) })
  );
  await page.route("**/api/v1/risk/locks", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ locks: [] }) })
  );
  await page.route("**/api/v1/candles/**", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        candles: [
          { time: 1700000000, open: 50000, high: 50100, low: 49900, close: 50050, volume: 10 },
          { time: 1700000060, open: 50050, high: 50200, low: 50000, close: 50150, volume: 12 },
        ],
      }),
    })
  );
}

test.describe("WebUI Wave 1 Regressions E2E", () => {
  test("F1/F11: armed 2-click Confirm buttons survive live WS DOM rebuilds and restore label on close error", async ({
    page,
  }) => {
    const pos = {
      id: 42,
      symbol: "BTCUSDT",
      entry_price: 50000.0,
      quantity: 0.1,
      high_water_mark: 50100.0,
      stop_loss_price: 49500.0,
      take_profit_price: 51500.0,
      status: "OPEN",
      entry_fee_usdt: 0.0,
    };
    const ord = {
      orderId: 901,
      symbol: "BTCUSDT",
      side: "SELL",
      type: "STOP_LOSS_LIMIT",
      price: "49400.0",
      origQty: "0.1",
      executedQty: "0.0",
      status: "NEW",
    };
    const snap = makeBaseSnapshot({ positions: [pos], open_orders: [ord] });
    await mockCoreRoutes(page, snap);
    await page.route("**/api/v1/positions/42/close", (route) =>
      route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "Exchange timeout" }) })
    );

    let wsServer: import("@playwright/test").WebSocketRoute | null = null;
    await page.routeWebSocket("/ws/stream", (ws) => {
      wsServer = ws;
      ws.onMessage((raw) => {
        const msg = JSON.parse(String(raw));
        if (msg.type === "auth") {
          ws.send(JSON.stringify({ ...snap, frame: "full" }));
        }
      });
    });

    await page.goto(BASE_URL);
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#conn-dot")).toHaveClass(/connected/);

    // Arm row Close, inline drawer Market Close, and Open Order Cancel (use structural locators so text change doesn't break matching)
    const rowCloseBtn = page.locator("#positions-body tr.pos-row .action-group button.btn-panic").first();
    await expect(rowCloseBtn).toHaveText("Close");
    await rowCloseBtn.click();
    await expect(rowCloseBtn).toHaveText("Confirm?");

    await page.locator("#positions-body tr.pos-row td").first().click();
    const drawerCloseBtn = page.locator("#positions-body tr.pos-inline-drawer button.btn-panic");
    await expect(drawerCloseBtn).toHaveText("Market Close");
    await drawerCloseBtn.click();
    await expect(drawerCloseBtn).toHaveText("Confirm Close?");

    const orderCancelBtn = page.locator("#orders-body button.btn-panic").first();
    await expect(orderCancelBtn).toHaveText("Cancel");
    await orderCancelBtn.click();
    await expect(orderCancelBtn).toHaveText("Confirm?");

    // Push WS deltas changing positions & open_orders (forces full replaceChildren DOM rebuild)
    for (let i = 1; i <= 3; i++) {
      wsServer!.send(
        JSON.stringify({
          frame: "delta",
          positions: [{ ...pos, high_water_mark: 50100.0 + i * 25 }],
          open_orders: [{ ...ord, executedQty: `0.0${i}` }],
        })
      );
      await page.waitForTimeout(100);
    }

    await expect(rowCloseBtn).toHaveText("Confirm?");
    await expect(drawerCloseBtn).toHaveText("Confirm Close?");
    await expect(orderCancelBtn).toHaveText("Confirm?");

    // Confirming Market Close when backend slows/errors preserves "Closing..." across WS delta, then restores "Market Close"
    let resolveSlowClose: (() => void) | null = null;
    await page.unroute("**/api/v1/positions/42/close");
    await page.route("**/api/v1/positions/42/close", async (route) => {
      await new Promise<void>((r) => {
        resolveSlowClose = r;
      });
      await route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "Exchange timeout" }) });
    });
    await drawerCloseBtn.click();
    await expect(drawerCloseBtn).toHaveText("Closing...");
    await expect(drawerCloseBtn).toBeDisabled();
    wsServer!.send(
      JSON.stringify({
        frame: "delta",
        positions: [{ ...pos, high_water_mark: 50250.0 }],
      })
    );
    await page.waitForTimeout(100);
    await expect(drawerCloseBtn).toHaveText("Closing...");
    await expect(drawerCloseBtn).toBeDisabled();
    resolveSlowClose!();
    await expect(page.locator("#status-banner")).toContainText("Failed to close position");
    await expect(drawerCloseBtn).toHaveText("Market Close");
    await expect(drawerCloseBtn).toBeEnabled();

    // #stops-modal focus restore returns focus to the triggering Edit SL/TP button
    const editSlBtn = page.locator("#positions-body tr.pos-row button", { hasText: "Edit SL/TP" }).first();
    await editSlBtn.focus();
    await editSlBtn.click();
    await expect(page.locator("#stops-modal")).toBeVisible();
    await expect(page.locator("#stops-sl-input")).toBeFocused();
    await page.locator("#btn-stops-cancel").click();
    await expect(page.locator("#stops-modal")).toBeHidden();
    await expect(editSlBtn).toBeFocused();
  });

  test("F2/F20: symbol switch clears stale chart series and failed timeframe rolls back", async ({ page }) => {
    const snap = makeBaseSnapshot();
    await mockCoreRoutes(page, snap);
    await page.unroute("**/api/v1/candles/**");
    await page.route("**/api/v1/candles/**", (route) => {
      const url = route.request().url();
      if (url.includes("SOLUSDT") || url.includes("interval=30m")) {
        return route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "upstream error" }) });
      }
      return route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          candles: Array.from({ length: 20 }, (_, i) => ({
            time: 1700000000 + i * 60,
            open: 50000 + i * 10,
            high: 50050 + i * 10,
            low: 49950 + i * 10,
            close: 50020 + i * 10,
            volume: 15,
          })),
        }),
      });
    });

    await page.routeWebSocket("/ws/stream", (ws) => {
      ws.onMessage((raw) => {
        const msg = JSON.parse(String(raw));
        if (msg.type === "auth") ws.send(JSON.stringify({ ...snap, frame: "full" }));
      });
    });

    await page.goto(BASE_URL);
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#conn-dot")).toHaveClass(/connected/);

    // Verify expanded chart timeframe buttons exist (3m, 30m, 4h) and BTCUSDT RSI populated
    await expect(page.locator('.seg-btn[data-chart-tf="3m"]')).toBeVisible();
    await expect(page.locator('.seg-btn[data-chart-tf="30m"]')).toBeVisible();
    await expect(page.locator('.seg-btn[data-chart-tf="4h"]')).toBeVisible();
    await expect(page.locator("#ind-rsi")).not.toHaveText("--");

    // Failed 30m timeframe request rolls back active timeframe button
    await page.locator('.seg-btn[data-chart-tf="30m"]').click();
    await expect(page.locator("#chart-meta")).toContainText("Candle load failed: upstream error");
    await expect(page.locator('.seg-btn[data-chart-tf="30m"]')).not.toHaveClass(/active/);

    // Switching to SOLUSDT clears stale BTCUSDT indicators immediately even when SOLUSDT fetch fails
    await page.locator("#symbol-select").selectOption("SOLUSDT");
    await expect(page.locator("#chart-title")).toContainText("SOLUSDT");
    await expect(page.locator("#ind-rsi")).toHaveText("--");
    await expect(page.locator("#chart-meta")).toContainText("Candle load failed: upstream error");
  });

  test("F6: HTTP 429 and WS close 1013 preserve admin token without unauthorized wipe", async ({ page }) => {
    const snap = makeBaseSnapshot();
    await mockCoreRoutes(page, snap);
    await page.unroute("**/api/v1/status");
    await page.route("**/api/v1/status", (route) =>
      route.fulfill({
        status: 429,
        headers: { "Retry-After": "5" },
        contentType: "application/json",
        body: JSON.stringify({ detail: "Too many failed authentication attempts" }),
      })
    );

    await page.goto(BASE_URL);
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();

    await expect(page.locator("#status-banner")).toContainText("Rate limited (HTTP 429)");
    await expect(page.locator("#token-input")).toHaveValue(ADMIN_TOKEN);

    // Now status succeeds, but WS closes immediately with 1013 (rate limited)
    await page.unroute("**/api/v1/status");
    await page.route("**/api/v1/status", (route) =>
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(snap) })
    );
    await page.routeWebSocket("/ws/stream", (ws) => {
      ws.close({ code: 1013, reason: "Rate limited" });
    });

    await page.locator("#btn-connect").click();
    await expect(page.locator("#status-banner")).toContainText("WebSocket rate limited (code 1013)");
    await expect(page.locator("#btn-config")).toBeEnabled();
    await expect(page.locator("#token-input")).toHaveValue(ADMIN_TOKEN);
  });

  test("F4/F5: Setup Wizard preserves saved credentials, selects testnet_live, locks Escape during restart, and polls boot_id", async ({
    page,
  }) => {
    const snap = makeBaseSnapshot();
    await mockCoreRoutes(page, snap);
    let healthCalls = 0;
    await page.route("**/api/v1/health", (route) => {
      healthCalls += 1;
      const bootId = healthCalls >= 3 ? "boot-new-222" : "boot-old-111";
      return route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ status: "ok", boot_id: bootId, testnet: true, paper_trading: false, trading_mode: "LIVE_DISARMED" }),
      });
    });
    await page.route("**/api/v1/setup/status", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          setup_required: false,
          mode: "testnet_live",
          auth_method: "hmac",
          has_api_key: true,
          has_api_secret: true,
          api_key_preview: "REAL...5678",
          has_telegram: false,
          has_discord: false,
          symbols: ["BTCUSDT"],
        }),
      })
    );

    let capturedTestPayload: Record<string, unknown> | null = null;
    await page.route("**/api/v1/setup/test-connection", async (route) => {
      capturedTestPayload = route.request().postDataJSON();
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ ok: true, message: "Testnet OK (1000 USDT)" }),
      });
    });

    let capturedPayload: Record<string, unknown> | null = null;
    await page.route("**/api/v1/setup/complete", async (route) => {
      capturedPayload = route.request().postDataJSON();
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ status: "saved", restarting: true, boot_id: "boot-old-111", mode: "testnet_live" }),
      });
    });

    await page.routeWebSocket("/ws/stream", (ws) => {
      ws.onMessage((raw) => {
        const msg = JSON.parse(String(raw));
        if (msg.type === "auth") ws.send(JSON.stringify({ ...snap, frame: "full" }));
      });
    });

    await page.goto(BASE_URL);
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#conn-dot")).toHaveClass(/connected/);

    await page.locator('.tab-btn[data-tab="system"]').click();
    await page.locator("#btn-system-setup").click();
    await expect(page.locator("#setup-modal")).toBeVisible();
    await expect(page.locator('input[name="setup-mode"][value="testnet_live"]')).toBeChecked();
    await expect(page.locator("#setup-api-key")).toHaveAttribute("placeholder", "REAL...5678");
    await expect(page.locator("#setup-api-secret")).toHaveAttribute("placeholder", "Configured (leave blank to keep)");

    // Test Connection with blank saved credentials omits empty fields and renders OK
    await page.locator("#btn-setup-test").click();
    await expect(page.locator("#setup-test-result")).toContainText("Connected (Testnet OK (1000 USDT))");
    expect(capturedTestPayload).not.toBeNull();
    expect("api_key" in capturedTestPayload!).toBe(false);
    expect("api_secret" in capturedTestPayload!).toBe(false);

    // Submit with blank key/secret -> omitted from payload; Escape cannot close modal during restart overlay
    await page.locator("#btn-setup-save").click();
    await expect(page.locator("#setup-restart-overlay")).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.locator("#setup-modal")).toBeVisible();

    await expect(page.locator("#setup-modal")).toBeHidden({ timeout: 10000 });
    await expect(page.locator("#status-banner")).toContainText("Setup saved and bot restarted.");
    expect(capturedPayload).not.toBeNull();
    expect(capturedPayload!.mode).toBe("testnet_live");
    expect("api_key" in capturedPayload!).toBe(false);
    expect("api_secret" in capturedPayload!).toBe(false);
  });

  test("F7/F8/F19: light-theme WCAG contrast, container paddings, and mobile nav drawer inert toggling", async ({
    page,
  }) => {
    const snap = makeBaseSnapshot({
      risk_guards: {
        ...makeBaseSnapshot().risk_guards,
        circuit_breaker_active: true,
        active_breakers: [{ code: "loss_streak", label: "Loss Streak", severity: "warning", detail: "2 losses" }],
      },
    });
    await mockCoreRoutes(page, snap);
    await page.routeWebSocket("/ws/stream", (ws) => {
      ws.onMessage((raw) => {
        const msg = JSON.parse(String(raw));
        if (msg.type === "auth") ws.send(JSON.stringify({ ...snap, frame: "full" }));
      });
    });

    await page.goto(BASE_URL);
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#conn-dot")).toHaveClass(/connected/);

    await page.locator("#btn-theme-toggle").click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");

    const metrics = await page.evaluate(() => {
      const parseRgb = (str: string) => {
        const m = str.match(/\d+(\.\d+)?/g);
        return m ? m.slice(0, 3).map(Number) : [0, 0, 0];
      };
      const lum = (rgb: number[]) => {
        const a = rgb.map((v) => {
          const s = v / 255;
          return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
        });
        return 0.2126 * a[0] + 0.7152 * a[1] + 0.0722 * a[2];
      };
      const contrast = (fg: string, bg: string) => {
        const l1 = lum(parseRgb(fg));
        const l2 = lum(parseRgb(bg));
        return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
      };

      const staleEl = document.querySelector(".diag-feed-stale") as HTMLElement;
      const staleCard = staleEl.closest(".diag-gate-card") as HTMLElement;
      const pillEl = document.getElementById("cb-banner-pill") as HTMLElement;
      const btForm = document.querySelector(".backtest-form") as HTMLElement;
      return {
        staleContrast: contrast(getComputedStyle(staleEl).color, getComputedStyle(staleCard).backgroundColor),
        pillContrast: contrast(getComputedStyle(pillEl).color, getComputedStyle(pillEl).backgroundColor),
        btPadLeft: parseFloat(getComputedStyle(btForm).paddingLeft),
      };
    });
    expect(metrics.staleContrast).toBeGreaterThanOrEqual(4.5);
    expect(metrics.pillContrast).toBeGreaterThanOrEqual(4.5);
    expect(metrics.btPadLeft).toBeGreaterThan(0);

    // Mobile nav drawer starts inert/hidden and opens/closes cleanly
    await page.setViewportSize({ width: 390, height: 844 });
    const navRail = page.locator("#nav-rail");
    await expect(navRail).toHaveCSS("visibility", "hidden");
    const navCheckClosed = await page.evaluate(() => {
      const rail = document.getElementById("nav-rail") as HTMLElement;
      return { inert: rail.inert, ariaHidden: rail.getAttribute("aria-hidden") };
    });
    expect(navCheckClosed.inert).toBe(true);
    expect(navCheckClosed.ariaHidden).toBe("true");

    await page.locator("#btn-mobile-nav").click();
    await expect(navRail).toHaveClass(/is-open/);
    await expect(navRail).toHaveCSS("visibility", "visible");
    const navCheckOpen = await page.evaluate(() => {
      const rail = document.getElementById("nav-rail") as HTMLElement;
      return { inert: rail.inert, ariaHidden: rail.getAttribute("aria-hidden") };
    });
    expect(navCheckOpen.inert).toBe(false);
    expect(navCheckOpen.ariaHidden).toBe("false");

    await page.locator('#nav-rail .tab-btn[data-tab="backtest"]').click();
    await expect(page.locator("#tab-backtest")).toHaveClass(/active/);
    await expect(navRail).not.toHaveClass(/is-open/);
  });

  test("F10/F28/F30: orderbook 10 rows, backtest infinity/limit-max sync, and AI form seq guard", async ({ page }) => {
    const snap = makeBaseSnapshot();
    await mockCoreRoutes(page, snap);
    await page.route("**/api/v1/backtest/run", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          symbol: "BTCUSDT",
          interval: "1m",
          candles: 100,
          result: { total_trades: 2, wins: 2, losses: 0, win_rate_pct: 100, net_pnl: 15.0, profit_factor: null, trades: [] },
        }),
      })
    );

    let aiCall = 0;
    await page.route("**/api/v1/ai/analyze", async (route) => {
      aiCall += 1;
      const idx = aiCall;
      if (idx === 1) {
        await new Promise((r) => setTimeout(r, 300));
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ analysis: "STALE_FIRST" }) });
      }
      return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ analysis: "LATEST_SECOND" }) });
    });

    await page.routeWebSocket("/ws/stream", (ws) => {
      ws.onMessage((raw) => {
        const msg = JSON.parse(String(raw));
        if (msg.type === "auth") ws.send(JSON.stringify({ ...snap, frame: "full" }));
      });
    });

    await page.goto(BASE_URL);
    await page.locator("#token-input").fill(ADMIN_TOKEN);
    await page.locator("#btn-connect").click();
    await expect(page.locator("#conn-dot")).toHaveClass(/connected/);

    await expect(page.locator("#orderbook-bids .ob-row")).toHaveCount(10);
    await expect(page.locator("#orderbook-asks .ob-row")).toHaveCount(10);

    // Backtest #bt-limit max sync and ∞ profit factor
    await page.locator('.tab-btn[data-tab="backtest"]').click();
    await expect(page.locator("#bt-limit")).toHaveAttribute("max", "1000");
    await page.locator("#bt-use-cache").check();
    await expect(page.locator("#bt-limit")).toHaveAttribute("max", "20000");
    await page.locator("#btn-run-backtest").click();
    await expect(page.locator("#backtest-metrics")).toContainText("∞");

    // AI form Enter submit + AbortController / seq guard ignores stale response
    await page.locator('.tab-btn[data-tab="system"]').click();
    await page.locator("#ai-focus").fill("first");
    await page.locator("#ai-focus").press("Enter");
    await page.locator("#ai-focus").fill("second");
    await page.locator("#ai-form").evaluate((f: HTMLFormElement) => f.requestSubmit());
    await expect(page.locator("#ai-output")).toHaveText("LATEST_SECOND");
    await page.waitForTimeout(350);
    await expect(page.locator("#ai-output")).toHaveText("LATEST_SECOND");
  });
});
