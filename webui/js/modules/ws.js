import { apiFetch, clearStoredToken } from "./api.js?v=13";
import * as backtestMod from "./backtest.js?v=13";
import { syncBacktestSymbols } from "./backtest.js?v=13";
import {
  clearChartSeries,
  loadHistoricalCandles,
  syncPositionPriceLines,
  updateChartIndicatorStrip,
  updateLatestCandle,
  updateLiveMidPriceCandle,
} from "./chart.js?v=13";
import { closeConfigDrawer, resetConfigDrawerState, syncConfigFromWs } from "./config-drawer.js?v=13";
import { formatNumber, formatSignedUsd, formatTimestamp } from "./format.js?v=13";
import { closeStopsModal, showBanner, showToast } from "./modals.js?v=13";
import { renderOrderbook } from "./orderbook.js?v=13";
import { flushNow, markDirty, registerRenderer } from "./render-scheduler.js?v=13";
import { closeSetupModal, openSetupModal } from "./setup.js?v=13";
import { applyWsFrame, dom, state } from "./state.js?v=13";
import { renderSystemResources, resetSystemViews } from "./system.js?v=13";
import {
  getActiveBreakersList,
  loadAuditOrders,
  maybeRefreshMetricsAndTrades,
  renderAssetBalances,
  renderLogs,
  renderOpenOrders,
  renderPositions,
  renderRiskGuards,
  renderScreener,
  renderSignalDiagnostics,
  resetAnalyticsAndAuditViews,
  resetTableCaches,
  updatePositionsLivePnl,
} from "./tables.js?v=13";
import { renderBentoWidgets, resetWidgetCaches } from "./widgets.js?v=13";

const WS_THRESHOLDS_KEY = "bb_ws_thresholds";
const WS_PRESETS = {
  strict: { key: "strict", warnMs: 25, critMs: 75, label: "Strict (25 / 75ms)" },
  default: { key: "default", warnMs: 150, critMs: 400, label: "Default (150 / 400ms)" },
  relaxed: { key: "relaxed", warnMs: 300, critMs: 800, label: "Relaxed (300 / 800ms)" },
};

export function getWsThresholds() {
  try {
    const raw = localStorage.getItem(WS_THRESHOLDS_KEY);
    if (raw) {
      const parsed = JSON.parse(raw);
      if (parsed && WS_PRESETS[parsed.key]) return WS_PRESETS[parsed.key];
      if (parsed && Number.isFinite(parsed.warnMs) && Number.isFinite(parsed.critMs)) {
        return { key: "custom", warnMs: Number(parsed.warnMs), critMs: Number(parsed.critMs), label: "Custom" };
      }
    }
  } catch {
    // ignore storage errors
  }
  return WS_PRESETS.default;
}

export function setWsThresholdsPreset(presetKey) {
  const chosen = WS_PRESETS[presetKey] || WS_PRESETS.default;
  try {
    localStorage.setItem(WS_THRESHOLDS_KEY, JSON.stringify({ key: chosen.key, warnMs: chosen.warnMs, critMs: chosen.critMs }));
  } catch {
    // ignore storage errors
  }
  renderWsTelemetryPill();
  return chosen;
}

export function renderWsTelemetryPill() {
  const pill = dom.btnWsTelemetry;
  if (!pill) return;
  pill.classList.remove("ws-ok", "ws-warn", "ws-crit", "ws-stale");

  const rtt = state.wsRttMs;
  const thresholds = getWsThresholds();
  if (dom.wsRttLabel) {
    dom.wsRttLabel.textContent = Number.isFinite(rtt) ? `${Math.round(rtt)} ms` : "-- ms";
  }
  if (dom.wsRateLabel) {
    const rate = Number(state.wsMessagesPerSec || 0);
    dom.wsRateLabel.textContent = `${rate.toFixed(1)}/s`;
  }

  if (state.wsStreamStale) {
    pill.classList.add("ws-stale");
  } else if (Number.isFinite(rtt)) {
    if (rtt >= thresholds.critMs) pill.classList.add("ws-crit");
    else if (rtt >= thresholds.warnMs) pill.classList.add("ws-warn");
    else pill.classList.add("ws-ok");
  }

  if (dom.wsSparklineSvg) {
    const rects = dom.wsSparklineSvg.querySelectorAll("rect");
    const buckets = Array.isArray(state.wsThroughputBuckets) ? state.wsThroughputBuckets : [0, 0, 0, 0, 0, 0];
    const peak = Math.max(1, ...buckets.map((n) => Number(n) || 0));
    rects.forEach((rect, idx) => {
      const val = Number(buckets[idx] || 0);
      const h = val > 0 ? Math.max(3, Math.round((val / peak) * 12)) : 2;
      const y = 14 - h;
      rect.setAttribute("height", String(h));
      rect.setAttribute("y", String(y));
    });
  }
}

const AUTH_ACTION_IDS = [
  "btn-open-setup",
  "btn-cb-open-config",
  "btn-refresh-tca",
  "btn-export-csv",
  "btn-refresh-audit-orders",
  "btn-run-backtest",
  "btn-validate-backtest",
  "btn-compare-presets",
  "btn-refresh-readiness",
  "btn-refresh-hardening",
  "btn-create-backup",
  "btn-manual-reconcile",
  "btn-add-pair-lock",
  "btn-run-doctor",
  "btn-run-preflight",
  "btn-test-notification",
  "btn-ai-analyze",
];

export function setAuthBarState(isAuthenticated) {
  const allow = Boolean(isAuthenticated);
  if (dom.operatorAuthBar) {
    dom.operatorAuthBar.classList.toggle("is-authenticated", allow);
  }
  if (dom.authActiveStatus) {
    dom.authActiveStatus.classList.toggle("hidden", !allow);
  }
  if (dom.btnLogout) {
    dom.btnLogout.textContent = allow ? "Lock Session" : "Clear";
    dom.btnLogout.title = allow ? "Lock operator session & clear token" : "Clear session token";
  }
  if (dom.btnConfig) dom.btnConfig.disabled = !allow;
  if (dom.btnSystemSetup) dom.btnSystemSetup.disabled = !allow;
  if (dom.btnScreenerRefresh) dom.btnScreenerRefresh.disabled = !allow;
  if (dom.btnPanic) dom.btnPanic.disabled = !allow;
  if (dom.btnToggle && !allow) dom.btnToggle.disabled = true;
  for (const btnId of AUTH_ACTION_IDS) {
    const btn = document.getElementById(btnId);
    if (btn) btn.disabled = !allow;
  }
}

export function setConnectionState(status) {
  if (!dom.connDot) return;
  dom.connDot.classList.remove("connected", "error");
  if (status === "connected") {
    dom.connDot.classList.add("connected");
    dom.connDot.title = "WebSocket connected";
  } else if (status === "error") {
    dom.connDot.classList.add("error");
    dom.connDot.title = "WebSocket disconnected / unauthorized";
  } else {
    dom.connDot.title = "WebSocket idle";
  }
}

function sendAlertNotification(title, body) {
  if (typeof Notification === "undefined" || Notification.permission !== "granted") return;
  try {
    new Notification(title, { body });
  } catch {
    // Ignore restricted contexts
  }
}

function notifyBreakerTransitions(guards) {
  if (!guards || typeof guards !== "object") return;
  const activeList = getActiveBreakersList(guards);
  const nextCodes = new Set(activeList.map((b) => String((b && b.code) || "")).filter(Boolean));
  if (state.breakerBaselineLoaded) {
    for (const item of activeList) {
      const code = String((item && item.code) || "");
      if (!code || state.activeBreakerCodes.has(code)) continue;
      const title = String((item && item.label) || code);
      const body = item && item.detail ? `${title}: ${item.detail}` : title;
      const toastType = String((item && item.severity) || "").toLowerCase() === "critical" ? "error" : "warn";
      showToast(body, toastType, 5000);
      sendAlertNotification("Binance Bot — Circuit Breaker", body);
    }
  }
  state.activeBreakerCodes = nextCodes;
  state.breakerBaselineLoaded = true;
}

export function selectSymbol(sym) {
  const clean = String(sym || "").trim().toUpperCase();
  if (!clean) return;
  if (dom.symbolSelect) {
    const exists = Array.from(dom.symbolSelect.options).some((o) => o.value === clean);
    if (!exists) {
      const opt = document.createElement("option");
      opt.value = clean;
      opt.textContent = clean;
      dom.symbolSelect.appendChild(opt);
    }
    dom.symbolSelect.value = clean;
  }
  state.selectedSymbol = clean;
  state.lastMidPrice = null;
  state.chartFittedKey = "";
  if (dom.chartTitle) dom.chartTitle.textContent = clean + " Candlestick Chart";
  clearChartSeries();
  updateChartIndicatorStrip();
  flushNow("orderbook", "screener", "diagnostics", "bento");
  loadHistoricalCandles(clean, handleUnauthorized);
}

function syncSymbolDropdown(symbols) {
  if (!Array.isArray(symbols) || symbols.length === 0 || !dom.symbolSelect) return;

  const cleaned = symbols
    .map((s) => String(s || "").trim().toUpperCase())
    .filter(Boolean);
  if (cleaned.length === 0) return;

  const same =
    cleaned.length === state.knownSymbols.length &&
    cleaned.every((sym, idx) => sym === state.knownSymbols[idx]);
  if (same) return;

  state.knownSymbols = cleaned;
  const prevSelected = state.selectedSymbol;
  const frag = document.createDocumentFragment();
  for (let i = 0; i < cleaned.length; i++) {
    const opt = document.createElement("option");
    opt.value = cleaned[i];
    opt.textContent = cleaned[i];
    frag.appendChild(opt);
  }
  dom.symbolSelect.replaceChildren(frag);

  if (cleaned.includes(prevSelected)) {
    dom.symbolSelect.value = prevSelected;
  } else {
    selectSymbol(cleaned[0]);
  }
  syncBacktestSymbols();
}

export function applyEnvAndModeBadges(data, opts = {}) {
  if (!data || typeof data !== "object") return;
  if (dom.envBadge && data.testnet !== undefined) {
    dom.envBadge.classList.remove("badge-muted", "badge-testnet", "badge-live");
    if (data.testnet === true) {
      dom.envBadge.textContent = "TESTNET";
      dom.envBadge.classList.add("badge-testnet");
    } else if (data.testnet === false) {
      dom.envBadge.textContent = "LIVE";
      dom.envBadge.classList.add("badge-live");
    } else {
      dom.envBadge.textContent = "UNKNOWN";
      dom.envBadge.classList.add("badge-muted");
    }
  }
  const rawMode =
    data.trading_mode !== undefined
      ? data.trading_mode
      : typeof data.paper_trading === "boolean"
        ? data.paper_trading
          ? "PAPER"
          : "LIVE_DISARMED"
        : undefined;
  if (dom.modeBadge && rawMode !== undefined) {
    dom.modeBadge.classList.remove("badge-muted", "badge-paper", "badge-live-armed", "badge-disarmed");
    const mode = rawMode ? String(rawMode).toUpperCase() : "";
    if (mode === "PAPER") {
      const isShadow = data.execution_backend === "shadow_local";
      dom.modeBadge.textContent = isShadow ? "PAPER (SHADOW)" : "PAPER";
      dom.modeBadge.classList.add("badge-paper");
    } else if (mode === "LIVE ARMED" || mode === "LIVE_ARMED") {
      dom.modeBadge.textContent = "LIVE ARMED";
      dom.modeBadge.classList.add("badge-live-armed");
    } else if (mode === "DISARMED" || mode === "LIVE_DISARMED") {
      dom.modeBadge.textContent = mode === "LIVE_DISARMED" ? "LIVE DISARMED" : "DISARMED";
      dom.modeBadge.classList.add("badge-disarmed");
    } else {
      dom.modeBadge.textContent = mode || "UNKNOWN";
      dom.modeBadge.classList.add("badge-muted");
    }
  }
  if (opts && opts.unauthenticated) {
    if (dom.runBadge) {
      dom.runBadge.classList.remove("badge-running", "badge-paused");
      dom.runBadge.classList.add("badge-muted");
      dom.runBadge.textContent = "LOCKED";
    }
    return;
  }
  const isRunning =
    typeof data.is_running === "boolean"
      ? data.is_running
      : typeof data.running === "boolean"
        ? data.running
        : null;
  if (dom.runBadge && isRunning !== null) {
    dom.runBadge.classList.remove("badge-muted", "badge-running", "badge-paused");
    if (isRunning) {
      dom.runBadge.textContent = "RUNNING";
      dom.runBadge.classList.add("badge-running");
    } else {
      dom.runBadge.textContent = "PAUSED";
      dom.runBadge.classList.add("badge-paused");
    }
  }
}

export async function fetchPreAuthHealth() {
  try {
    const res = await fetch("/api/v1/health", { cache: "no-store" });
    if (!res.ok) return;
    const health = await res.json();
    applyEnvAndModeBadges(health, { unauthenticated: !state.token });
  } catch {
    // ignore pre-auth health failures
  }
}

function renderMetaAndKpis() {
  const data = state.lastSnapshot;
  if (!data) return;

  applyEnvAndModeBadges(data);

  state.isRunning = Boolean(data.is_running);
  if (dom.btnToggle) {
    if (state.isRunning) {
      dom.btnToggle.textContent = "Pause Bot";
      dom.btnToggle.classList.add("is-running");
    } else {
      dom.btnToggle.textContent = "Start Bot";
      dom.btnToggle.classList.remove("is-running");
    }
    if (typeof data.setup_required === "boolean") {
      state.setupRequired = data.setup_required;
      const setupBanner = document.getElementById("setup-required-banner");
      if (setupBanner) setupBanner.classList.toggle("hidden", !state.setupRequired);
    }
    dom.btnToggle.disabled = !state.token || Boolean(data.setup_required || state.setupRequired);
  }

  if (dom.btnConfig) dom.btnConfig.disabled = !state.token;
  if (dom.btnSystemSetup) dom.btnSystemSetup.disabled = !state.token;
  if (dom.btnScreenerRefresh) dom.btnScreenerRefresh.disabled = !state.token;
  if (dom.btnPanic) dom.btnPanic.disabled = !state.token;

  const bal = Number(data.balance_usdt);
  if (dom.kpiBalance) {
    dom.kpiBalance.textContent = Number.isFinite(bal) ? "$" + formatNumber(bal, 2) : "--";
  }

  const guards = data.risk_guards && typeof data.risk_guards === "object" ? data.risk_guards : null;
  if (dom.kpiMtmEquity) {
    let mtm = guards && Number.isFinite(Number(guards.mtm_equity_usdt)) ? Number(guards.mtm_equity_usdt) : NaN;
    if (!Number.isFinite(mtm) && Number.isFinite(bal)) {
      const positions = Array.isArray(data.positions) ? data.positions : [];
      const depth = data.depth_by_symbol || {};
      let posVal = 0;
      for (const pos of positions) {
        const sym = String(pos.symbol || "").toUpperCase();
        const qty = Number(pos.quantity || 0);
        const px = Number(depth[sym]?.mid_price || pos.entry_price || 0);
        if (Number.isFinite(qty) && Number.isFinite(px) && qty > 0 && px > 0) {
          posVal += qty * px;
        }
      }
      mtm = bal + posVal;
    }
    dom.kpiMtmEquity.textContent = Number.isFinite(mtm) ? "$" + formatNumber(mtm, 2) : "--";
  }

  if (dom.kpiPnl) {
    const pnl = Number(data.daily_pnl);
    dom.kpiPnl.classList.remove("positive", "negative");
    if (Number.isFinite(pnl)) {
      const sign = pnl > 0 ? "+" : "";
      dom.kpiPnl.textContent = sign + formatSignedUsd(pnl, 2);
      if (pnl > 0) dom.kpiPnl.classList.add("positive");
      else if (pnl < 0) dom.kpiPnl.classList.add("negative");
    } else {
      dom.kpiPnl.textContent = "--";
    }
  }

  if (dom.ddRailFill && dom.ddRailLabel) {
    const pnl = Number(guards ? guards.daily_pnl : data.daily_pnl);
    const maxLoss = Number(guards ? guards.daily_max_loss_usdt : NaN);
    let pct = 0;
    if (Number.isFinite(pnl) && Number.isFinite(maxLoss) && maxLoss > 0 && pnl < 0) {
      pct = Math.min(100, (Math.abs(pnl) / maxLoss) * 100);
    }
    dom.ddRailFill.style.width = pct.toFixed(1) + "%";
    dom.ddRailFill.classList.remove("dd-warn", "dd-crit");
    if (pct >= 100) dom.ddRailFill.classList.add("dd-crit");
    else if (pct >= 70) dom.ddRailFill.classList.add("dd-warn");
    dom.ddRailFill.setAttribute("aria-valuenow", String(Math.round(pct)));
    if (Number.isFinite(pnl) && Number.isFinite(maxLoss) && maxLoss > 0) {
      const sign = pnl > 0 ? "+" : "";
      dom.ddRailLabel.textContent = `${sign}${formatSignedUsd(pnl, 2)} / -$${formatNumber(maxLoss, 2)} (${Math.round(pct)}%)`;
    } else {
      dom.ddRailLabel.textContent = "0% DD budget";
    }
  }

  if (dom.btnDbHealthChip) {
    const storageHealth = data.system_resources?.storage_health || data.storage_health || null;
    const dbStatus = storageHealth && typeof storageHealth.status === "string" ? storageHealth.status : "ok";
    dom.btnDbHealthChip.classList.remove("db-warn", "db-crit");
    if (dbStatus === "warn" || dbStatus === "critical") {
      dom.btnDbHealthChip.classList.remove("hidden");
      dom.btnDbHealthChip.classList.add(dbStatus === "critical" ? "db-crit" : "db-warn");
      const mb = storageHealth.total_mb != null ? `${Number(storageHealth.total_mb).toFixed(1)} MB` : "";
      dom.btnDbHealthChip.textContent = dbStatus === "critical" ? `DB CRIT ${mb}`.trim() : `DB WARN ${mb}`.trim();
    } else {
      dom.btnDbHealthChip.classList.add("hidden");
    }
  }

  const posCount = Array.isArray(data.positions) ? data.positions.length : 0;
  const ordCount = Array.isArray(data.open_orders) ? data.open_orders.length : 0;
  if (dom.kpiCounts) dom.kpiCounts.textContent = posCount + " / " + ordCount;
  if (dom.kpiUpdated) dom.kpiUpdated.textContent = formatTimestamp(data.timestamp);

  syncSymbolDropdown(data.symbols);
}

export function initRenderPipeline() {
  registerRenderer("meta", renderMetaAndKpis);
  registerRenderer("orderbook", () => {
    const snap = state.lastSnapshot;
    renderOrderbook(snap ? snap.depth_by_symbol : null);
    if (snap && snap.depth_by_symbol) {
      updateLiveMidPriceCandle(snap.depth_by_symbol);
      updatePositionsLivePnl(snap.depth_by_symbol);
    }
    updateChartIndicatorStrip();
  });
  registerRenderer("chart", () => {
    const snap = state.lastSnapshot;
    if (snap && snap.latest_candles) updateLatestCandle(snap.latest_candles);
  });
  registerRenderer("balances", () => {
    const snap = state.lastSnapshot;
    renderAssetBalances(snap ? snap.asset_balances : null, snap ? snap.positions : []);
  });
  registerRenderer("positions", () => {
    const snap = state.lastSnapshot;
    const posList = snap ? snap.positions : [];
    renderPositions(posList, handleUnauthorized);
    syncPositionPriceLines(posList, state.selectedSymbol);
  });
  registerRenderer("orders", () => {
    const snap = state.lastSnapshot;
    renderOpenOrders(snap ? snap.open_orders : [], handleUnauthorized);
  });
  registerRenderer("screener", () => {
    const snap = state.lastSnapshot;
    renderScreener(snap ? snap.screener : null, selectSymbol);
  });
  registerRenderer("riskGuards", () => {
    const snap = state.lastSnapshot;
    const guards = snap ? snap.risk_guards : null;
    renderRiskGuards(guards, handleUnauthorized);
    notifyBreakerTransitions(guards);
  });
  registerRenderer("diagnostics", () => {
    const snap = state.lastSnapshot;
    renderSignalDiagnostics(snap ? snap.signal_diagnostics : null, selectSymbol);
    updateChartIndicatorStrip();
  });
  registerRenderer("bento", () => {
    renderBentoWidgets(selectSymbol);
  });
  registerRenderer("logs", () => {
    const snap = state.lastSnapshot;
    renderLogs(snap ? snap.logs : [], state._logsForceFull === true);
    state._logsForceFull = false;
  });
  registerRenderer("resources", () => {
    renderSystemResources(state.lastSnapshot);
  });
}

export function renderSnapshot(data, rawByteLen = 0) {
  if (!data || typeof data !== "object") return;
  if (rawByteLen > 0) state.wsLastFrameBytes = rawByteLen;
  state.wsFramesCount += 1;

  const changed = applyWsFrame(data);
  if (!changed) return;

  if (changed.logsReset) state._logsForceFull = true;
  if (changed.klineIntervalChanged) {
    state.chartFittedKey = "";
    loadHistoricalCandles(state.selectedSymbol, handleUnauthorized);
  }
  if (changed.configSynced && data.config) {
    syncConfigFromWs(data.config);
    if (state.configVersion > state.lastPatchedConfigVersion) {
      showToast("Config synced from server", "info");
    }
  }

  const sections = [];
  if (changed.meta) sections.push("meta", "bento");
  if (changed.balances) sections.push("balances", "bento");
  if (changed.depth) sections.push("orderbook", "bento");
  if (changed.candles) sections.push("chart", "bento");
  if (changed.positions) sections.push("positions", "balances", "bento");
  if (changed.orders) sections.push("orders");
  if (changed.diagnostics) sections.push("diagnostics", "bento");
  if (changed.screener) sections.push("screener");
  if (changed.riskGuards) sections.push("riskGuards");
  if (changed.logs) sections.push("logs");
  if (changed.resources || rawByteLen > 0) sections.push("resources");

  if (sections.length > 0) markDirty(...sections);
  Promise.resolve(maybeRefreshMetricsAndTrades(false, handleUnauthorized, sendAlertNotification)).then(
    (didUpdate) => {
      if (didUpdate) markDirty("bento");
    }
  );
}

function clearReconnectTimer() {
  if (state.reconnectTimer !== null) {
    clearTimeout(state.reconnectTimer);
    state.reconnectTimer = null;
  }
}

function clearPingTimer() {
  if (state.wsPingTimer !== null) {
    clearInterval(state.wsPingTimer);
    state.wsPingTimer = null;
  }
}

export function disconnectWebSocket(manual) {
  state.manualDisconnect = Boolean(manual);
  state.wsMode = "idle";
  clearReconnectTimer();
  clearPingTimer();
  state.wsRttMs = null;
  state.wsMessagesPerSec = 0;
  state.wsThroughputBuckets = [0, 0, 0, 0, 0, 0];
  state.wsStreamStale = false;
  renderWsTelemetryPill();
  if (state.ws) {
    try {
      state.ws.close(1000, "client disconnect");
    } catch {
      // ignore
    }
    state.ws = null;
  }
}

export function resetDashboardState() {
  state.lastSnapshot = null;
  state.isRunning = false;
  state.chartFittedKey = "";
  state.lastMidPrice = null;
  state.lastLogSeq = 0;
  state.seenClosedTradeIds = new Set();
  state.seenClosedBaseline = false;
  state.posDraftStops = new Map();
  state.lastMetrics = null;
  state.lastTrades = [];
  state.lastTradesLimit = null;
  state.expandedPositionId = null;
  state.chartViewInterval = null;
  state.klineInterval = null;
  state.configVersion = null;
  state.lastPatchedConfigVersion = 0;
  state.setupRequired = false;
  state.wsLastFrameBytes = 0;
  state.activeBreakerCodes = new Set();
  state.breakerBaselineLoaded = false;
  hasCompletedInitialWsAuth = false;
  resetTableCaches();
  resetWidgetCaches();
  resetConfigDrawerState();
  resetAnalyticsAndAuditViews();
  resetSystemViews();
  if (typeof backtestMod.resetBacktestUi === "function") {
    backtestMod.resetBacktestUi();
  }

  const setupBanner = document.getElementById("setup-required-banner");
  if (setupBanner) setupBanner.classList.add("hidden");
  if (dom.chartTitle) dom.chartTitle.textContent = state.selectedSymbol + " Candlestick Chart";

  if (dom.runBadge) {
    dom.runBadge.classList.remove("badge-running", "badge-paused");
    dom.runBadge.classList.add("badge-muted");
    dom.runBadge.textContent = "LOCKED";
  }
  if (dom.kpiBalance) dom.kpiBalance.textContent = "--";
  if (dom.kpiMtmEquity) dom.kpiMtmEquity.textContent = "--";
  if (dom.ddRailFill) {
    dom.ddRailFill.style.width = "0%";
    dom.ddRailFill.classList.remove("dd-warn", "dd-crit");
    dom.ddRailFill.setAttribute("aria-valuenow", "0");
  }
  if (dom.ddRailLabel) dom.ddRailLabel.textContent = "0% DD budget";
  if (dom.panicConfirmBar) dom.panicConfirmBar.classList.add("hidden");
  if (dom.btnDbHealthChip) dom.btnDbHealthChip.classList.add("hidden");
  if (!state.token) setAuthBarState(false);
  if (dom.kpiPnl) {
    dom.kpiPnl.classList.remove("positive", "negative");
    dom.kpiPnl.textContent = "--";
  }
  if (dom.kpiMid) dom.kpiMid.textContent = "--";
  if (dom.kpiSpread) dom.kpiSpread.textContent = "--";
  if (dom.kpiCounts) dom.kpiCounts.textContent = "0 / 0";
  if (dom.kpiUpdated) dom.kpiUpdated.textContent = "--";
  ["kpi-winrate", "kpi-profit-factor", "kpi-net-pnl", "kpi-max-drawdown"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) {
      el.classList.remove("positive", "negative");
      el.textContent = "--";
    }
  });
  if (dom.chartMeta) dom.chartMeta.textContent = "Enter Admin Token to load live market data";
  clearChartSeries();
  updateChartIndicatorStrip();
  renderOrderbook(null);
  renderAssetBalances(null, []);
  renderPositions([], handleUnauthorized);
  renderScreener(null, selectSymbol);
  renderRiskGuards(null);
  renderSignalDiagnostics(null, selectSymbol);
  renderOpenOrders([], handleUnauthorized);
  renderBentoWidgets(selectSymbol);
  renderLogs([], true);
  renderSystemResources(null);

  const tradesBody = document.getElementById("trades-body");
  if (tradesBody) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 6;
    td.className = "empty-cell";
    td.textContent = "No closed trades";
    tr.appendChild(td);
    tradesBody.replaceChildren(tr);
  }
  const tradesCount = document.getElementById("trades-count");
  if (tradesCount) tradesCount.textContent = "0 closed";
}

export function handleUnauthorized() {
  disconnectWebSocket(true);
  state.token = "";
  clearStoredToken();
  if (dom.tokenInput) dom.tokenInput.value = "";
  closeConfigDrawer();
  closeSetupModal(true);
  closeStopsModal();
  resetDashboardState();
  setConnectionState("error");
  setAuthBarState(false);
  if (dom.panicConfirmBar) dom.panicConfirmBar.classList.add("hidden");
  showBanner("Unauthorized: invalid admin token. Please re-enter and connect.", "error");
  if (dom.tokenInput) dom.tokenInput.focus();
}

let hasCompletedInitialWsAuth = false;

export function connectWebSocket() {
  if (!state.token) {
    setConnectionState("idle");
    showBanner("Enter your admin token to connect to the trading bot.", "warn");
    return;
  }

  disconnectWebSocket(false);

  const wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
  const wsUrl = wsProto + "//" + window.location.host + "/ws/stream";

  let ws;
  try {
    ws = new WebSocket(wsUrl);
  } catch (err) {
    setConnectionState("error");
    showBanner("WebSocket failed to initialize: " + err.message, "error");
    return;
  }

  state.ws = ws;
  let authed = false;

  const startPingLoop = () => {
    const sendPing = () => {
      if (state.ws !== ws || ws.readyState !== WebSocket.OPEN) return;
      if (document.visibilityState === "hidden") return;
      try {
        ws.send(JSON.stringify({ type: "ping", client_sent_at: performance.now() }));
      } catch {
        // ignore transient send errors
      }
    };
    clearPingTimer();
    setTimeout(sendPing, 150);
    state.wsPingTimer = setInterval(sendPing, 2000);
  };

  ws.addEventListener("open", () => {
    if (state.ws !== ws) return;
    state.wsMode = "delta";
    ws.send(JSON.stringify({ type: "auth", token: state.token, mode: "delta" }));
  });

  ws.addEventListener("message", (event) => {
    if (state.ws !== ws) return;
    try {
      const payload = JSON.parse(event.data);
      if (!authed && payload && typeof payload === "object") {
        authed = true;
        state.reconnectDelayMs = 1000;
        setAuthBarState(true);
        setConnectionState("connected");
        if (
          !dom.statusBanner ||
          (!dom.statusBanner.classList.contains("banner-info") &&
            !dom.statusBanner.classList.contains("banner-success"))
        ) {
          showBanner("", "");
        }
        startPingLoop();
        const needsCandles =
          state.candleLoadedSymbol !== state.selectedSymbol &&
          state.candleLoadingSymbol !== state.selectedSymbol;
        if (hasCompletedInitialWsAuth || needsCandles) {
          loadHistoricalCandles(state.selectedSymbol, handleUnauthorized);
        }
        if (hasCompletedInitialWsAuth) {
          maybeRefreshMetricsAndTrades(true, handleUnauthorized, sendAlertNotification);
        }
        hasCompletedInitialWsAuth = true;
      }
      if (payload && payload.type === "pong") {
        const sentAt = Number(payload.client_sent_at);
        if (Number.isFinite(sentAt)) {
          state.wsRttMs = Math.max(0, Math.round(performance.now() - sentAt));
        }
        const metrics = payload.stream_metrics;
        if (metrics && typeof metrics === "object") {
          state.wsMessagesPerSec = Number(metrics.messages_per_sec || 0);
          if (Array.isArray(metrics.throughput_buckets)) {
            state.wsThroughputBuckets = metrics.throughput_buckets;
          }
          state.wsStreamStale = Boolean(metrics.ws_stale);
        }
        renderWsTelemetryPill();
        return;
      }
      const byteLen = typeof event.data === "string" ? event.data.length : 0;
      renderSnapshot(payload, byteLen);
    } catch {
      // Ignore malformed frame
    }
  });

  ws.addEventListener("close", (event) => {
    if (state.ws !== ws) return;
    clearPingTimer();
    state.ws = null;
    state.wsMode = "offline";
    state.wsRttMs = null;
    renderWsTelemetryPill();
    markDirty("resources");
    if (event.code === 1008) {
      handleUnauthorized();
      return;
    }
    if (state.manualDisconnect) {
      state.wsMode = "idle";
      setConnectionState("idle");
      return;
    }

    setConnectionState("error");
    const isRateLimited = event.code === 1013;
    if (isRateLimited) {
      state.reconnectDelayMs = Math.max(state.reconnectDelayMs, 3000);
    }
    showBanner(
      (isRateLimited ? "WebSocket rate limited (code 1013)" : "WebSocket disconnected (code " + event.code + ")") +
        ". Reconnecting in " +
        Math.round(state.reconnectDelayMs / 1000) +
        "s...",
      "warn"
    );

    clearReconnectTimer();
    const jitter = Math.floor(Math.random() * 250);
    const delay = state.reconnectDelayMs + jitter;
    state.reconnectDelayMs = Math.min(10000, state.reconnectDelayMs * 2);
    state.reconnectTimer = setTimeout(() => {
      if (!state.manualDisconnect && state.token) {
        connectWebSocket();
      }
    }, delay);
  });

  ws.addEventListener("error", () => {
    if (state.ws !== ws) return;
    setConnectionState("error");
  });
}

let bootstrapSeq = 0;

export async function bootstrapSession() {
  const sessionToken = state.token;
  if (!sessionToken) {
    bootstrapSeq += 1;
    setConnectionState("idle");
    setAuthBarState(false);
    showBanner("Enter your admin token to connect to the trading bot.", "warn");
    return;
  }

  const reqSeq = ++bootstrapSeq;
  try {
    const status = await apiFetch(sessionToken, "/api/v1/status");
    if (reqSeq !== bootstrapSeq || state.token !== sessionToken) return;
    setAuthBarState(true);
    renderSnapshot(status);
    flushNow("meta", "balances", "orderbook", "positions", "orders", "diagnostics", "screener", "riskGuards", "bento", "logs");

    const setupBanner = document.getElementById("setup-required-banner");
    state.setupRequired = Boolean(status && status.setup_required === true);
    if (state.setupRequired) {
      if (setupBanner) setupBanner.classList.remove("hidden");
      if (dom.btnToggle) dom.btnToggle.disabled = true;
      openSetupModal(handleUnauthorized);
    } else if (setupBanner) {
      setupBanner.classList.add("hidden");
    }

    loadHistoricalCandles(state.selectedSymbol, handleUnauthorized);
    if (state.activeTab === "trades") {
      loadAuditOrders(handleUnauthorized);
    }
    connectWebSocket();
  } catch (err) {
    if (reqSeq !== bootstrapSeq || state.token !== sessionToken) return;
    if (err.message === "UNAUTHORIZED") {
      handleUnauthorized();
    } else if (err.status === 429 || err.code === "RATE_LIMITED") {
      const retryHint = err.retryAfter ? ` Retry in ${err.retryAfter}s.` : "";
      setConnectionState("error");
      showBanner(`Rate limited (HTTP 429).${retryHint} Please wait before reconnecting.`, "warn");
    } else {
      showBanner("Initial status fetch failed: " + err.message, "error");
      connectWebSocket();
    }
  }
}
