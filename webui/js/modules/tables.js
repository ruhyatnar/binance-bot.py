import { apiFetch } from "./api.js?v=13";
import { syncTradeMarkers } from "./chart.js?v=13";
import {
  escapeCsvCell,
  formatCompactUsd,
  formatDateTime,
  formatNumber,
  formatPrice,
  formatQty,
  formatSignedUsd,
  formatTimestamp,
} from "./format.js?v=13";
import { openStopsModal, showBanner, showToast } from "./modals.js?v=13";
import { dom, state } from "./state.js?v=13";
import { getChartPalette, getTheme, onThemeChange } from "./theme.js?v=13";

let lastAssetBalancesSig = null;
let lastPositionsSig = null;
let lastOrdersSig = null;
let lastDiagnosticsSig = null;
let lastScreenerSig = null;
let lastCircuitBannerSig = null;
let lastTapeSig = null;
let lastMetricsFetchAt = 0;

let renderedLogSeq = 0;
let renderedLogFilterKey = null;
let posLiveNodes = [];
let screenerTimerId = null;
let screenerVisBound = false;
let liveEquityThemeUnsub = null;
let liveEquityResizeObserver = null;
let liveEquityResizeRaf = null;
let liveEquityZeroLine = null;
let lastLiveEquityVal = 0;
let tradesMetricsReqSeq = 0;
let logsPinnedBottom = true;
let tapePinnedBottom = true;

const armedCloseTimers = new Map();
const armedDrawerCloseTimers = new Map();
const armedOrderCancelTimers = new Map();
const inFlightClosePositions = new Map();
const inFlightCancelOrders = new Map();

function clearArmedMap(map) {
  for (const entry of map.values()) {
    if (entry && entry.timerId) clearTimeout(entry.timerId);
  }
  map.clear();
}

const DIAGNOSTIC_REASON_LABELS = {
  depth_feed_stale: "Market-depth data is stale",
  gain_below_threshold: "Price gain is below the required threshold",
  invalid_book: "The order book data is invalid",
  mtf_unavailable: "Higher-timeframe data is not available",
  no_credentials: "Exchange credentials are not configured",
  open_rejected: "The entry order was rejected",
  paused: "The bot is paused",
  spread_too_wide: "The bid/ask spread is above the allowed limit",
  triggered: "Signal conditions passed",
  volume_too_low: "Trading volume is below the required level",
  waiting_for_depth: "Waiting for market-depth data",
  warmup_window_incomplete: "Signal history is still warming up",
};

function humanizeDiagnosticLabel(value) {
  const text = String(value || "").trim();
  return text.replace(/_/g, " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function statusBadgeVariant(value) {
  const s = String(value || "").trim().toUpperCase();
  if (["OPEN", "FILLED", "RUNNING", "ACTIVE"].includes(s)) return "badge-running";
  if (["NEW", "PARTIALLY_FILLED", "PENDING", "PENDING_ENTRY", "CLOSING", "EXITING"].includes(s)) {
    return "badge-warn";
  }
  if (["CANCELED", "CANCELLED", "REJECTED", "EXPIRED", "FAILED", "ERROR"].includes(s)) {
    return "badge-fail";
  }
  return "badge-muted";
}

function createBadgeCell(text, variant) {
  const td = document.createElement("td");
  if (!text || text === "--") {
    td.textContent = "--";
    return td;
  }
  const badge = document.createElement("span");
  badge.className = "badge " + variant;
  badge.textContent = text;
  td.appendChild(badge);
  return td;
}

function diagnosticFeedStatus(diagnostic) {
  const value = diagnostic && diagnostic.feed_status;
  return ["fresh", "stale", "waiting"].includes(value) ? value : "unknown";
}

function diagnosticFeedLabel(status) {
  if (status === "fresh") return "FEED LIVE";
  if (status === "stale") return "FEED STALE";
  if (status === "waiting") return "WAITING FOR FEED";
  return "FEED UNKNOWN";
}

function diagnosticFeedTitle(diagnostic, status) {
  const updatedAt = Number(diagnostic && diagnostic.market_data_updated_at);
  if (status === "stale" && Number.isFinite(updatedAt) && updatedAt > 0) {
    return `Last market-depth update: ${new Date(updatedAt * 1000).toLocaleString()}`;
  }
  if (status === "fresh") return "Market-depth data is within the freshness limit.";
  if (status === "waiting") return "No market-depth update has been received yet.";
  return "Market-depth freshness is unavailable.";
}

function diagnosticSignalLabel(status, triggered) {
  if (status === "stale") return "STALE DATA";
  if (status === "waiting") return "WAITING";
  if (status !== "fresh") return "UNKNOWN";
  return triggered ? "READY" : "BLOCKED";
}

function diagnosticReason(diagnostic, feedStatus) {
  if (feedStatus === "stale") return "Market-depth data is stale; new entries are paused.";
  if (feedStatus === "waiting") return "Waiting for a market-depth update.";
  if (feedStatus !== "fresh") return "Market-data freshness is unknown.";
  const reason = String((diagnostic && diagnostic.reason) || "").trim();
  return DIAGNOSTIC_REASON_LABELS[reason] || humanizeDiagnosticLabel(reason) || "Monitoring market data";
}

export function resetTableCaches() {
  lastAssetBalancesSig = null;
  lastPositionsSig = null;
  lastOrdersSig = null;
  lastDiagnosticsSig = null;
  lastScreenerSig = null;
  lastCircuitBannerSig = null;
  lastTapeSig = null;
  lastMetricsFetchAt = 0;
  renderedLogSeq = 0;
  renderedLogFilterKey = null;
  posLiveNodes = [];
  logsPinnedBottom = true;
  tapePinnedBottom = true;
  clearArmedMap(armedCloseTimers);
  clearArmedMap(armedDrawerCloseTimers);
  clearArmedMap(armedOrderCancelTimers);
  inFlightClosePositions.clear();
  inFlightCancelOrders.clear();
  syncScreenerCountdownTimer();
}

function disconnectLiveEquityResize() {
  if (liveEquityResizeRaf !== null) {
    if (typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(liveEquityResizeRaf);
    }
    liveEquityResizeRaf = null;
  }
  if (liveEquityResizeObserver) {
    try {
      liveEquityResizeObserver.disconnect();
    } catch {
      // ignore
    }
    liveEquityResizeObserver = null;
  }
}

function cleanupLiveEquityChart() {
  disconnectLiveEquityResize();
  if (typeof liveEquityThemeUnsub === "function") {
    liveEquityThemeUnsub();
    liveEquityThemeUnsub = null;
  }
  if (state.liveEquityChart) {
    try {
      state.liveEquityChart.remove();
    } catch {
      // ignore
    }
    state.liveEquityChart = null;
  }
  state.liveEquitySeries = null;
  liveEquityZeroLine = null;
  lastLiveEquityVal = 0;
  const eqEl = document.getElementById("live-equity-chart");
  if (eqEl) {
    eqEl.textContent = "";
    eqEl.classList.add("hidden");
  }
}

export function resetAnalyticsAndAuditViews() {
  ["an-sharpe", "an-sortino", "an-expectancy", "an-avg-win", "an-avg-loss", "an-trades-total"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) {
      el.classList.remove("positive", "negative");
      el.textContent = "--";
    }
  });
  const breakdownEl = document.getElementById("trades-exit-breakdown");
  if (breakdownEl) breakdownEl.textContent = "";
  cleanupLiveEquityChart();
  const tcaMeta = document.getElementById("tca-sample-meta");
  if (tcaMeta) tcaMeta.textContent = "0 filled orders";
  ["tca-mean-slip", "tca-p95-slip", "tca-maker-rate", "tca-latency", "tca-fee-drag", "tca-total-fees"].forEach(
    (id) => {
      const el = document.getElementById(id);
      if (el) el.textContent = "--";
    }
  );
  ["tca-by-symbol-body", "tca-by-type-body"].forEach((id) => {
    const tbody = document.getElementById(id);
    if (!tbody) return;
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 6;
    td.className = "empty-cell";
    td.textContent = "No TCA samples yet";
    tr.appendChild(td);
    tbody.replaceChildren(tr);
  });
  const auditMeta = document.getElementById("audit-orders-meta");
  if (auditMeta) auditMeta.textContent = "0 records";
  const auditBody = document.getElementById("audit-orders-body");
  if (auditBody) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 8;
    td.className = "empty-cell";
    td.textContent = "Click Refresh to load order audit trail";
    tr.appendChild(td);
    auditBody.replaceChildren(tr);
  }
}

export function getActiveBreakersList(guards) {
  const g = guards && typeof guards === "object" ? guards : null;
  if (!g) return [];
  if (Array.isArray(g.active_breakers)) return g.active_breakers;

  const list = [];
  if (g.daily_loss_breaker_active) {
    list.push({
      code: "daily_loss_circuit_breaker",
      label: "Daily Loss Circuit Breaker",
      severity: "critical",
      detail: "",
      reset_hint: "Resets at 00:00 UTC or raise daily_max_loss_usdt",
    });
  }
  if (g.rolling_drawdown_active) {
    list.push({
      code: "rolling_drawdown_limit",
      label: "Rolling Drawdown Limit",
      severity: "critical",
      detail: "",
      reset_hint: "Resets at 00:00 UTC or raise rolling_drawdown_limit_usdt",
    });
  }
  if (g.loss_streak_paused) {
    list.push({
      code: "loss_streak_pause",
      label: "Loss Streak Pause",
      severity: "critical",
      detail: "",
      reset_hint: "Auto-resumes when pause timer expires",
    });
  }
  if (g.btc_crash_active) {
    list.push({
      code: "btc_crash_guard",
      label: "BTC Crash Guard",
      severity: "critical",
      detail: "",
      reset_hint: "Auto-clears when BTC drawdown recovers",
    });
  }
  if (
    g.max_trades_reached ||
    (Number(g.max_trades_per_day) > 0 && Number(g.daily_entries) >= Number(g.max_trades_per_day))
  ) {
    list.push({
      code: "max_trades_per_day",
      label: "Daily Trade Limit",
      severity: "warning",
      detail: "",
      reset_hint: "Resets at 00:00 UTC or raise max_trades_per_day",
    });
  }
  if (g.in_utc_session === false) {
    list.push({
      code: "outside_utc_session_window",
      label: "Outside UTC Session",
      severity: "warning",
      detail: "",
      reset_hint: "Resumes at next UTC session window",
    });
  }
  return list;
}

function renderCircuitBreakerBanner(guards, onUnauthorized) {
  const banner = dom.circuitBreakerBanner;
  if (!banner) return;

  const activeBreakers = getActiveBreakersList(guards);
  if (!guards || typeof guards !== "object" || activeBreakers.length === 0) {
    if (lastCircuitBannerSig !== "hidden") {
      lastCircuitBannerSig = "hidden";
      banner.classList.add("hidden");
      banner.classList.remove("cb-critical", "cb-warning");
      if (dom.cbBreakerList) dom.cbBreakerList.replaceChildren();
    }
    return;
  }

  const hasCritical = activeBreakers.some(
    (b) => String((b && b.severity) || "").toLowerCase() === "critical"
  );
  const sig = JSON.stringify([hasCritical, activeBreakers]);
  if (sig === lastCircuitBannerSig) return;
  lastCircuitBannerSig = sig;

  banner.classList.remove("hidden", "cb-critical", "cb-warning");
  banner.classList.add(hasCritical ? "cb-critical" : "cb-warning");

  if (dom.cbBannerPill) {
    dom.cbBannerPill.textContent = hasCritical ? "CIRCUIT BREAKER ACTIVE" : "ENTRY GUARD ACTIVE";
  }
  if (dom.cbBannerTitle) {
    dom.cbBannerTitle.textContent =
      activeBreakers.length === 1
        ? `${activeBreakers[0].label || activeBreakers[0].code} — New entries paused`
        : `${activeBreakers.length} entry guards active — New entries paused`;
  }

  if (dom.cbBreakerList) {
    const frag = document.createDocumentFragment();
    for (const item of activeBreakers) {
      const chip = document.createElement("div");
      const sev = String((item && item.severity) || "warning").toLowerCase();
      chip.className = `cb-chip ${sev === "critical" ? "cb-chip-critical" : "cb-chip-warning"}`;

      const labelEl = document.createElement("span");
      labelEl.className = "cb-chip-label";
      labelEl.textContent = String((item && (item.label || item.code)) || "Guard");
      chip.appendChild(labelEl);

      if (item && item.detail) {
        const detailEl = document.createElement("span");
        detailEl.className = "cb-chip-detail";
        detailEl.textContent = String(item.detail);
        chip.appendChild(detailEl);
      }

      if (item && item.reset_hint) {
        chip.title = String(item.reset_hint);
        const hintEl = document.createElement("span");
        hintEl.className = "cb-chip-hint";
        hintEl.textContent = `(${String(item.reset_hint)})`;
        chip.appendChild(hintEl);
      }

      if (item && typeof item.code === "string" && item.code.startsWith("cusum_alpha_decay")) {
        const resetBtn = document.createElement("button");
        resetBtn.type = "button";
        resetBtn.className = "btn btn-ghost btn-xs";
        resetBtn.style.marginLeft = "8px";
        resetBtn.textContent = "Reset CUSUM";
        resetBtn.addEventListener("click", async () => {
          if (!state.token) return;
          resetBtn.disabled = true;
          try {
            await apiFetch(state.token, "/api/v1/risk/cusum/reset", { method: "POST" });
            showToast("CUSUM alpha-decay monitor reset", "success");
          } catch (err) {
            if (err && err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
              onUnauthorized();
            } else {
              showBanner("CUSUM reset failed: " + err.message, "error");
            }
          } finally {
            resetBtn.disabled = !state.token;
          }
        });
        chip.appendChild(resetBtn);
      }

      frag.appendChild(chip);
    }
    dom.cbBreakerList.replaceChildren(frag);
  }
}

export function renderAssetBalances(assetBalances, positions) {
  if (!dom.assetBalances) return;
  const openBases = new Set();
  if (Array.isArray(positions)) {
    for (let i = 0; i < positions.length; i++) {
      const sym = String((positions[i] && positions[i].symbol) || "");
      const base = sym.replace(/(USDT|USDC|BUSD|FDUSD|BTC|ETH)$/i, "");
      if (base) openBases.add(base.toUpperCase());
    }
  }
  const sig = JSON.stringify([assetBalances || null, Array.from(openBases).sort()]);
  if (sig === lastAssetBalancesSig) return;
  lastAssetBalancesSig = sig;

  const frag = document.createDocumentFragment();
  const quoteAssets = new Set(["USDT", "USDC", "BUSD", "FDUSD", "TUSD", "DAI"]);
  if (assetBalances && typeof assetBalances === "object") {
    const entries = Object.entries(assetBalances);
    for (let i = 0; i < entries.length; i++) {
      const asset = entries[i][0];
      const qty = Number(entries[i][1]);
      if (!Number.isFinite(qty) || qty <= 0) continue;
      const chip = document.createElement("span");
      chip.className = "asset-chip";
      chip.textContent = asset + ": " + formatQty(qty);
      const upperAsset = String(asset).toUpperCase();
      if (!quoteAssets.has(upperAsset) && !openBases.has(upperAsset)) {
        const orphanBadge = document.createElement("span");
        orphanBadge.className = "badge-orphan";
        orphanBadge.textContent = "Orphan";
        orphanBadge.title = "Asset has no matching open position";
        chip.appendChild(orphanBadge);
      }
      frag.appendChild(chip);
    }
  }
  dom.assetBalances.replaceChildren(frag);
}

export function updatePositionsLivePnl(depthBySymbol) {
  const depth = depthBySymbol || (state.lastSnapshot && state.lastSnapshot.depth_by_symbol) || {};
  for (const node of posLiveNodes) {
    const book = depth[node.symbol];
    const markPx = Number(book?.best_bid) || Number(book?.mid_price);
    if (!Number.isFinite(markPx) || markPx <= 0 || !Number.isFinite(node.entry) || node.entry <= 0) {
      if (node.pnlEl.textContent !== "--") node.pnlEl.textContent = "--";
      continue;
    }
    const fee = Number.isFinite(node.entryFee) ? node.entryFee : 0;
    const pnlUsdt = (markPx - node.entry) * node.qty - fee;
    const costBasis = node.entry * node.qty;
    const pnlPct = costBasis > 0 ? (pnlUsdt / costBasis) * 100 : ((markPx - node.entry) / node.entry) * 100;
    const signPct = pnlPct > 0 ? "+" : "";
    const usdStr = (pnlUsdt > 0 ? "+" : "") + formatSignedUsd(pnlUsdt, 2);
    const nextText = `${usdStr} (${signPct}${pnlPct.toFixed(2)}%)`;
    if (node.pnlEl.textContent !== nextText) {
      node.pnlEl.textContent = nextText;
      node.pnlEl.classList.remove("positive", "negative");
      if (pnlUsdt > 0) node.pnlEl.classList.add("positive");
      else if (pnlUsdt < 0) node.pnlEl.classList.add("negative");
    }
    if (node.barFillEl && Number.isFinite(node.sl) && Number.isFinite(node.tp) && node.tp > node.sl) {
      const ratio = Math.max(0, Math.min(1, (markPx - node.sl) / (node.tp - node.sl)));
      const widthPct = (ratio * 100).toFixed(1) + "%";
      if (node.barFillEl.style.width !== widthPct) {
        node.barFillEl.style.width = widthPct;
      }
    }
  }
}

export function renderPositions(positions, onUnauthorized) {
  if (!dom.positionsBody) return;
  const list = Array.isArray(positions) ? positions : [];
  const activeEl = document.activeElement;
  if (
    state.expandedPositionId !== null &&
    activeEl &&
    dom.positionsBody.contains(activeEl) &&
    activeEl.tagName === "INPUT" &&
    list.some((p) => p && p.id === state.expandedPositionId)
  ) {
    // Do not tear down the active inline stops form while the operator is typing.
    updatePositionsLivePnl();
    return;
  }
  const sig = JSON.stringify([state.expandedPositionId, state.token ? 1 : 0, list]);
  if (sig === lastPositionsSig) return;
  lastPositionsSig = sig;
  posLiveNodes = [];

  if (list.length === 0) {
    state.expandedPositionId = null;
    state.posDraftStops.clear();
    clearArmedMap(armedCloseTimers);
    clearArmedMap(armedDrawerCloseTimers);
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 10;
    td.className = "empty-cell";
    td.textContent = "No active positions";
    tr.appendChild(td);
    dom.positionsBody.replaceChildren(tr);
    return;
  }

  const requestClosePosition = async (pos, closeBtn = null, defaultLabel = "Close") => {
    if (!state.token || pos.id == null) return;
    const posKey = String(pos.id);
    inFlightClosePositions.set(posKey, { closeBtn, defaultLabel });
    if (closeBtn) closeBtn.disabled = true;
    try {
      await apiFetch(state.token, "/api/v1/positions/" + encodeURIComponent(pos.id) + "/close", {
        method: "POST",
      });
      state.expandedPositionId = null;
      state.posDraftStops.delete(pos.id);
      const closeEntry = armedCloseTimers.get(posKey);
      if (closeEntry) {
        clearTimeout(closeEntry.timerId);
        armedCloseTimers.delete(posKey);
      }
      const drawerEntry = armedDrawerCloseTimers.get(posKey);
      if (drawerEntry) {
        clearTimeout(drawerEntry.timerId);
        armedDrawerCloseTimers.delete(posKey);
      }
      lastPositionsSig = null;
      showBanner("Position #" + pos.id + " close requested.", "success");
      showToast("Close requested for #" + pos.id, "success");
      maybeRefreshMetricsAndTrades(true, onUnauthorized);
    } catch (err) {
      if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
        onUnauthorized();
      } else {
        showBanner("Failed to close position: " + err.message, "error");
      }
    } finally {
      const flight = inFlightClosePositions.get(posKey);
      inFlightClosePositions.delete(posKey);
      const targets = [
        { btn: closeBtn, label: defaultLabel },
        flight && flight.closeBtn && flight.closeBtn !== closeBtn ? { btn: flight.closeBtn, label: "Close" } : null,
        flight && flight.drawerClose && flight.drawerClose !== closeBtn
          ? { btn: flight.drawerClose, label: "Market Close" }
          : null,
      ].filter(Boolean);
      const symLabel = String(pos.symbol || "--").toUpperCase();
      for (const t of targets) {
        t.btn.disabled = !state.token;
        if (t.btn.textContent === "Closing...") {
          t.btn.textContent = t.label;
          t.btn.setAttribute("aria-label", `${t.label} position #${pos.id} (${symLabel})`);
        }
      }
    }
  };

  const frag = document.createDocumentFragment();
  for (let i = 0; i < list.length; i++) {
    const pos = list[i] || {};
    const posId = pos.id;
    const sym = String(pos.symbol || "--").toUpperCase();
    const isExpanded = posId !== undefined && posId !== null && state.expandedPositionId === posId;

    const tr = document.createElement("tr");
    tr.className = "pos-row" + (isExpanded ? " is-expanded" : "");
    tr.tabIndex = 0;
    tr.setAttribute("aria-expanded", String(isExpanded));
    const toggleExpand = () => {
      state.expandedPositionId = isExpanded ? null : posId;
      lastPositionsSig = null;
      renderPositions(list, onUnauthorized);
    };
    tr.addEventListener("click", (ev) => {
      if (ev.target && ev.target.closest("button")) return;
      toggleExpand();
    });
    tr.addEventListener("keydown", (ev) => {
      if (ev.target && ev.target.closest("button")) return;
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        toggleExpand();
      }
    });

    const leadCells = [
      { text: posId !== undefined && posId !== null ? String(posId) : "--" },
      { text: sym },
      { text: formatPrice(pos.entry_price), num: true },
      { text: formatQty(pos.quantity), num: true },
    ];
    for (const c of leadCells) {
      const td = document.createElement("td");
      if (c.num) td.className = "num";
      td.textContent = c.text;
      tr.appendChild(td);
    }

    // Real-time Unrealized PnL + mini SL..TP bracket progress bar
    const unrTd = document.createElement("td");
    unrTd.className = "num pos-unr-cell";
    const pnlEl = document.createElement("div");
    pnlEl.className = "pos-unr-val";
    pnlEl.textContent = "--";
    const track = document.createElement("div");
    track.className = "pos-bracket-track";
    track.setAttribute("aria-hidden", "true");
    const fill = document.createElement("div");
    fill.className = "pos-bracket-fill";
    track.appendChild(fill);
    unrTd.append(pnlEl, track);
    tr.appendChild(unrTd);

    posLiveNodes.push({
      symbol: sym,
      entry: Number(pos.entry_price),
      qty: Number(pos.quantity),
      entryFee: Number(pos.entry_fee_usdt || 0),
      sl: Number(pos.stop_loss_price),
      tp: Number(pos.take_profit_price),
      pnlEl,
      barFillEl: fill,
    });

    const trailCells = [
      { text: formatPrice(pos.high_water_mark), num: true },
      { text: formatPrice(pos.stop_loss_price), num: true },
      { text: formatPrice(pos.take_profit_price), num: true },
    ];
    for (const c of trailCells) {
      const td = document.createElement("td");
      if (c.num) td.className = "num";
      td.textContent = c.text;
      tr.appendChild(td);
    }
    const statusText = pos.status ? String(pos.status) : "--";
    tr.appendChild(createBadgeCell(statusText, statusBadgeVariant(statusText)));

    const actionTd = document.createElement("td");
    const actionGroup = document.createElement("div");
    actionGroup.className = "action-group";

    const posKey = posId !== undefined && posId !== null ? String(posId) : "";
    const posTargetLabel = posKey ? `position #${posKey} (${sym})` : sym;
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "btn btn-panic btn-xs";
    const flightEntry = posKey ? inFlightClosePositions.get(posKey) : null;
    if (flightEntry) {
      closeBtn.dataset.armed = "0";
      closeBtn.textContent = "Closing...";
      closeBtn.setAttribute("aria-label", `Closing ${posTargetLabel}`);
      closeBtn.disabled = true;
      flightEntry.closeBtn = closeBtn;
    } else {
      closeBtn.disabled = !state.token || posId === undefined || posId === null;
      const existingCloseArmed = posKey ? armedCloseTimers.get(posKey) : null;
      if (existingCloseArmed && existingCloseArmed.expiresAt > Date.now()) {
        closeBtn.dataset.armed = "1";
        closeBtn.textContent = "Confirm?";
        closeBtn.setAttribute("aria-label", `Confirm close ${posTargetLabel}`);
        existingCloseArmed.btn = closeBtn;
      } else {
        if (posKey && existingCloseArmed) armedCloseTimers.delete(posKey);
        closeBtn.dataset.armed = "0";
        closeBtn.textContent = "Close";
        closeBtn.setAttribute("aria-label", `Close ${posTargetLabel}`);
      }
    }
    closeBtn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      if (!state.token || posId == null) return;
      const armed = armedCloseTimers.get(posKey);
      if (armed && armed.expiresAt > Date.now()) {
        clearTimeout(armed.timerId);
        armedCloseTimers.delete(posKey);
        closeBtn.dataset.armed = "0";
        closeBtn.textContent = "Closing...";
        closeBtn.setAttribute("aria-label", `Closing ${posTargetLabel}`);
        closeBtn.disabled = true;
        requestClosePosition(pos, closeBtn, "Close");
        return;
      }
      if (armed) clearTimeout(armed.timerId);
      closeBtn.dataset.armed = "1";
      closeBtn.textContent = "Confirm?";
      closeBtn.setAttribute("aria-label", `Confirm close ${posTargetLabel}`);
      const timerId = setTimeout(() => {
        const cur = armedCloseTimers.get(posKey);
        armedCloseTimers.delete(posKey);
        if (cur && cur.btn && cur.btn.isConnected && !cur.btn.disabled) {
          cur.btn.dataset.armed = "0";
          cur.btn.textContent = "Close";
          cur.btn.setAttribute("aria-label", `Close ${posTargetLabel}`);
        }
      }, 4000);
      armedCloseTimers.set(posKey, { expiresAt: Date.now() + 4000, timerId, btn: closeBtn });
    });

    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "btn btn-ghost btn-xs";
    editBtn.textContent = "Edit SL/TP";
    editBtn.setAttribute("aria-label", `Edit SL/TP for ${posTargetLabel}`);
    editBtn.disabled = !state.token || posId === undefined || posId === null;
    editBtn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      if (!state.token || posId === undefined || posId === null) return;
      openStopsModal(pos);
    });

    actionGroup.appendChild(closeBtn);
    actionGroup.appendChild(editBtn);
    actionTd.appendChild(actionGroup);
    tr.appendChild(actionTd);
    frag.appendChild(tr);

    if (isExpanded) {
      const drawerTr = document.createElement("tr");
      drawerTr.className = "pos-inline-drawer";
      const drawerTd = document.createElement("td");
      drawerTd.colSpan = 10;

      const wrap = document.createElement("div");
      wrap.className = "pos-drawer-inner";

      const form = document.createElement("form");
      form.className = "pos-drawer-form";
      const draft = state.posDraftStops.get(posId) || {};
      const slLabel = document.createElement("label");
      slLabel.textContent = "SL ";
      const slIn = document.createElement("input");
      slIn.type = "number";
      slIn.step = "any";
      slIn.min = "0";
      slIn.placeholder = "Stop Loss";
      slIn.setAttribute("aria-label", `Stop Loss price for ${posTargetLabel}`);
      slIn.value =
        draft.sl !== undefined
          ? draft.sl
          : pos.stop_loss_price != null
            ? String(pos.stop_loss_price)
            : "";
      slIn.addEventListener("input", () => {
        const cur = state.posDraftStops.get(posId) || {};
        cur.sl = slIn.value;
        state.posDraftStops.set(posId, cur);
      });
      slLabel.appendChild(slIn);

      const tpLabel = document.createElement("label");
      tpLabel.textContent = "TP ";
      const tpIn = document.createElement("input");
      tpIn.type = "number";
      tpIn.step = "any";
      tpIn.min = "0";
      tpIn.placeholder = "Take Profit";
      tpIn.setAttribute("aria-label", `Take Profit price for ${posTargetLabel}`);
      tpIn.value =
        draft.tp !== undefined
          ? draft.tp
          : pos.take_profit_price != null
            ? String(pos.take_profit_price)
            : "";
      tpIn.addEventListener("input", () => {
        const cur = state.posDraftStops.get(posId) || {};
        cur.tp = tpIn.value;
        state.posDraftStops.set(posId, cur);
      });
      tpLabel.appendChild(tpIn);

      const saveBtn = document.createElement("button");
      saveBtn.type = "submit";
      saveBtn.className = "btn btn-primary btn-xs";
      saveBtn.textContent = "Apply SL/TP";
      saveBtn.disabled = !state.token;

      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (!state.token || posId == null) return;
        const body = {};
        if (slIn.value.trim()) {
          const slVal = Number(slIn.value);
          if (!Number.isFinite(slVal) || slVal <= 0) {
            showBanner("Stop Loss must be a positive number.", "warn");
            return;
          }
          body.stop_loss_price = slVal;
        }
        if (tpIn.value.trim()) {
          const tpVal = Number(tpIn.value);
          if (!Number.isFinite(tpVal) || tpVal <= 0) {
            showBanner("Take Profit must be a positive number.", "warn");
            return;
          }
          body.take_profit_price = tpVal;
        }
        if (!Object.keys(body).length) return;
        saveBtn.disabled = true;
        try {
          await apiFetch(state.token, "/api/v1/positions/" + encodeURIComponent(posId) + "/stops", {
            method: "PATCH",
            body: JSON.stringify(body),
          });
          state.posDraftStops.delete(posId);
          showToast(`Updated SL/TP for #${posId}`, "success");
        } catch (err) {
          if (err && err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
            onUnauthorized();
          } else {
            showBanner("Failed to update SL/TP: " + err.message, "error");
          }
        } finally {
          saveBtn.disabled = !state.token;
        }
      });

      form.append(slLabel, tpLabel, saveBtn);

      const metaDiv = document.createElement("div");
      metaDiv.className = "pos-drawer-meta num";
      let gridDone = 0;
      try {
        const parsedSteps = pos.executed_grid_steps_json ? JSON.parse(pos.executed_grid_steps_json) : [];
        if (Array.isArray(parsedSteps)) gridDone = parsedSteps.length;
      } catch {
        gridDone = 0;
      }
      metaDiv.textContent = `Group: ${pos.trade_group_id || "—"} · Grid steps filled: ${gridDone}`;

      const drawerClose = document.createElement("button");
      drawerClose.type = "button";
      drawerClose.className = "btn btn-panic btn-xs";
      const drawerFlight = posKey ? inFlightClosePositions.get(posKey) : null;
      if (drawerFlight) {
        drawerClose.textContent = "Closing...";
        drawerClose.setAttribute("aria-label", `Closing ${posTargetLabel}`);
        drawerClose.disabled = true;
        drawerFlight.drawerClose = drawerClose;
      } else {
        drawerClose.disabled = !state.token;
        const existingDrawerArmed = posKey ? armedDrawerCloseTimers.get(posKey) : null;
        if (existingDrawerArmed && existingDrawerArmed.expiresAt > Date.now()) {
          drawerClose.textContent = "Confirm Close?";
          drawerClose.setAttribute("aria-label", `Confirm market close ${posTargetLabel}`);
          drawerClose.classList.add("is-confirming");
          existingDrawerArmed.btn = drawerClose;
        } else {
          if (posKey && existingDrawerArmed) armedDrawerCloseTimers.delete(posKey);
          drawerClose.textContent = "Market Close";
          drawerClose.setAttribute("aria-label", `Market close ${posTargetLabel}`);
        }
      }
      drawerClose.addEventListener("click", () => {
        const armed = armedDrawerCloseTimers.get(posKey);
        if (!armed || armed.expiresAt <= Date.now()) {
          if (armed) clearTimeout(armed.timerId);
          drawerClose.textContent = "Confirm Close?";
          drawerClose.setAttribute("aria-label", `Confirm market close ${posTargetLabel}`);
          drawerClose.classList.add("is-confirming");
          const timerId = setTimeout(() => {
            const cur = armedDrawerCloseTimers.get(posKey);
            armedDrawerCloseTimers.delete(posKey);
            if (cur && cur.btn && cur.btn.isConnected && !cur.btn.disabled) {
              cur.btn.textContent = "Market Close";
              cur.btn.setAttribute("aria-label", `Market close ${posTargetLabel}`);
              cur.btn.classList.remove("is-confirming");
            }
          }, 5000);
          armedDrawerCloseTimers.set(posKey, { expiresAt: Date.now() + 5000, timerId, btn: drawerClose });
          return;
        }
        clearTimeout(armed.timerId);
        armedDrawerCloseTimers.delete(posKey);
        drawerClose.textContent = "Closing...";
        drawerClose.setAttribute("aria-label", `Closing ${posTargetLabel}`);
        drawerClose.classList.remove("is-confirming");
        requestClosePosition(pos, drawerClose, "Market Close");
      });

      wrap.append(form, metaDiv, drawerClose);
      drawerTd.appendChild(wrap);
      drawerTr.appendChild(drawerTd);
      frag.appendChild(drawerTr);
    }
  }
  dom.positionsBody.replaceChildren(frag);
  updatePositionsLivePnl();
}

export function renderOpenOrders(openOrders, onUnauthorized) {
  if (!dom.ordersBody) return;
  const list = Array.isArray(openOrders) ? openOrders : [];
  const sig = JSON.stringify(list);
  if (sig === lastOrdersSig) return;
  lastOrdersSig = sig;

  if (dom.openOrdersMeta) dom.openOrdersMeta.textContent = list.length + " open";

  if (list.length === 0) {
    clearArmedMap(armedOrderCancelTimers);
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 8;
    td.className = "empty-cell";
    td.textContent = "No open orders";
    tr.appendChild(td);
    dom.ordersBody.replaceChildren(tr);
    return;
  }

  const frag = document.createDocumentFragment();
  for (let i = 0; i < list.length; i++) {
    const ord = list[i] || {};
    const tr = document.createElement("tr");

    const sideText = String(ord.side ?? "--");
    const sideUpper = sideText.toUpperCase();
    const ordStatusText = String(ord.status ?? "--");
    const cells = [
      { text: String(ord.orderId ?? ord.order_id ?? ord.id ?? "--") },
      { text: String(ord.symbol ?? "--") },
      { badge: sideText, variant: sideUpper === "BUY" ? "badge-running" : sideUpper === "SELL" ? "badge-danger" : "badge-muted" },
      { text: String(ord.type ?? "--") },
      { text: formatPrice(ord.price), num: true },
      { text: formatQty(ord.origQty ?? ord.quantity ?? ord.qty), num: true },
      { badge: ordStatusText, variant: statusBadgeVariant(ordStatusText) },
    ];

    for (let j = 0; j < cells.length; j++) {
      if (cells[j].badge !== undefined) {
        tr.appendChild(createBadgeCell(cells[j].badge, cells[j].variant));
        continue;
      }
      const td = document.createElement("td");
      if (cells[j].num) td.className = "num";
      td.textContent = cells[j].text;
      tr.appendChild(td);
    }

    const ordId = ord.orderId ?? ord.order_id ?? ord.id;
    const ordSymbol = ord.symbol;
    const ordKey = ordSymbol && ordId !== undefined && ordId !== null ? `${ordSymbol}:${ordId}` : "";
    const ordTargetLabel = ordKey ? `order ${ordId} (${ordSymbol})` : "order";
    const actionTd = document.createElement("td");
    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.className = "btn btn-panic btn-xs";
    const cancelFlight = ordKey ? inFlightCancelOrders.get(ordKey) : null;
    if (cancelFlight) {
      cancelBtn.dataset.armed = "0";
      cancelBtn.textContent = "Canceling...";
      cancelBtn.setAttribute("aria-label", `Canceling ${ordTargetLabel}`);
      cancelBtn.disabled = true;
      inFlightCancelOrders.set(ordKey, cancelBtn);
    } else {
      cancelBtn.disabled = !state.token || ordId === undefined || ordId === null || !ordSymbol;
      const existingCancelArmed = ordKey ? armedOrderCancelTimers.get(ordKey) : null;
      if (existingCancelArmed && existingCancelArmed.expiresAt > Date.now()) {
        cancelBtn.dataset.armed = "1";
        cancelBtn.textContent = "Confirm?";
        cancelBtn.setAttribute("aria-label", `Confirm cancel ${ordTargetLabel}`);
        existingCancelArmed.btn = cancelBtn;
      } else {
        if (ordKey && existingCancelArmed) armedOrderCancelTimers.delete(ordKey);
        cancelBtn.dataset.armed = "0";
        cancelBtn.textContent = "Cancel";
        cancelBtn.setAttribute("aria-label", `Cancel ${ordTargetLabel}`);
      }
    }
    cancelBtn.addEventListener("click", async () => {
      if (!state.token || ordId === undefined || ordId === null || !ordSymbol) return;
      const armed = armedOrderCancelTimers.get(ordKey);
      if (!armed || armed.expiresAt <= Date.now()) {
        if (armed) clearTimeout(armed.timerId);
        cancelBtn.dataset.armed = "1";
        cancelBtn.textContent = "Confirm?";
        cancelBtn.setAttribute("aria-label", `Confirm cancel ${ordTargetLabel}`);
        const timerId = setTimeout(() => {
          const cur = armedOrderCancelTimers.get(ordKey);
          armedOrderCancelTimers.delete(ordKey);
          if (cur && cur.btn && cur.btn.isConnected && !cur.btn.disabled) {
            cur.btn.dataset.armed = "0";
            cur.btn.textContent = "Cancel";
            cur.btn.setAttribute("aria-label", `Cancel ${ordTargetLabel}`);
          }
        }, 4000);
        armedOrderCancelTimers.set(ordKey, { expiresAt: Date.now() + 4000, timerId, btn: cancelBtn });
        return;
      }
      clearTimeout(armed.timerId);
      armedOrderCancelTimers.delete(ordKey);
      cancelBtn.dataset.armed = "0";
      cancelBtn.disabled = true;
      cancelBtn.textContent = "Canceling...";
      cancelBtn.setAttribute("aria-label", `Canceling ${ordTargetLabel}`);
      if (ordKey) inFlightCancelOrders.set(ordKey, cancelBtn);
      try {
        await apiFetch(
          state.token,
          "/api/v1/orders/" + encodeURIComponent(ordSymbol) + "/" + encodeURIComponent(ordId),
          { method: "DELETE" }
        );
        if (ordKey) inFlightCancelOrders.delete(ordKey);
        lastOrdersSig = null;
        showBanner("Order " + ordId + " cancellation requested.", "success");
        showToast("Order " + ordId + " canceled", "success");
      } catch (err) {
        const curBtn = (ordKey && inFlightCancelOrders.get(ordKey)) || cancelBtn;
        if (ordKey) inFlightCancelOrders.delete(ordKey);
        if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
          onUnauthorized();
        } else {
          showBanner("Failed to cancel order: " + err.message, "error");
          for (const b of [cancelBtn, curBtn]) {
            if (!b) continue;
            b.dataset.armed = "0";
            b.textContent = "Cancel";
            b.setAttribute("aria-label", `Cancel ${ordTargetLabel}`);
            b.disabled = !state.token;
          }
        }
      }
    });
    actionTd.appendChild(cancelBtn);
    tr.appendChild(actionTd);
    frag.appendChild(tr);
  }
  dom.ordersBody.replaceChildren(frag);
}

export function renderSignalDiagnostics(diagnostics, onSelectSymbol) {
  const tbody = document.getElementById("signal-diagnostics-body");
  const cardsEl = document.getElementById("signal-diagnostics-cards");
  const meta = document.getElementById("signal-diagnostics-meta");
  if (!tbody && !cardsEl) return;

  const entries =
    diagnostics && typeof diagnostics === "object"
      ? Object.entries(diagnostics).sort((a, b) => a[0].localeCompare(b[0]))
      : [];

  // Normalize signature without updated_at timestamp noise when metrics are identical
  const sig = JSON.stringify([
    state.selectedSymbol,
    entries.map(([sym, d]) => [
      sym,
      Boolean(d && d.triggered),
      (d && d.reason) || "-",
      diagnosticFeedStatus(d),
      typeof (d && d.gain_pct) === "number" ? d.gain_pct.toFixed(2) : "0.00",
      typeof (d && d.vol_ratio) === "number" ? d.vol_ratio.toFixed(2) : "0.00",
      typeof (d && d.spread_pct) === "number" ? d.spread_pct.toFixed(3) : "0.000",
      (d && d.checks) || [],
    ]),
  ]);
  if (sig === lastDiagnosticsSig) return;
  lastDiagnosticsSig = sig;

  if (meta) {
    meta.textContent = `${entries.length} symbol${entries.length === 1 ? "" : "s"}`;
  }

  if (cardsEl) {
    cardsEl.textContent = "";
    if (entries.length === 0) {
      const emptyCard = document.createElement("div");
      emptyCard.className = "diag-card-empty muted";
      emptyCard.textContent = "No signal diagnostics yet";
      cardsEl.appendChild(emptyCard);
    } else {
      const cFrag = document.createDocumentFragment();
      for (const [symbol, diag] of entries) {
        const d = diag || {};
        const isTriggered = Boolean(d.triggered);
        const feedStatus = diagnosticFeedStatus(d);
        const card = document.createElement("div");
        card.className =
          "diag-gate-card" +
          (isTriggered && feedStatus === "fresh" ? " is-triggered" : "") +
          (symbol === state.selectedSymbol ? " is-selected" : "");
        card.tabIndex = 0;
        card.setAttribute("role", "button");
        card.setAttribute("aria-pressed", String(symbol === state.selectedSymbol));
        card.addEventListener("click", () => {
          if (typeof onSelectSymbol === "function") onSelectSymbol(symbol);
        });
        card.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            if (typeof onSelectSymbol === "function") onSelectSymbol(symbol);
          }
        });

        const top = document.createElement("div");
        top.className = "diag-card-top";
        const symTitle = document.createElement("strong");
        symTitle.textContent = symbol;
        const statusGroup = document.createElement("span");
        statusGroup.className = "diag-status-group";
        const badge = document.createElement("span");
        badge.className = `diag-badge ${isTriggered && feedStatus === "fresh" ? "diag-triggered" : "diag-blocked"}`;
        badge.textContent = diagnosticSignalLabel(feedStatus, isTriggered);
        const feedBadge = document.createElement("span");
        feedBadge.className = `diag-feed-badge diag-feed-${feedStatus}`;
        feedBadge.textContent = diagnosticFeedLabel(feedStatus);
        feedBadge.title = diagnosticFeedTitle(d, feedStatus);
        statusGroup.append(badge, feedBadge);
        top.append(symTitle, statusGroup);

        const reasonEl = document.createElement("div");
        reasonEl.className = "diag-card-reason";
        reasonEl.textContent = diagnosticReason(d, feedStatus);

        const statsEl = document.createElement("div");
        statsEl.className = "diag-card-stats num";
        const gTxt = typeof d.gain_pct === "number" ? `${d.gain_pct >= 0 ? "+" : ""}${d.gain_pct.toFixed(2)}%` : "0.00%";
        const vTxt = typeof d.vol_ratio === "number" ? `${d.vol_ratio.toFixed(2)}x` : "0.00x";
        const sTxt = typeof d.spread_pct === "number" ? `${d.spread_pct.toFixed(3)}%` : "0.000%";
        statsEl.textContent = `Gain ${gTxt} · Vol ${vTxt} · Spd ${sTxt}`;

        const pillsWrap = document.createElement("div");
        pillsWrap.className = "diag-checks";
        const checks = Array.isArray(d.checks) ? d.checks : [];
        for (const chk of checks) {
          const isObj = chk && typeof chk === "object";
          const name = humanizeDiagnosticLabel(isObj ? chk.label || chk.name || chk.gate || "gate" : chk);
          const passed = isObj ? Boolean(chk.passed ?? chk.ok) : true;
          const badgeEl = document.createElement("span");
          badgeEl.className = `diag-check-badge ${passed ? "diag-check-ok" : "diag-check-fail"}`;
          badgeEl.textContent = `${name}: ${passed ? "PASS" : "BLOCKED"}`;
          if (isObj && chk.detail) badgeEl.title = String(chk.detail);
          pillsWrap.appendChild(badgeEl);
        }

        card.append(top, reasonEl, statsEl, pillsWrap);
        cFrag.appendChild(card);
      }
      cardsEl.appendChild(cFrag);
    }
  }

  if (!tbody) return;
  if (entries.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 7;
    td.className = "empty-cell";
    td.textContent = "No signal diagnostics yet";
    tr.appendChild(td);
    tbody.replaceChildren(tr);
    return;
  }

  const frag = document.createDocumentFragment();
  for (const [symbol, diag] of entries) {
    const d = diag || {};
    const feedStatus = diagnosticFeedStatus(d);
    const tr = document.createElement("tr");
    tr.className = "diag-row" + (symbol === state.selectedSymbol ? " is-selected" : "");
    tr.tabIndex = 0;
    tr.setAttribute("role", "button");
    tr.setAttribute("aria-pressed", String(symbol === state.selectedSymbol));
    tr.addEventListener("click", () => {
      if (typeof onSelectSymbol === "function") onSelectSymbol(symbol);
    });
    tr.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        if (typeof onSelectSymbol === "function") onSelectSymbol(symbol);
      }
    });

    const symTd = document.createElement("td");
    symTd.textContent = symbol;
    tr.appendChild(symTd);

    const statusTd = document.createElement("td");
    const isTriggered = Boolean(d.triggered);
    const statusGroup = document.createElement("span");
    statusGroup.className = "diag-status-group";
    const badge = document.createElement("span");
    badge.className = `diag-badge ${isTriggered && feedStatus === "fresh" ? "diag-triggered" : "diag-blocked"}`;
    badge.textContent = diagnosticSignalLabel(feedStatus, isTriggered);
    const feedBadge = document.createElement("span");
    feedBadge.className = `diag-feed-badge diag-feed-${feedStatus}`;
    feedBadge.textContent = diagnosticFeedLabel(feedStatus);
    feedBadge.title = diagnosticFeedTitle(d, feedStatus);
    statusGroup.append(badge, feedBadge);
    statusTd.appendChild(statusGroup);
    tr.appendChild(statusTd);

    const reasonTd = document.createElement("td");
    reasonTd.textContent = diagnosticReason(d, feedStatus);
    tr.appendChild(reasonTd);

    const gainTd = document.createElement("td");
    gainTd.className = "num";
    gainTd.textContent = typeof d.gain_pct === "number" ? d.gain_pct.toFixed(2) : "0.00";
    tr.appendChild(gainTd);

    const volTd = document.createElement("td");
    volTd.className = "num";
    volTd.textContent = typeof d.vol_ratio === "number" ? d.vol_ratio.toFixed(2) : "0.00";
    tr.appendChild(volTd);

    const spreadTd = document.createElement("td");
    spreadTd.className = "num";
    spreadTd.textContent = typeof d.spread_pct === "number" ? d.spread_pct.toFixed(3) : "0.000";
    tr.appendChild(spreadTd);

    const checksTd = document.createElement("td");
    const checksWrap = document.createElement("div");
    checksWrap.className = "diag-checks";
    const checks = Array.isArray(d.checks) ? d.checks : [];
    if (checks.length === 0) {
      checksWrap.textContent = "-";
    } else {
      for (const chk of checks) {
        const isObj = chk && typeof chk === "object";
        const name = humanizeDiagnosticLabel(isObj ? chk.label || chk.name || chk.gate || "gate" : chk);
        const passed = isObj ? Boolean(chk.passed ?? chk.ok) : true;
        const badgeEl = document.createElement("span");
        badgeEl.className = `diag-check-badge ${passed ? "diag-check-ok" : "diag-check-fail"}`;
        badgeEl.textContent = `${name}: ${passed ? "PASS" : "BLOCKED"}`;
        if (isObj && chk.detail) badgeEl.title = String(chk.detail);
        checksWrap.appendChild(badgeEl);
      }
    }
    checksTd.appendChild(checksWrap);
    tr.appendChild(checksTd);
    frag.appendChild(tr);
  }
  tbody.replaceChildren(frag);
}

export function renderRiskGuards(guards, onUnauthorized) {
  renderCircuitBreakerBanner(guards, onUnauthorized);

  const g = guards && typeof guards === "object" ? guards : {};
  const dailyLossEl = document.getElementById("rg-daily-loss");
  const rollingDdEl = document.getElementById("rg-rolling-dd");
  const dailyEl = document.getElementById("rg-daily-entries");
  const streakEl = document.getElementById("rg-loss-streak");
  const quarEl = document.getElementById("rg-quarantined");
  const btcEl = document.getElementById("rg-btc-guard");
  const utcEl = document.getElementById("rg-utc-session");

  function setRg(el, text, cls) {
    if (!el) return;
    el.classList.remove("rg-ok", "rg-warn", "rg-block");
    if (cls) el.classList.add(cls);
    if (el.textContent !== text) el.textContent = text;
  }

  if (dailyLossEl) {
    const rawDaily = g.effective_daily_pnl !== undefined ? g.effective_daily_pnl : g.daily_pnl;
    const pnl = Number(rawDaily);
    const limit = Number(g.daily_max_loss_usdt);
    if (Number.isFinite(pnl) && Number.isFinite(limit) && limit > 0) {
      const active = Boolean(g.daily_loss_breaker_active) || pnl <= -limit;
      const warn = !active && pnl <= -limit * 0.7;
      setRg(
        dailyLossEl,
        `${formatSignedUsd(pnl, 2)} / ${formatSignedUsd(-Math.abs(limit), 2)}`,
        active ? "rg-block" : warn ? "rg-warn" : "rg-ok"
      );
      if (g.unrealized_pnl !== undefined) {
        dailyLossEl.title = `Realized ${formatSignedUsd(g.daily_pnl || 0, 2)} + Unrealized ${formatSignedUsd(g.unrealized_pnl || 0, 2)}`;
      }
    } else {
      setRg(dailyLossEl, "--", "");
    }
  }

  if (rollingDdEl) {
    const dd = Number(g.rolling_drawdown_usdt);
    const limit = Number(g.rolling_drawdown_limit_usdt);
    if (Number.isFinite(limit)) {
      if (limit <= 0) {
        setRg(rollingDdEl, "OFF", "rg-ok");
        rollingDdEl.title = "Rolling drawdown limit is disabled";
      } else if (Number.isFinite(dd)) {
        const active = Boolean(g.rolling_drawdown_active) || dd >= limit;
        const warn = !active && dd >= limit * 0.7;
        setRg(
          rollingDdEl,
          `${formatSignedUsd(dd, 2)} / ${formatSignedUsd(limit, 2)}`,
          active ? "rg-block" : warn ? "rg-warn" : "rg-ok"
        );
        rollingDdEl.title = active
          ? "Rolling drawdown limit reached — new entries paused"
          : warn
            ? "Approaching rolling drawdown limit"
            : "Within rolling drawdown limit";
      } else {
        setRg(rollingDdEl, "--", "");
      }
    } else {
      setRg(rollingDdEl, "--", "");
    }
  }

  if (dailyEl) {
    const count = g.daily_entries ?? g.entries_today;
    const limit = g.max_trades_per_day ?? g.max_daily_entries ?? g.daily_entry_limit;
    if (count !== undefined && limit !== undefined) {
      const limitNum = Number(limit);
      const blocked = limitNum > 0 && Number(count) >= limitNum;
      const limitLabel = limitNum === 0 ? "∞" : String(limit);
      setRg(dailyEl, `${count} / ${limitLabel}`, blocked ? "rg-block" : "rg-ok");
      dailyEl.title =
        limitNum === 0
          ? "No daily trade entry cap"
          : blocked
            ? "Daily entry limit reached — new entries paused"
            : "Entries opened today vs daily cap";
    } else if (count !== undefined) {
      setRg(dailyEl, String(count), "rg-ok");
    } else {
      setRg(dailyEl, "--", "");
    }
  }

  if (streakEl) {
    const streak = g.loss_streak ?? g.consecutive_losses;
    const maxStreak = g.max_loss_streak;
    const pauseRem = Number(g.loss_streak_pause_remaining_s ?? 0);
    if (streak !== undefined) {
      const maxNum = maxStreak !== undefined ? Number(maxStreak) : null;
      if (maxNum !== null && maxNum <= 0) {
        setRg(streakEl, `${streak} (OFF)`, Number(streak) > 0 ? "rg-warn" : "rg-ok");
      } else {
        const paused =
          pauseRem > 0 ||
          Boolean(g.loss_streak_paused) ||
          (maxNum !== null && maxNum > 0 && Number(streak) >= maxNum);
        const baseLabel = maxNum !== null ? `${streak} / ${maxNum}` : String(streak);
        const label = pauseRem > 0 ? `${baseLabel} (${Math.ceil(pauseRem)}s)` : baseLabel;
        setRg(streakEl, label, paused ? "rg-block" : Number(streak) > 0 ? "rg-warn" : "rg-ok");
      }
    } else {
      setRg(streakEl, "--", "");
    }
  }

  if (quarEl) {
    const q = g.pair_quarantined ?? g.quarantined_symbols ?? g.quarantined;
    if (Array.isArray(q)) {
      setRg(quarEl, q.length > 0 ? `${q.length} (${q.join(", ")})` : "0", q.length > 0 ? "rg-warn" : "rg-ok");
      quarEl.title = q.length > 0 ? `Temporarily quarantined pairs: ${q.join(", ")}` : "No pairs quarantined";
    } else if (typeof q === "number") {
      setRg(quarEl, String(q), q > 0 ? "rg-warn" : "rg-ok");
    } else if (typeof q === "boolean") {
      setRg(quarEl, q ? "YES" : "NO", q ? "rg-block" : "rg-ok");
    } else {
      setRg(quarEl, "--", "");
    }
  }

  if (btcEl) {
    const btcOk =
      g.btc_crash_active !== undefined ? !Boolean(g.btc_crash_active) : (g.btc_guard_ok ?? g.btc_ok);
    if (typeof btcOk === "boolean") {
      setRg(btcEl, btcOk ? "OK" : "BLOCKED", btcOk ? "rg-ok" : "rg-block");
    } else if (g.btc_guard !== undefined) {
      setRg(btcEl, String(g.btc_guard), "rg-ok");
    } else {
      setRg(btcEl, "--", "");
    }
  }

  if (utcEl) {
    const utcOk = g.in_utc_session ?? g.utc_session_ok ?? g.session_ok;
    if (typeof utcOk === "boolean") {
      setRg(utcEl, utcOk ? "OPEN" : "CLOSED", utcOk ? "rg-ok" : "rg-warn");
    } else if (g.utc_session !== undefined) {
      setRg(utcEl, String(g.utc_session), "rg-ok");
    } else {
      setRg(utcEl, "--", "");
    }
  }
}

function updateScreenerCountdownLabel() {
  const el = document.getElementById("screener-countdown");
  if (!el) return;
  if (!state.screenerNextScanAt) {
    el.textContent = "";
    return;
  }
  const remSec = Math.max(0, Math.round((state.screenerNextScanAt - Date.now()) / 1000));
  if (remSec <= 0) {
    el.textContent = "Next scan: due now";
    return;
  }
  const m = Math.floor(remSec / 60);
  const s = remSec % 60;
  el.textContent = `Next scan in ${m}m ${String(s).padStart(2, "0")}s`;
}

function syncScreenerCountdownTimer() {
  const shouldRun = Boolean(state.screenerNextScanAt) && (typeof document === "undefined" || !document.hidden);
  if (shouldRun) {
    if (screenerTimerId === null) {
      screenerTimerId = setInterval(updateScreenerCountdownLabel, 1000);
    }
  } else if (screenerTimerId !== null) {
    clearInterval(screenerTimerId);
    screenerTimerId = null;
  }
}

export function initScreenerCountdown() {
  if (!screenerVisBound && typeof document !== "undefined") {
    screenerVisBound = true;
    document.addEventListener("visibilitychange", () => {
      syncScreenerCountdownTimer();
      if (!document.hidden) updateScreenerCountdownLabel();
    });
  }
  syncScreenerCountdownTimer();
}

export function renderScreener(screener, onSelectSymbol) {
  initScreenerCountdown();
  if (!dom.screenerTbody) return;
  const sc = screener && typeof screener === "object" ? screener : null;
  const enabled = Boolean(sc && sc.enabled);
  const rawStatus = String((sc && (sc.status || sc.mode)) || "").toUpperCase();
  const scError = sc && sc.error ? String(sc.error) : "";
  const isError = Boolean(scError) || rawStatus === "ERROR";
  const isCash = !isError && rawStatus === "CASH";
  const isFallback = !isError && !isCash && rawStatus === "FALLBACK";

  if (dom.screenerModeBadge) {
    dom.screenerModeBadge.classList.remove("badge-muted", "badge-running", "badge-paused", "badge-warn", "badge-fail");
    if (isError) {
      dom.screenerModeBadge.textContent = "ERROR";
      dom.screenerModeBadge.classList.add("badge-fail");
    } else if (isCash) {
      dom.screenerModeBadge.textContent = "CASH";
      dom.screenerModeBadge.classList.add("badge-paused");
    } else if (isFallback) {
      dom.screenerModeBadge.textContent = "FALLBACK";
      dom.screenerModeBadge.classList.add("badge-warn");
    } else if (enabled) {
      dom.screenerModeBadge.textContent = "DYNAMIC";
      dom.screenerModeBadge.classList.add("badge-running");
    } else {
      dom.screenerModeBadge.textContent = "STATIC";
      dom.screenerModeBadge.classList.add("badge-muted");
    }
  }
  const ts = sc && (sc.scanned_at || sc.last_scan_at || sc.updated_at || sc.last_refresh_at);
  if (dom.screenerLastScan) {
    if (scError) {
      dom.screenerLastScan.textContent = "Error: " + scError;
      dom.screenerLastScan.title = scError;
    } else if (isCash) {
      dom.screenerLastScan.textContent = ts
        ? "Cash mode (no uptrends) · Last scan: " + formatTimestamp(ts)
        : "Cash mode (no uptrends)";
      dom.screenerLastScan.title = "Cash mode active — no uptrend candidates; new entries paused while open positions remain monitored";
    } else if (isFallback) {
      dom.screenerLastScan.textContent = ts ? "Fallback · Last scan: " + formatTimestamp(ts) : "Fallback mode";
      dom.screenerLastScan.title = "";
    } else {
      dom.screenerLastScan.textContent = ts ? "Last scan: " + formatTimestamp(ts) : "No scan yet";
      dom.screenerLastScan.title = "";
    }
  }
  if (enabled) {
    if (sc && sc.next_scan_at) {
      const parsedNext = Date.parse(sc.next_scan_at);
      if (Number.isFinite(parsedNext)) state.screenerNextScanAt = parsedNext;
    } else if (ts) {
      const parsedLast = typeof ts === "number" ? (ts > 1e12 ? ts : ts * 1000) : Date.parse(ts);
      const intervalMin = Number(
        sc.scan_interval_minutes || sc.interval_minutes || state.lastSnapshot?.config?.screener?.scan_interval_minutes || 15
      );
      if (Number.isFinite(parsedLast) && intervalMin > 0) {
        state.screenerNextScanAt = parsedLast + intervalMin * 60 * 1000;
      }
    }
  } else {
    state.screenerNextScanAt = null;
  }
  updateScreenerCountdownLabel();
  syncScreenerCountdownTimer();

  const candidates =
    sc && Array.isArray(sc.candidates)
      ? sc.candidates
      : sc && Array.isArray(sc.pairs)
        ? sc.pairs
        : [];
  const sig = JSON.stringify([enabled, rawStatus, scError, state.selectedSymbol, candidates]);
  if (sig === lastScreenerSig) return;
  lastScreenerSig = sig;

  if (candidates.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 8;
    td.className = "empty-cell";
    td.textContent = scError
      ? "Screener error: " + scError
      : isCash
        ? "Cash mode active — no uptrend candidates (new entries paused)"
        : isFallback
          ? "Screener in fallback mode (using static symbols)"
          : enabled
            ? "No screener candidates yet"
            : "Screener disabled (static symbols)";
    tr.appendChild(td);
    dom.screenerTbody.replaceChildren(tr);
    return;
  }

  const frag = document.createDocumentFragment();
  for (let i = 0; i < candidates.length; i++) {
    const item = candidates[i] || {};
    const sym = String(item.symbol || "").trim().toUpperCase();
    if (!sym) continue;
    const tr = document.createElement("tr");
    tr.className = "screener-row" + (sym === state.selectedSymbol ? " is-selected" : "");
    tr.tabIndex = 0;
    tr.setAttribute("role", "button");
    tr.setAttribute("aria-pressed", String(sym === state.selectedSymbol));
    tr.addEventListener("click", () => {
      if (typeof onSelectSymbol === "function") onSelectSymbol(sym);
    });
    tr.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        if (typeof onSelectSymbol === "function") onSelectSymbol(sym);
      }
    });

    const symTd = document.createElement("td");
    symTd.textContent = sym;
    tr.appendChild(symTd);

    const roleTd = document.createElement("td");
    const roleVal = String(
      item.role || (item.is_core ? "CORE" : item.selected ? "DYNAMIC" : "CANDIDATE")
    ).toUpperCase();
    const roleBadge = document.createElement("span");
    roleBadge.className =
      "screener-role-badge " +
      (roleVal === "CORE"
        ? "screener-role-core"
        : roleVal === "DYNAMIC" || roleVal === "ACTIVE"
          ? "screener-role-dynamic"
          : roleVal === "REJECTED"
            ? "screener-role-rejected"
            : "screener-role-candidate");
    roleBadge.textContent = roleVal;
    roleBadge.title =
      roleVal === "CORE"
        ? "Core configured symbol"
        : roleVal === "DYNAMIC" || roleVal === "ACTIVE"
          ? "Dynamically selected by screener"
          : roleVal === "REJECTED"
            ? "Rejected by screener filters"
            : "Evaluated screener candidate";
    roleTd.appendChild(roleBadge);
    tr.appendChild(roleTd);

    const scoreTd = document.createElement("td");
    scoreTd.className = "num";
    scoreTd.textContent =
      item.score != null && Number.isFinite(Number(item.score)) ? Number(item.score).toFixed(2) : "--";
    tr.appendChild(scoreTd);

    const trendTd = document.createElement("td");
    const rawTrend = item.trend_direction ?? item.trend ?? item.ema_trend;
    const trendLabel = rawTrend ? String(rawTrend) : "--";
    const adxText =
      item.adx != null && Number.isFinite(Number(item.adx)) ? Number(item.adx).toFixed(1) : "--";
    trendTd.textContent = trendLabel + " / " + adxText;
    tr.appendChild(trendTd);

    const rsiTd = document.createElement("td");
    rsiTd.className = "num";
    rsiTd.textContent =
      item.rsi != null && Number.isFinite(Number(item.rsi)) ? Number(item.rsi).toFixed(1) : "--";
    tr.appendChild(rsiTd);

    const chgTd = document.createElement("td");
    chgTd.className = "num";
    const chgNum = Number(item.price_change_pct ?? item.change_24h_pct ?? item.pct_change_24h);
    if (Number.isFinite(chgNum)) {
      chgTd.textContent = (chgNum > 0 ? "+" : "") + chgNum.toFixed(2) + "%";
      if (chgNum > 0) chgTd.classList.add("positive");
      else if (chgNum < 0) chgTd.classList.add("negative");
    } else {
      chgTd.textContent = "--";
    }
    tr.appendChild(chgTd);

    const volTd = document.createElement("td");
    volTd.className = "num";
    volTd.textContent = formatCompactUsd(
      item.quote_volume_usdt ?? item.quote_volume_24h ?? item.volume_24h_usdt ?? item.volume_usdt
    );
    tr.appendChild(volTd);

    const spreadTd = document.createElement("td");
    spreadTd.className = "num";
    const spNum = Number(item.spread_pct);
    spreadTd.textContent = Number.isFinite(spNum) ? spNum.toFixed(3) + "%" : "--";
    tr.appendChild(spreadTd);

    frag.appendChild(tr);
  }
  dom.screenerTbody.replaceChildren(frag);
}

function matchesTapeCategory(item, category) {
  if (!category || category === "all") return true;
  const msg = item && typeof item === "object" ? String(item.message || "") : String(item ?? "");
  const lvl = item && typeof item === "object" ? String(item.level || "").toUpperCase() : "";
  const low = msg.toLowerCase();
  if (category === "fills") {
    return /fill|bought|sold|order|position|grid tp|close|panic|open_position/.test(low);
  }
  if (category === "blocks") {
    return (
      lvl === "WARNING" ||
      lvl === "ERROR" ||
      /block|skip|quarantine|circuit|crash|correlation|lock|stale|limit reached/.test(low)
    );
  }
  if (category === "system") {
    return /start|pause|screener|config|backup|reconcile|websocket|connected|boot|preflight/.test(low);
  }
  return true;
}

function matchesLogFilter(item, levelFilter, searchQuery, tapeCategory = "all") {
  if (!matchesTapeCategory(item, tapeCategory)) return false;
  if (item && typeof item === "object") {
    const level = item.level ? String(item.level).toUpperCase() : "INFO";
    if (levelFilter !== "ALL" && level !== levelFilter) return false;
    if (searchQuery) {
      const text = ((item.timestamp || "") + " " + level + " " + (item.message || "")).toLowerCase();
      if (!text.includes(searchQuery)) return false;
    }
    return true;
  }
  const raw = String(item ?? "");
  if (levelFilter !== "ALL" && !raw.toUpperCase().includes(levelFilter)) return false;
  if (searchQuery && !raw.toLowerCase().includes(searchQuery)) return false;
  return true;
}

function buildLogElement(item) {
  const el = document.createElement("div");
  el.className = "log-line";
  if (item && typeof item === "object") {
    const ts = item.timestamp ? "[" + String(item.timestamp) + "] " : "";
    const level = item.level ? String(item.level).toUpperCase() : "INFO";
    const msg = item.message !== undefined ? String(item.message) : "";
    el.textContent = ts + "[" + level + "] " + msg;
    const safeLevel = level.toLowerCase().replace(/[^a-z0-9_-]/g, "") || "info";
    el.classList.add("log-" + safeLevel);
  } else {
    el.textContent = String(item ?? "");
  }
  return el;
}

export function renderLogs(logs, forceFull = false) {
  const container = dom.logsContainer;
  const tapeContainer = document.getElementById("terminal-tape-container");
  if (!container && !tapeContainer) return;

  const list = Array.isArray(logs) ? logs : [];
  const levelFilter = dom.logsLevelFilter ? dom.logsLevelFilter.value : "ALL";
  const searchQuery = dom.logsSearch ? dom.logsSearch.value.trim().toLowerCase() : "";
  const tapeCat = state.logsTapeCategory || "all";
  const filterKey = `${levelFilter}:${searchQuery}:${tapeCat}`;

  if (tapeContainer) {
    const recent = list.filter((it) => matchesTapeCategory(it, tapeCat)).slice(-35);
    const firstItem = recent.length > 0 ? recent[0] : null;
    const lastItem = recent.length > 0 ? recent[recent.length - 1] : null;
    const tapeSig = JSON.stringify([
      tapeCat,
      recent.length,
      firstItem && typeof firstItem === "object" ? firstItem.seq : firstItem,
      lastItem && typeof lastItem === "object" ? lastItem.seq : lastItem,
      lastItem && typeof lastItem === "object" ? lastItem.message : "",
    ]);
    if (tapeSig !== lastTapeSig) {
      lastTapeSig = tapeSig;
      if (tapeContainer.clientHeight > 0) {
        tapePinnedBottom =
          tapeContainer.scrollHeight - tapeContainer.scrollTop - tapeContainer.clientHeight < 36;
      }
      const tapeFrag = document.createDocumentFragment();
      if (recent.length === 0) {
        const empty = document.createElement("div");
        empty.className = "empty-cell";
        empty.textContent = tapeCat === "all" ? "No execution events yet" : `No ${tapeCat} events yet`;
        tapeFrag.appendChild(empty);
      } else {
        for (const item of recent) {
          tapeFrag.appendChild(buildLogElement(item));
        }
      }
      tapeContainer.replaceChildren(tapeFrag);
      if (tapePinnedBottom && tapeContainer.clientHeight > 0) {
        tapeContainer.scrollTop = tapeContainer.scrollHeight;
      }
    } else if (tapePinnedBottom && tapeContainer.clientHeight > 0) {
      tapeContainer.scrollTop = tapeContainer.scrollHeight;
    }
  }

  if (!container) return;

  const latestSeq =
    list.length > 0 && list[list.length - 1] && typeof list[list.length - 1] === "object"
      ? Number(list[list.length - 1].seq || list.length)
      : list.length;

  const filterChanged = renderedLogFilterKey !== filterKey;
  const needRebuild = forceFull || filterChanged || latestSeq < renderedLogSeq;

  if (container.clientHeight > 0) {
    logsPinnedBottom =
      container.scrollHeight - container.scrollTop - container.clientHeight < 40;
  }

  if (needRebuild) {
    renderedLogFilterKey = filterKey;
    renderedLogSeq = latestSeq;
    const filtered = list.filter((it) => matchesLogFilter(it, levelFilter, searchQuery, tapeCat));
    if (dom.logsCount) dom.logsCount.textContent = filtered.length + " entries";

    const frag = document.createDocumentFragment();
    if (filtered.length === 0) {
      const empty = document.createElement("div");
      empty.className = "empty-cell";
      empty.dataset.emptyLog = "1";
      empty.textContent =
        list.length === 0 ? "No log entries yet" : "No log entries match the current filters";
      frag.appendChild(empty);
    } else {
      for (let i = 0; i < filtered.length; i++) {
        frag.appendChild(buildLogElement(filtered[i]));
      }
    }
    container.replaceChildren(frag);
    if (logsPinnedBottom && container.clientHeight > 0) {
      container.scrollTop = container.scrollHeight;
    }
    return;
  }

  if (latestSeq === renderedLogSeq) {
    if (logsPinnedBottom && container.clientHeight > 0) {
      container.scrollTop = container.scrollHeight;
    }
    return;
  }

  // Incremental append only for entries after renderedLogSeq
  const frag = document.createDocumentFragment();
  let appended = 0;
  for (let i = 0; i < list.length; i++) {
    const item = list[i];
    const seq = item && typeof item === "object" && item.seq != null ? Number(item.seq) : i + 1;
    if (seq <= renderedLogSeq) continue;
    if (matchesLogFilter(item, levelFilter, searchQuery, tapeCat)) {
      frag.appendChild(buildLogElement(item));
      appended++;
    }
  }
  renderedLogSeq = latestSeq;
  if (appended > 0) {
    const emptyNode = container.querySelector("[data-empty-log='1']");
    if (emptyNode) emptyNode.remove();
    container.appendChild(frag);
    while (container.childElementCount > 200) {
      container.removeChild(container.firstElementChild);
    }
    if (dom.logsCount) dom.logsCount.textContent = container.childElementCount + " entries";
    if (logsPinnedBottom && container.clientHeight > 0) {
      container.scrollTop = container.scrollHeight;
    }
  }
}

export function scrollLogsToBottomIfPinned() {
  const container = dom.logsContainer;
  if (container && container.clientHeight > 0 && logsPinnedBottom) {
    container.scrollTop = container.scrollHeight;
  }
  const tapeContainer = document.getElementById("terminal-tape-container");
  if (tapeContainer && tapeContainer.clientHeight > 0 && tapePinnedBottom) {
    tapeContainer.scrollTop = tapeContainer.scrollHeight;
  }
}

function hexToRgba(hex, alpha) {
  const clean = String(hex || "").trim().replace(/^#/, "");
  const full = clean.length === 3 ? clean.replace(/(.)/g, "$1$1") : clean;
  if (!/^[0-9a-f]{6}$/i.test(full)) return hex;
  const r = parseInt(full.slice(0, 2), 16);
  const g = parseInt(full.slice(2, 4), 16);
  const b = parseInt(full.slice(4, 6), 16);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

function getEquityAreaOptions(palette, isPositive, theme = getTheme()) {
  const lineColor = isPositive ? palette.up : palette.down;
  const topAlpha = theme === "light" ? 0.22 : 0.28;
  return {
    lineColor,
    topColor: hexToRgba(lineColor, topAlpha),
    bottomColor: hexToRgba(lineColor, 0.02),
  };
}

function renderLiveEquityAndAnalytics(metrics) {
  if (!metrics || typeof metrics !== "object") return;
  const setText = (id, text, cls) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = text;
    if (cls !== undefined) {
      el.classList.remove("positive", "negative");
      if (cls) el.classList.add(cls);
    }
  };

  setText("an-sharpe", Number(metrics.sharpe_ratio || 0).toFixed(2));
  setText("an-sortino", Number(metrics.sortino_ratio || 0).toFixed(2));
  const exp = Number(metrics.expectancy_usdt || 0);
  setText(
    "an-expectancy",
    exp > 0 ? `+${formatSignedUsd(exp, 2)}` : formatSignedUsd(exp, 2),
    exp > 0 ? "positive" : exp < 0 ? "negative" : ""
  );
  setText("an-avg-win", "+$" + formatNumber(Number(metrics.avg_win_usdt || 0), 2), "positive");
  setText("an-avg-loss", formatSignedUsd(Number(metrics.avg_loss_usdt || 0), 2), "negative");
  setText("an-trades-total", String(metrics.total_trades || 0));

  const breakdownEl = document.getElementById("trades-exit-breakdown");
  if (breakdownEl) {
    breakdownEl.textContent = "";
    const br = metrics.exit_reason_breakdown || {};
    const keys = Object.keys(br);
    if (keys.length === 0) {
      const span = document.createElement("span");
      span.className = "muted";
      span.textContent = "No closed trades yet";
      breakdownEl.appendChild(span);
    } else {
      for (const reason of keys) {
        const pill = document.createElement("span");
        pill.className = "exit-pill num";
        pill.textContent = `${reason}: ${br[reason]}`;
        breakdownEl.appendChild(pill);
      }
    }
  }

  const chartEl = document.getElementById("live-equity-chart");
  if (!chartEl || typeof window.LightweightCharts === "undefined") return;
  const curve = Array.isArray(metrics.equity_curve) ? metrics.equity_curve : [];
  if (curve.length === 0) {
    chartEl.classList.add("hidden");
    return;
  }
  const eqDedup = new Map();
  for (const pt of curve) {
    if (!pt || typeof pt !== "object") continue;
    const rawT = Number(pt.time);
    const val = Number(pt.equity || 0);
    if (!Number.isFinite(rawT) || !Number.isFinite(val)) continue;
    const sec = rawT > 1e12 ? Math.floor(rawT / 1000) : Math.floor(rawT);
    eqDedup.set(sec, { time: sec, value: val });
  }
  const eqData = Array.from(eqDedup.values()).sort((a, b) => a.time - b.time);
  if (eqData.length === 0) {
    chartEl.classList.add("hidden");
    return;
  }
  chartEl.classList.remove("hidden");

  const theme = getTheme();
  const palette = getChartPalette(theme);
  const lastEq = Number(eqData[eqData.length - 1].value || 0);
  lastLiveEquityVal = lastEq;
  const areaOpts = getEquityAreaOptions(palette, lastEq >= 0, theme);

  if (!state.liveEquityChart) {
    disconnectLiveEquityResize();
    if (typeof liveEquityThemeUnsub === "function") {
      liveEquityThemeUnsub();
      liveEquityThemeUnsub = null;
    }
    chartEl.textContent = "";
    const initWidth = Math.max(
      240,
      chartEl.clientWidth || Math.min(640, (document.documentElement?.clientWidth || 640) - 48)
    );
    const ch = window.LightweightCharts.createChart(chartEl, {
      layout: { background: { color: palette.bg }, textColor: palette.text },
      grid: { vertLines: { color: palette.grid }, horzLines: { color: palette.grid } },
      rightPriceScale: { borderColor: palette.border },
      timeScale: { borderColor: palette.border, timeVisible: true },
      width: initWidth,
      height: 200,
    });
    const series = ch.addAreaSeries({
      ...areaOpts,
      lineWidth: 2,
    });
    liveEquityZeroLine = series.createPriceLine({ price: 0, color: palette.text, lineWidth: 1, lineStyle: 1 });
    state.liveEquityChart = ch;
    state.liveEquitySeries = series;
    liveEquityThemeUnsub = onThemeChange((nextPal, nextTheme) => {
      if (state.liveEquityChart !== ch) return;
      ch.applyOptions({
        layout: { background: { color: nextPal.bg }, textColor: nextPal.text },
        grid: { vertLines: { color: nextPal.grid }, horzLines: { color: nextPal.grid } },
        rightPriceScale: { borderColor: nextPal.border },
        timeScale: { borderColor: nextPal.border },
      });
      if (state.liveEquitySeries === series) {
        series.applyOptions(
          getEquityAreaOptions(nextPal, lastLiveEquityVal >= 0, nextTheme || getTheme())
        );
      }
      if (liveEquityZeroLine) {
        liveEquityZeroLine.applyOptions({ color: nextPal.text });
      }
    });
    if (typeof ResizeObserver === "function") {
      liveEquityResizeObserver = new ResizeObserver(() => {
        if (liveEquityResizeRaf !== null) return;
        const applyWidth = () => {
          liveEquityResizeRaf = null;
          if (state.liveEquityChart === ch && chartEl.clientWidth > 0) {
            ch.applyOptions({ width: chartEl.clientWidth });
          }
        };
        if (typeof requestAnimationFrame === "function") {
          liveEquityResizeRaf = requestAnimationFrame(applyWidth);
        } else {
          applyWidth();
        }
      });
      liveEquityResizeObserver.observe(chartEl);
    }
  } else if (state.liveEquitySeries) {
    state.liveEquitySeries.applyOptions(areaOpts);
  }

  state.liveEquitySeries.setData(eqData);
  state.liveEquityChart.timeScale().fitContent();
}

export function renderTcaAnalytics(tca) {
  const data = tca && typeof tca === "object" ? tca : null;
  const sampleMeta = document.getElementById("tca-sample-meta");
  const meanSlipEl = document.getElementById("tca-mean-slip");
  const p95SlipEl = document.getElementById("tca-p95-slip");
  const makerRateEl = document.getElementById("tca-maker-rate");
  const latEl = document.getElementById("tca-latency");
  const dragEl = document.getElementById("tca-fee-drag");
  const feesEl = document.getElementById("tca-total-fees");
  const symBody = document.getElementById("tca-by-symbol-body");
  const typeBody = document.getElementById("tca-by-type-body");
  if (!data) return;

  const ordersN = Number(data.sample_orders || 0);
  if (sampleMeta) sampleMeta.textContent = `${ordersN} filled order${ordersN === 1 ? "" : "s"}`;
  if (meanSlipEl) {
    const ms = Number(data.mean_slippage_bps || 0);
    meanSlipEl.textContent = ordersN > 0 ? `${ms >= 0 ? "+" : ""}${ms.toFixed(2)} bps` : "--";
  }
  if (p95SlipEl) {
    const p95 = Number(data.p95_slippage_bps || 0);
    p95SlipEl.textContent = ordersN > 0 ? `${p95 >= 0 ? "+" : ""}${p95.toFixed(2)} bps` : "--";
  }
  if (makerRateEl) {
    makerRateEl.textContent =
      ordersN > 0
        ? `${Number(data.maker_fill_rate_pct || 0).toFixed(1)}% (${Number(data.maker_orders || 0)}M/${Number(data.taker_orders || 0)}T)`
        : "--";
  }
  if (latEl) {
    latEl.textContent =
      ordersN > 0
        ? `${Number(data.latency_signal_to_fill_p50_ms || 0).toFixed(0)} / ${Number(data.latency_signal_to_fill_p95_ms || 0).toFixed(0)} ms`
        : "--";
  }
  if (dragEl) {
    dragEl.textContent = ordersN > 0 ? `${Number(data.fee_drag_pct || 0).toFixed(1)}%` : "--";
  }
  if (feesEl) {
    feesEl.textContent = `$${Number(data.total_fees_usdt || 0).toFixed(4)}`;
  }

  function _fillBreakdown(tbody, rows, labelKey) {
    if (!tbody) return;
    const list = Array.isArray(rows) ? rows : [];
    if (list.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 6;
      td.className = "empty-cell";
      td.textContent = "No TCA samples yet";
      tr.appendChild(td);
      tbody.replaceChildren(tr);
      return;
    }
    const frag = document.createDocumentFragment();
    for (const item of list) {
      const tr = document.createElement("tr");
      const slip = Number(item.mean_slippage_bps || 0);
      const cells = [
        { text: String(item[labelKey] || "--"), num: false },
        { text: String(item.orders || 0), num: true },
        { text: `${slip >= 0 ? "+" : ""}${slip.toFixed(2)}`, num: true },
        { text: `${Number(item.maker_rate_pct || 0).toFixed(1)}%`, num: true },
        { text: Number(item.p50_latency_ms || 0).toFixed(0), num: true },
        { text: Number(item.fees_usdt || 0).toFixed(4), num: true },
      ];
      for (const c of cells) {
        const td = document.createElement("td");
        if (c.num) td.className = "num";
        td.textContent = c.text;
        tr.appendChild(td);
      }
      frag.appendChild(tr);
    }
    tbody.replaceChildren(frag);
  }

  _fillBreakdown(symBody, data.by_symbol, "symbol");
  _fillBreakdown(typeBody, data.by_order_type, "order_type");
}

export async function loadTcaAnalytics(onUnauthorized) {
  if (!state.token) return;
  try {
    const tca = await apiFetch(state.token, "/api/v1/tca?limit=500");
    renderTcaAnalytics(tca);
  } catch (err) {
    if (err && err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
      onUnauthorized();
    } else {
      showBanner("Failed to load TCA analytics: " + err.message, "error");
    }
  }
}

export async function maybeRefreshMetricsAndTrades(force, onUnauthorized, notifyAlert) {
  const now = Date.now();
  if (!force && (now - lastMetricsFetchAt < 10000 || !state.token)) return false;
  if (!state.token) return false;
  lastMetricsFetchAt = now;
  const reqSeq = ++tradesMetricsReqSeq;

  const limit = dom.tradesLimit ? Number(dom.tradesLimit.value) || 20 : 20;
  try {
    const [metrics, trades, tca] = await Promise.all([
      apiFetch(state.token, "/api/v1/metrics"),
      apiFetch(state.token, `/api/v1/trades?limit=${limit}`),
      apiFetch(state.token, "/api/v1/tca?limit=500").catch(() => null),
    ]);
    if (reqSeq !== tradesMetricsReqSeq) return false;
    state.lastMetrics = metrics || null;
    renderLiveEquityAndAnalytics(metrics);
    if (tca) renderTcaAnalytics(tca);

    const winRateEl = document.getElementById("kpi-winrate");
    const pfEl = document.getElementById("kpi-profit-factor");
    const netPnlEl = document.getElementById("kpi-net-pnl");
    const maxDdEl = document.getElementById("kpi-max-drawdown");

    if (winRateEl && metrics) {
      winRateEl.textContent = Number(metrics.win_rate_pct || 0).toFixed(2) + "%";
    }
    if (pfEl && metrics) {
      const pfVal = Number(metrics.profit_factor || 0);
      pfEl.textContent = pfVal >= 999.99 ? "∞" : pfVal.toFixed(2);
    }
    if (netPnlEl && metrics) {
      const netPnl = Number(metrics.net_pnl || 0);
      netPnlEl.classList.remove("positive", "negative");
      netPnlEl.textContent = (netPnl > 0 ? "+" : "") + formatSignedUsd(netPnl, 2);
      if (netPnl > 0) netPnlEl.classList.add("positive");
      else if (netPnl < 0) netPnlEl.classList.add("negative");
    }
    if (maxDdEl && metrics) {
      maxDdEl.textContent = "$" + formatNumber(Number(metrics.max_drawdown || 0), 2);
    }

    const tradesBody = document.getElementById("trades-body");
    const tradesCount = document.getElementById("trades-count");
    if (Array.isArray(trades)) {
      if (state.lastTradesLimit !== null && state.lastTradesLimit !== limit) {
        state.seenClosedBaseline = false;
        state.seenClosedTradeIds.clear();
      }
      state.lastTradesLimit = limit;
      if (!state.seenClosedBaseline) {
        for (const trItem of trades) {
          const idKey = String(trItem.id ?? `${trItem.symbol}:${trItem.closed_at}`);
          state.seenClosedTradeIds.add(idKey);
        }
        state.seenClosedBaseline = true;
      } else {
        const newCloses = [];
        for (const trItem of trades) {
          const idKey = String(trItem.id ?? `${trItem.symbol}:${trItem.closed_at}`);
          if (!state.seenClosedTradeIds.has(idKey)) {
            state.seenClosedTradeIds.add(idKey);
            newCloses.push(trItem);
          }
        }
        if (newCloses.length > 0 && notifyAlert) {
          const latest = newCloses[0];
          notifyAlert(
            "Trade Closed / Fill",
            `${latest.symbol || "Position"} PnL: ${formatSignedUsd(latest.realized_pnl || 0, 4)}`
          );
        }
      }
      state.lastTrades = trades;
      syncTradeMarkers(trades, state.selectedSymbol);
    }
    if (tradesCount && Array.isArray(trades)) {
      tradesCount.textContent = trades.length + " closed";
    }
    if (tradesBody && Array.isArray(trades)) {
      if (trades.length === 0) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 6;
        td.className = "empty-cell";
        td.textContent = "No closed trades";
        tr.appendChild(td);
        tradesBody.replaceChildren(tr);
      } else {
        const frag = document.createDocumentFragment();
        for (const t of trades) {
          const tr = document.createElement("tr");
          const rpnl = Number(t.realized_pnl || 0);
          const pnlCls = rpnl > 0 ? "num positive" : rpnl < 0 ? "num negative" : "num";
          const cells = [
            { text: String(t.symbol || "") },
            { text: formatQty(t.quantity), cls: "num" },
            { text: formatPrice(t.entry_price), cls: "num" },
            { text: (rpnl > 0 ? "+" : "") + formatSignedUsd(rpnl, 4), cls: pnlCls },
            { text: String(t.exit_reason || t.status || "") },
            { text: formatDateTime(t.closed_at) },
          ];
          for (const c of cells) {
            const td = document.createElement("td");
            if (c.cls) td.className = c.cls;
            td.textContent = c.text;
            tr.appendChild(td);
          }
          frag.appendChild(tr);
        }
        tradesBody.replaceChildren(frag);
      }
    }
    return true;
  } catch (err) {
    if (err && err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
      onUnauthorized();
    }
    return false;
  }
}

export async function loadAuditOrders(onUnauthorized) {
  const tbody = document.getElementById("audit-orders-body");
  const meta = document.getElementById("audit-orders-meta");
  if (!tbody || !state.token) return;
  try {
    const data = await apiFetch(state.token, "/api/v1/audit-orders");
    const list = Array.isArray(data) ? data : data && Array.isArray(data.orders) ? data.orders : [];
    if (meta) meta.textContent = list.length + " records";
    if (list.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 8;
      td.className = "empty-cell";
      td.textContent = "No audit orders found";
      tr.appendChild(td);
      tbody.replaceChildren(tr);
      return;
    }
    const frag = document.createDocumentFragment();
    for (const ord of list) {
      const tr = document.createElement("tr");
      const sideText = String(ord.side ?? "--");
      const sideUpper = sideText.toUpperCase();
      const statusText = String(ord.status ?? "--");
      const cells = [
        { text: String(ord.order_id ?? ord.orderId ?? "--") },
        { text: String(ord.client_order_id ?? ord.clientOrderId ?? "--") },
        { text: String(ord.symbol ?? "--") },
        { badge: sideText, variant: sideUpper === "BUY" ? "badge-running" : sideUpper === "SELL" ? "badge-danger" : "badge-muted" },
        { badge: statusText, variant: statusBadgeVariant(statusText) },
        { text: formatQty(ord.quantity ?? ord.executed_qty ?? ord.qty ?? ord.origQty), num: true },
        { text: formatNumber(ord.cummulative_quote_qty ?? ord.quote_qty ?? ord.cummulativeQuoteQty, 2), num: true },
        { text: formatTimestamp(ord.timestamp ?? ord.created_at ?? ord.time) },
      ];
      for (const c of cells) {
        if (c.badge !== undefined) {
          tr.appendChild(createBadgeCell(c.badge, c.variant));
          continue;
        }
        const td = document.createElement("td");
        if (c.num) td.className = "num";
        td.textContent = c.text;
        tr.appendChild(td);
      }
      frag.appendChild(tr);
    }
    tbody.replaceChildren(frag);
  } catch (err) {
    if (err && err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
      onUnauthorized();
    } else {
      showBanner("Failed to load audit orders: " + err.message, "error");
    }
  }
}

export function exportTradesCsv() {
  const trades = Array.isArray(state.lastTrades) ? state.lastTrades : [];
  if (trades.length === 0) {
    showToast("No closed trades to export", "info");
    return;
  }
  const headers = ["Symbol", "Qty", "Entry", "Realized PnL", "Reason", "Closed"];
  const rows = [headers.map(escapeCsvCell).join(",")];
  for (const t of trades) {
    rows.push(
      [
        escapeCsvCell(t.symbol || ""),
        escapeCsvCell(t.quantity ?? ""),
        escapeCsvCell(t.entry_price ?? ""),
        escapeCsvCell(Number(t.realized_pnl || 0).toFixed(4)),
        escapeCsvCell(t.exit_reason || t.status || ""),
        escapeCsvCell(t.closed_at || ""),
      ].join(",")
    );
  }
  const blob = new Blob([rows.join("\n")], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "trades_history.csv";
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}
