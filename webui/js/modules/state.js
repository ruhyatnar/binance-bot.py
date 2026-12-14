import { loadStoredToken } from "./api.js?v=13";

export const DEFAULT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"];
const MAX_LOGS = 200;

export const state = {
  token: loadStoredToken(),
  selectedSymbol: DEFAULT_SYMBOLS[0],
  knownSymbols: [...DEFAULT_SYMBOLS],
  activeTab: "terminal",
  isRunning: false,
  setupRequired: false,
  ws: null,
  wsMode: "idle",
  wsRttMs: null,
  wsPingTimer: null,
  wsMessagesPerSec: 0,
  wsThroughputBuckets: [0, 0, 0, 0, 0, 0],
  wsStreamStale: false,
  wsFramesCount: 0,
  wsLastFrameBytes: 0,
  reconnectTimer: null,
  reconnectDelayMs: 1000,
  manualDisconnect: false,
  lastSnapshot: null,
  lastLogSeq: 0,
  configVersion: 1,
  lastPatchedConfigVersion: 0,
  klineInterval: null,
  chartViewInterval: null,
  lastMidPrice: null,
  chart: null,
  candleSeries: null,
  volumeSeries: null,
  emaFastSeries: null,
  emaSlowSeries: null,
  candleHistory: [],
  candleLoadedSymbol: "",
  candleLoadingSymbol: "",
  chartFittedKey: "",
  chartResizeObserver: null,
  chartResizeHandler: null,
  chartResizeRaf: null,
  scheduleChartResize: null,
  lastCandleTime: null,
  lastCandleBar: null,
  candleAbortController: null,
  candleRequestSeq: 0,
  setupPrivateKeyPath: "",
  btEquityChart: null,
  liveEquityChart: null,
  liveEquitySeries: null,
  lastMetrics: null,
  lastTrades: [],
  seenClosedTradeIds: new Set(),
  seenClosedBaseline: false,
  lastTradesLimit: null,
  posDraftStops: new Map(),
  expandedPositionId: null,
  signalViewMode: "cards",
  logsTapeCategory: "all",
  screenerNextScanAt: null,
  activeBreakerCodes: new Set(),
  breakerBaselineLoaded: false,
};

export const dom = {
  connDot: document.getElementById("conn-dot"),
  btnMobileNav: document.getElementById("btn-mobile-nav"),
  navRail: document.getElementById("nav-rail"),
  navRailBackdrop: document.getElementById("nav-rail-backdrop"),
  btnWsTelemetry: document.getElementById("btn-ws-telemetry"),
  wsRttLabel: document.getElementById("ws-rtt-label"),
  wsRateLabel: document.getElementById("ws-rate-label"),
  wsSparklineSvg: document.getElementById("ws-sparkline-svg"),
  wsLatencyPopover: document.getElementById("ws-latency-popover"),
  btnDbHealthChip: document.getElementById("btn-db-health-chip"),
  btnThemeToggle: document.getElementById("btn-theme-toggle"),
  operatorAuthBar: document.getElementById("operator-auth-bar"),
  authActiveStatus: document.getElementById("auth-active-status"),
  envBadge: document.getElementById("env-badge"),
  runBadge: document.getElementById("run-badge"),
  modeBadge: document.getElementById("mode-badge"),
  symbolSelect: document.getElementById("symbol-select"),
  authForm: document.getElementById("auth-form"),
  tokenInput: document.getElementById("token-input"),
  btnTokenHelp: document.getElementById("btn-token-help"),
  tokenHelpHint: document.getElementById("token-help-hint"),
  btnConnect: document.getElementById("btn-connect"),
  btnLogout: document.getElementById("btn-logout"),
  btnToggle: document.getElementById("btn-toggle"),
  btnPanic: document.getElementById("btn-panic"),
  btnConfig: document.getElementById("btn-config"),
  btnSystemSetup: document.getElementById("btn-system-setup"),
  configBackdrop: document.getElementById("config-backdrop"),
  configModal: document.getElementById("config-modal"),
  configForm: document.getElementById("config-form"),
  configFields: document.getElementById("config-fields"),
  configStatus: document.getElementById("config-status"),
  configSearch: document.getElementById("config-search"),
  configDirtyBadge: document.getElementById("config-dirty-badge"),
  btnConfigClose: document.getElementById("btn-config-close"),
  btnConfigReset: document.getElementById("btn-config-reset"),
  statusBanner: document.getElementById("status-banner"),
  circuitBreakerBanner: document.getElementById("circuit-breaker-banner"),
  cbBannerPill: document.getElementById("cb-banner-pill"),
  cbBannerTitle: document.getElementById("cb-banner-title"),
  cbBreakerList: document.getElementById("cb-breaker-list"),
  btnCbOpenConfig: document.getElementById("btn-cb-open-config"),
  kpiBalance: document.getElementById("kpi-balance"),
  kpiMtmEquity: document.getElementById("kpi-mtm-equity"),
  kpiPnl: document.getElementById("kpi-pnl"),
  kpiSymbolLabel: document.getElementById("kpi-symbol-label"),
  kpiMid: document.getElementById("kpi-mid"),
  kpiSpread: document.getElementById("kpi-spread"),
  kpiCounts: document.getElementById("kpi-counts"),
  kpiUpdated: document.getElementById("kpi-updated"),
  ddRailFill: document.getElementById("dd-rail-fill"),
  ddRailLabel: document.getElementById("dd-rail-label"),
  panicConfirmBar: document.getElementById("panic-confirm-bar"),
  panicConfirmText: document.getElementById("panic-confirm-text"),
  btnPanicConfirm: document.getElementById("btn-panic-confirm"),
  btnPanicCancel: document.getElementById("btn-panic-cancel"),
  chartTitle: document.getElementById("chart-title"),
  chartMeta: document.getElementById("chart-meta"),
  chartContainer: document.getElementById("chart-container"),
  chartFallback: document.getElementById("chart-fallback"),
  assetBalances: document.getElementById("asset-balances"),
  positionsBody: document.getElementById("positions-body"),
  ordersBody: document.getElementById("orders-body"),
  openOrdersMeta: document.getElementById("open-orders-meta"),
  orderbookSymbol: document.getElementById("orderbook-symbol"),
  orderbookAsks: document.getElementById("orderbook-asks"),
  orderbookBids: document.getElementById("orderbook-bids"),
  obMidPrice: document.getElementById("ob-mid-price"),
  obSpreadPct: document.getElementById("ob-spread-pct"),
  logsCount: document.getElementById("logs-count"),
  logsContainer: document.getElementById("logs-container"),
  logsLevelFilter: document.getElementById("logs-level-filter"),
  logsSearch: document.getElementById("logs-search"),
  tradesLimit: document.getElementById("trades-limit"),
  screenerModeBadge: document.getElementById("screener-mode-badge"),
  screenerLastScan: document.getElementById("screener-last-scan"),
  btnScreenerRefresh: document.getElementById("btn-screener-refresh"),
  screenerTbody: document.getElementById("screener-tbody"),
};

/**
 * Merge a full snapshot or an incremental delta frame into `state.lastSnapshot`.
 * Returns changed metadata/sections for downstream reactive handlers.
 */
export function applyWsFrame(frameData) {
  if (!frameData || typeof frameData !== "object") return null;

  const isDelta = frameData.frame === "delta" && state.lastSnapshot !== null;
  let merged;
  const changed = {
    meta: false,
    balances: false,
    depth: false,
    candles: false,
    positions: false,
    orders: false,
    diagnostics: false,
    screener: false,
    riskGuards: false,
    logs: false,
    logsReset: false,
    resources: false,
    klineIntervalChanged: false,
    configSynced: false,
  };

  if (!isDelta) {
    merged = Object.assign({}, frameData);
    state.lastLogSeq = Number(frameData.log_seq || 0);
    Object.keys(changed).forEach((k) => {
      if (k !== "klineIntervalChanged" && k !== "configSynced" && k !== "logsReset") {
        changed[k] = true;
      }
    });
    if (frameData.kline_interval) {
      if (state.klineInterval && state.klineInterval !== frameData.kline_interval) {
        changed.klineIntervalChanged = true;
      }
      state.klineInterval = frameData.kline_interval;
    }
    if (frameData.config_version !== undefined) {
      state.configVersion = Number(frameData.config_version);
    }
    state.lastSnapshot = merged;
    return changed;
  }

  merged = Object.assign({}, state.lastSnapshot);

  // Scalar fields that affect UI chrome/KPIs (meta)
  for (const key of [
    "is_running",
    "testnet",
    "started_at",
    "daily_pnl",
    "daily_pnl_date",
    "trading_mode",
    "execution_backend",
    "paper_trading",
    "armed_for_live_orders",
    "has_credentials",
    "setup_required",
    "symbols",
    "entry_symbols",
    "pinned_symbols",
    "monitored_symbols",
  ]) {
    if (frameData[key] !== undefined) {
      merged[key] = frameData[key];
      changed.meta = true;
    }
  }
  // High-frequency clock fields: update snapshot directly without triggering meta + bento re-renders
  if (frameData.uptime_seconds !== undefined) {
    merged.uptime_seconds = frameData.uptime_seconds;
  }
  if (frameData.timestamp !== undefined) {
    merged.timestamp = frameData.timestamp;
  }

  if (frameData.balance_usdt !== undefined || frameData.asset_balances !== undefined) {
    if (frameData.balance_usdt !== undefined) merged.balance_usdt = frameData.balance_usdt;
    if (frameData.asset_balances !== undefined) merged.asset_balances = frameData.asset_balances;
    changed.balances = true;
  }

  if (frameData.depth_by_symbol || frameData.depth_removed) {
    const nextDepth = Object.assign({}, merged.depth_by_symbol || {});
    if (frameData.depth_by_symbol) {
      Object.assign(nextDepth, frameData.depth_by_symbol);
    }
    if (Array.isArray(frameData.depth_removed)) {
      for (const sym of frameData.depth_removed) {
        delete nextDepth[sym];
      }
    }
    merged.depth_by_symbol = nextDepth;
    changed.depth = true;
  }

  if (frameData.latest_candles || frameData.candles_removed) {
    const nextCandles = Object.assign({}, merged.latest_candles || {});
    if (frameData.latest_candles) {
      Object.assign(nextCandles, frameData.latest_candles);
    }
    if (Array.isArray(frameData.candles_removed)) {
      for (const sym of frameData.candles_removed) {
        delete nextCandles[sym];
      }
    }
    merged.latest_candles = nextCandles;
    changed.candles = true;
  }

  if (frameData.positions !== undefined) {
    merged.positions = frameData.positions;
    changed.positions = true;
    changed.meta = true;
  }
  if (frameData.open_orders !== undefined) {
    merged.open_orders = frameData.open_orders;
    changed.orders = true;
    changed.meta = true;
  }
  if (frameData.signal_diagnostics !== undefined) {
    merged.signal_diagnostics = frameData.signal_diagnostics;
    changed.diagnostics = true;
  }
  if (frameData.screener !== undefined) {
    merged.screener = frameData.screener;
    changed.screener = true;
  }
  if (frameData.risk_guards !== undefined) {
    merged.risk_guards = frameData.risk_guards;
    changed.riskGuards = true;
  }
  if (frameData.system_resources !== undefined || frameData.ws_execution !== undefined) {
    if (frameData.system_resources !== undefined) merged.system_resources = frameData.system_resources;
    if (frameData.ws_execution !== undefined) merged.ws_execution = frameData.ws_execution;
    changed.resources = true;
  }

  if (Array.isArray(frameData.logs) && frameData.logs_reset) {
    merged.logs = frameData.logs.slice(-MAX_LOGS);
    state.lastLogSeq = Number(frameData.log_seq || state.lastLogSeq);
    changed.logs = true;
    changed.logsReset = true;
  } else if (Array.isArray(frameData.logs_append) && frameData.logs_append.length > 0) {
    const prevLogs = Array.isArray(merged.logs) ? merged.logs : [];
    const combined = prevLogs.concat(frameData.logs_append);
    merged.logs = combined.length > MAX_LOGS ? combined.slice(-MAX_LOGS) : combined;
    state.lastLogSeq = Number(
      frameData.log_seq || frameData.logs_append[frameData.logs_append.length - 1].seq || state.lastLogSeq
    );
    changed.logs = true;
  }

  if (frameData.kline_interval && frameData.kline_interval !== state.klineInterval) {
    state.klineInterval = frameData.kline_interval;
    changed.klineIntervalChanged = true;
  }
  if (frameData.config_version !== undefined && Number(frameData.config_version) !== state.configVersion) {
    state.configVersion = Number(frameData.config_version);
    if (frameData.config) {
      merged.config = frameData.config;
    }
    changed.configSynced = true;
  }

  state.lastSnapshot = merged;
  return changed;
}
