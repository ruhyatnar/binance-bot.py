import { apiFetch } from "./api.js?v=13";
import { formatDateTime, formatNumber, formatPrice, formatQty, formatSignedUsd } from "./format.js?v=13";
import { showBanner, showToast } from "./modals.js?v=13";
import { dom, state } from "./state.js?v=13";
import { getChartPalette, getTheme, onThemeChange } from "./theme.js?v=13";

let btResizeObserver = null;
let btThemeUnsub = null;

export function syncBacktestSymbols() {
  const btSelect = document.getElementById("bt-symbol");
  if (!btSelect || !dom.symbolSelect) return;
  const current = btSelect.value;
  btSelect.textContent = "";
  Array.from(dom.symbolSelect.options).forEach((opt) => {
    const copy = document.createElement("option");
    copy.value = opt.value;
    copy.textContent = opt.textContent;
    if (opt.value === current) copy.selected = true;
    btSelect.appendChild(copy);
  });
}

function renderBacktestEquityCurve(equityCurve) {
  const container = document.getElementById("bt-equity-chart");
  if (!container) return;

  if (state.btEquityChart) {
    try {
      state.btEquityChart.remove();
    } catch {
      // ignore
    }
    state.btEquityChart = null;
  }
  container.textContent = "";

  const rawPoints = Array.isArray(equityCurve) ? equityCurve : [];
  if (
    rawPoints.length === 0 ||
    typeof window.LightweightCharts === "undefined" ||
    typeof window.LightweightCharts.createChart !== "function"
  ) {
    container.classList.add("hidden");
    return;
  }

  const dedup = new Map();
  for (let i = 0; i < rawPoints.length; i++) {
    const pt = rawPoints[i];
    if (!pt || typeof pt !== "object") continue;
    let t = pt.time !== undefined && pt.time !== null ? pt.time : pt.timestamp;
    if (typeof t === "string") {
      const parsed = Date.parse(t);
      if (!Number.isFinite(parsed)) continue;
      t = Math.floor(parsed / 1000);
    } else if (typeof t === "number") {
      t = t > 1e12 ? Math.floor(t / 1000) : Math.floor(t);
    } else {
      continue;
    }
    const val = Number(pt.equity ?? pt.value ?? pt.balance);
    if (!Number.isFinite(t) || !Number.isFinite(val)) continue;
    dedup.set(t, { time: t, value: val });
  }

  const seriesData = Array.from(dedup.values()).sort((a, b) => a.time - b.time);
  if (seriesData.length === 0) {
    container.classList.add("hidden");
    return;
  }

  container.classList.remove("hidden");
  const palette = getChartPalette(getTheme());
  const chart = window.LightweightCharts.createChart(container, {
    layout: {
      background: { color: palette.bg },
      textColor: palette.text,
    },
    grid: {
      vertLines: { color: palette.grid },
      horzLines: { color: palette.grid },
    },
    rightPriceScale: {
      borderColor: palette.border,
    },
    timeScale: {
      borderColor: palette.border,
      timeVisible: true,
      secondsVisible: false,
    },
    width: container.clientWidth || 600,
    height: container.clientHeight || 220,
  });

  const lineSeries = chart.addLineSeries({
    color: palette.up,
    lineWidth: 2,
  });
  lineSeries.setData(seriesData);
  chart.timeScale().fitContent();
  state.btEquityChart = chart;
  if (typeof btThemeUnsub === "function") {
    btThemeUnsub();
    btThemeUnsub = null;
  }
  btThemeUnsub = onThemeChange((nextPal) => {
    if (state.btEquityChart !== chart) return;
    chart.applyOptions({
      layout: { background: { color: nextPal.bg }, textColor: nextPal.text },
      grid: { vertLines: { color: nextPal.grid }, horzLines: { color: nextPal.grid } },
      rightPriceScale: { borderColor: nextPal.border },
      timeScale: { borderColor: nextPal.border },
    });
    lineSeries.applyOptions({ color: nextPal.up });
  });
  if (btResizeObserver) {
    try {
      btResizeObserver.disconnect();
    } catch {
      // ignore
    }
    btResizeObserver = null;
  }
  if (typeof ResizeObserver === "function") {
    btResizeObserver = new ResizeObserver(() => {
      if (state.btEquityChart === chart && container.clientWidth > 0) {
        chart.applyOptions({ width: container.clientWidth });
      }
    });
    btResizeObserver.observe(container);
  }
}

function clearValidationGate() {
  const gateEl = document.getElementById("bt-validation-gate");
  if (gateEl) {
    gateEl.textContent = "";
    gateEl.classList.add("hidden");
  }
}

function readEmbargoBars() {
  const el = document.getElementById("bt-embargo-bars");
  if (!el || String(el.value).trim() === "") return 5;
  const val = Number(el.value);
  if (!Number.isFinite(val)) return 5;
  return Math.min(500, Math.max(0, Math.trunc(val)));
}

const VALIDATION_CHECK_LABELS = {
  status_ok: "Status",
  folds: "Folds",
  trades: "Trades",
  net_pnl: "Net PnL",
  profit_factor: "Profit Factor",
  dsr: "DSR",
  embargo: "Embargo",
};

function renderValidationGate(gate, embargoMs) {
  if (!gate || typeof gate !== "object") {
    clearValidationGate();
    return;
  }
  const container = document.getElementById("bt-validation-gate");
  if (!container) return;

  container.classList.remove("hidden");
  container.textContent = "";
  container.style.marginBottom = "12px";
  container.style.padding = "10px 12px";
  container.style.borderRadius = "8px";
  container.style.border = "1px solid var(--border, #2b3139)";

  const headerRow = document.createElement("div");
  headerRow.style.display = "flex";
  headerRow.style.alignItems = "center";
  headerRow.style.flexWrap = "wrap";
  headerRow.style.gap = "8px";

  const passed = Boolean(gate.passed);
  const verdict = document.createElement("span");
  verdict.className = passed ? "badge badge-running" : "badge badge-fail";
  verdict.textContent = passed ? "GATE PASS" : "GATE FAIL";

  const embMeta = document.createElement("span");
  embMeta.className = "panel-meta";
  const embNum = embargoMs != null && embargoMs !== "" ? Number(embargoMs) : 0;
  if (Number.isFinite(embNum) && embNum > 0) {
    embMeta.textContent = `Embargo: ${Math.trunc(embNum)} ms (${Math.round(embNum / 60000)}m)`;
  } else {
    embMeta.textContent = "Embargo: 0 ms (disabled)";
  }

  headerRow.append(verdict, embMeta);
  container.appendChild(headerRow);

  const checksEntries = Object.entries(gate.checks || {});
  if (checksEntries.length > 0) {
    const pillsRow = document.createElement("div");
    pillsRow.className = "diag-checks";
    pillsRow.style.marginTop = "8px";
    for (const [key, ok] of checksEntries) {
      const pill = document.createElement("span");
      const isOk = Boolean(ok);
      pill.className = `diag-check-badge ${isOk ? "diag-check-ok" : "diag-check-fail"}`;
      const label = VALIDATION_CHECK_LABELS[key] || String(key).replace(/_/g, " ");
      pill.textContent = `${label}: ${isOk ? "PASS" : "FAIL"}`;
      pillsRow.appendChild(pill);
    }
    container.appendChild(pillsRow);
  }

  if (!passed && Array.isArray(gate.reasons) && gate.reasons.length > 0) {
    const ul = document.createElement("ul");
    ul.style.margin = "8px 0 0";
    ul.style.paddingLeft = "18px";
    ul.style.fontSize = "12px";
    for (const reason of gate.reasons) {
      const li = document.createElement("li");
      li.textContent = String(reason);
      ul.appendChild(li);
    }
    container.appendChild(ul);
  }
}

function clearBacktestOutput() {
  clearValidationGate();
  const metricsEl = document.getElementById("backtest-metrics");
  if (metricsEl) {
    metricsEl.textContent = "";
    metricsEl.classList.add("hidden");
  }
  const comparePanel = document.getElementById("bt-compare-panel");
  const compareBody = document.getElementById("bt-compare-body");
  if (comparePanel) comparePanel.classList.add("hidden");
  if (compareBody) compareBody.textContent = "";
  setBacktestTradesVisible(false);
  renderBacktestEquityCurve([]);
}

export function resetBacktestUi() {
  clearBacktestOutput();
  const statusEl = document.getElementById("backtest-status");
  if (statusEl) statusEl.textContent = "Ready";
}

function formatProfitFactor(summary, tradesFallbackCount = 0) {
  if (!summary || typeof summary !== "object") return "--";
  if (summary.profit_factor != null && Number.isFinite(Number(summary.profit_factor))) {
    return formatNumber(summary.profit_factor, 2);
  }
  const total = Number(summary.total_trades ?? tradesFallbackCount ?? 0);
  const winRate =
    summary.win_rate_pct != null
      ? Number(summary.win_rate_pct)
      : summary.win_rate != null
        ? Number(summary.win_rate) * 100
        : null;
  const netPnl = summary.net_pnl != null ? Number(summary.net_pnl) : 0;
  if (total > 0 && ((winRate !== null && winRate >= 99.99) || netPnl > 0)) {
    return "∞";
  }
  return "--";
}

function renderBacktestResult(res) {
  clearValidationGate();
  const metricsEl = document.getElementById("backtest-metrics");
  const tradesBody = document.getElementById("backtest-trades-body");
  const statusEl = document.getElementById("backtest-status");
  const summary = (res && (res.result || res.metrics || res.summary)) || res || {};
  const trades =
    res && Array.isArray(res.trades)
      ? res.trades
      : Array.isArray(summary.trades)
        ? summary.trades
        : [];

  if (statusEl) {
    const detailTag = res && res.timeframe_detail ? ` (detail ${res.timeframe_detail})` : "";
    statusEl.textContent = trades.length + " simulated trades" + detailTag;
  }

  if (metricsEl) {
    metricsEl.classList.remove("hidden");
    metricsEl.textContent = "";
    const winRateVal =
      summary.win_rate_pct != null
        ? formatNumber(summary.win_rate_pct, 1) + "%"
        : summary.win_rate != null
          ? formatNumber(Number(summary.win_rate) * 100, 1) + "%"
          : "--";
    const computedRet =
      summary.return_pct != null
        ? Number(summary.return_pct)
        : summary.net_pnl != null && Number(summary.initial_capital || 0) > 0
          ? (Number(summary.net_pnl) / Number(summary.initial_capital)) * 100
          : null;
    const grossOrReturnLabel = computedRet !== null ? "Return %" : "Gross PnL";
    const grossOrReturnVal =
      computedRet !== null
        ? formatNumber(computedRet, 2) + "%"
        : summary.gross_pnl != null
          ? formatSignedUsd(summary.gross_pnl, 4)
          : "--";
    const metricKeys = [
      ["Total Trades", summary.total_trades ?? trades.length],
      ["Win Rate", winRateVal],
      ["Net PnL", summary.net_pnl != null ? formatSignedUsd(summary.net_pnl, 4) : "--"],
      ["Profit Factor", formatProfitFactor(summary, trades.length)],
      ["Max Drawdown", summary.max_drawdown != null ? "$" + formatNumber(summary.max_drawdown, 4) : "--"],
      [grossOrReturnLabel, grossOrReturnVal],
      ["Sharpe", summary.sharpe_ratio != null ? formatNumber(summary.sharpe_ratio, 2) : "--"],
      ["Sortino", summary.sortino_ratio != null ? formatNumber(summary.sortino_ratio, 2) : "--"],
      ["Max DD %", summary.max_drawdown_pct != null ? formatNumber(summary.max_drawdown_pct, 2) + "%" : "--"],
      ["Avg Hold", summary.avg_hold_seconds != null ? formatNumber(summary.avg_hold_seconds, 0) + "s" : "--"],
    ];
    for (const pair of metricKeys) {
      const card = document.createElement("div");
      card.className = "bt-metric-card";
      const lbl = document.createElement("span");
      lbl.className = "bt-metric-label";
      lbl.textContent = pair[0];
      const val = document.createElement("span");
      val.className = "bt-metric-value";
      val.textContent = String(pair[1]);
      card.append(lbl, val);
      metricsEl.appendChild(card);
    }
  }

  renderBacktestEquityCurve((res && res.equity_curve) || summary.equity_curve);

  if (tradesBody) {
    setBacktestTradesVisible(true);
    if (trades.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 8;
      td.className = "empty-cell";
      td.textContent = "No simulated trades generated";
      tr.appendChild(td);
      tradesBody.replaceChildren(tr);
      return;
    }
    const frag = document.createDocumentFragment();
    for (const t of trades) {
      const tr = document.createElement("tr");
      const pnlRaw = t.pnl ?? t.realized_pnl;
      const pnlNum = pnlRaw != null ? Number(pnlRaw) : null;
      const pnlCls = pnlNum != null && Number.isFinite(pnlNum)
        ? pnlNum > 0
          ? "num positive"
          : pnlNum < 0
            ? "num negative"
            : "num"
        : "num";
      const cells = [
        { text: formatDateTime(t.entry_time ?? t.opened_at) },
        { text: formatDateTime(t.exit_time ?? t.closed_at) },
        { text: String(t.side ?? "LONG") },
        { text: formatPrice(t.entry_price), cls: "num" },
        { text: formatPrice(t.exit_price), cls: "num" },
        { text: formatQty(t.quantity ?? t.qty), cls: "num" },
        {
          text: pnlNum != null && Number.isFinite(pnlNum) ? (pnlNum > 0 ? "+" : "") + formatSignedUsd(pnlNum, 4) : "--",
          cls: pnlCls,
        },
        { text: String(t.reason ?? t.exit_reason ?? "--") },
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

function setBacktestTradesVisible(visible) {
  const tradesBody = document.getElementById("backtest-trades-body");
  if (!tradesBody) return;
  const wrap = tradesBody.closest(".table-wrap");
  if (wrap) wrap.classList.toggle("hidden", !visible);
  if (!visible) tradesBody.textContent = "";
}

function renderCompareResults(data) {
  clearValidationGate();
  const panel = document.getElementById("bt-compare-panel");
  const tbody = document.getElementById("bt-compare-body");
  const statusEl = document.getElementById("backtest-status");
  if (!panel || !tbody) return;
  const metricsEl = document.getElementById("backtest-metrics");
  if (metricsEl) {
    metricsEl.textContent = "";
    metricsEl.classList.add("hidden");
  }
  setBacktestTradesVisible(false);
  renderBacktestEquityCurve([]);

  const list = Array.isArray(data && data.comparisons) ? data.comparisons : [];
  if (list.length === 0) {
    panel.classList.add("hidden");
    return;
  }
  panel.classList.remove("hidden");
  if (statusEl) {
    statusEl.textContent = `Compared ${list.length} strategy presets (${data.candles || 0} bars)`;
  }

  tbody.textContent = "";
  const frag = document.createDocumentFragment();
  list.forEach((row, idx) => {
    const m = row.metrics || {};
    const tr = document.createElement("tr");
    const cmpPnl = m.net_pnl != null ? Number(m.net_pnl) : null;
    const pfText = formatProfitFactor(m);
    const cells = [
      { text: `#${idx + 1} ${row.preset || "Preset"}` },
      { text: String(m.total_trades ?? 0), num: true },
      { text: m.win_rate_pct != null ? `${Number(m.win_rate_pct).toFixed(1)}%` : "--", num: true },
      {
        text:
          cmpPnl != null && Number.isFinite(cmpPnl)
            ? `${cmpPnl > 0 ? "+" : ""}${formatSignedUsd(cmpPnl, 4)}`
            : "--",
        num: true,
      },
      { text: m.return_pct != null ? `${Number(m.return_pct).toFixed(2)}%` : "--", num: true },
      { text: pfText, num: true },
      { text: m.max_drawdown != null ? formatNumber(m.max_drawdown, 4) : "--", num: true },
    ];
    for (const c of cells) {
      const td = document.createElement("td");
      if (c.num) td.className = "num";
      td.textContent = c.text;
      tr.appendChild(td);
    }
    frag.appendChild(tr);
  });
  tbody.appendChild(frag);
}

function renderValidationResult(data) {
  const metricsEl = document.getElementById("backtest-metrics");
  const statusEl = document.getElementById("backtest-status");
  setBacktestTradesVisible(false);
  renderValidationGate(data && data.validation_gate, data && data.embargo_ms);
  const s = (data && data.stitched_summary) || {};
  const dsr = (data && data.dsr) || {};
  const mc = (data && data.monte_carlo) || {};
  const mcDd = (mc && mc.max_drawdown_pct) || {};
  const wins = Array.isArray(data && data.windows) ? data.windows : [];
  if (statusEl) {
    statusEl.textContent =
      data && data.status === "insufficient_data"
        ? `Insufficient bars (${data.candles || 0}) for rolling WFO`
        : `WFO: ${wins.length} folds | ${s.total_trades ?? 0} OOS trades (${data.candles || 0} bars)`;
  }
  if (metricsEl) {
    metricsEl.classList.remove("hidden");
    metricsEl.textContent = "";
    const cards = [
      ["OOS Trades", s.total_trades ?? 0],
      ["OOS Win Rate", s.win_rate_pct != null ? formatNumber(s.win_rate_pct, 1) + "%" : "--"],
      ["OOS Net PnL", s.net_pnl != null ? formatSignedUsd(s.net_pnl, 4) : "--"],
      ["Profit Factor", formatProfitFactor(s)],
      ["WFE", data && data.wfe != null ? formatNumber(data.wfe, 2) : "--"],
      ["DSR Prob", dsr.dsr_probability != null ? formatNumber(dsr.dsr_probability * 100, 1) + "%" : "--"],
      ["MC 95% DD", mcDd.p95 != null ? formatNumber(mcDd.p95, 2) + "%" : "--"],
      ["Plateau %", data && data.plateau_score_pct != null ? formatNumber(data.plateau_score_pct, 1) + "%" : "--"],
    ];
    for (const pair of cards) {
      const card = document.createElement("div");
      card.className = "bt-metric-card";
      const lbl = document.createElement("span");
      lbl.className = "bt-metric-label";
      lbl.textContent = pair[0];
      const val = document.createElement("span");
      val.className = "bt-metric-value";
      val.textContent = String(pair[1]);
      card.append(lbl, val);
      metricsEl.appendChild(card);
    }
  }
  renderBacktestEquityCurve(data && data.stitched_equity_curve);
}

function readBacktestFormPayload() {
  const symbol = document.getElementById("bt-symbol").value;
  const interval = document.getElementById("bt-interval").value;
  const detailEl = document.getElementById("bt-detail-interval");
  const timeframeDetail = detailEl ? detailEl.value : "";
  const rawLimit = Number(document.getElementById("bt-limit").value);
  const cacheEl = document.getElementById("bt-use-cache");
  const useCache = Boolean(cacheEl && cacheEl.checked);
  const maxLimit = useCache ? 20000 : 1000;
  const limit = Number.isFinite(rawLimit) && rawLimit > 0 ? Math.min(maxLimit, Math.trunc(rawLimit)) : 500;
  const feeEl = document.getElementById("bt-fee-pct");
  const slipEl = document.getElementById("bt-slippage-bps");
  const simLimitEl = document.getElementById("bt-simulate-limit");

  const payload = { symbol, interval, limit };
  if (timeframeDetail) payload.timeframe_detail = timeframeDetail;
  if (feeEl && feeEl.value !== "") {
    const feeVal = Number(feeEl.value);
    if (Number.isFinite(feeVal)) payload.fee_rate_pct = feeVal;
  }
  if (slipEl && slipEl.value !== "") {
    const slipVal = Number(slipEl.value);
    if (Number.isFinite(slipVal)) payload.slippage_bps = slipVal;
  }
  if (simLimitEl && simLimitEl.checked) payload.simulate_limit_entry = true;
  if (useCache) payload.use_cache = true;
  return payload;
}

function setBacktestButtonsDisabled(disabled) {
  for (const id of ["btn-run-backtest", "btn-validate-backtest", "btn-compare-presets"]) {
    const el = document.getElementById(id);
    if (el) el.disabled = disabled;
  }
}

export function initBacktest(onUnauthorized) {
  const form = document.getElementById("backtest-form");
  if (!form) return;
  const limitInput = document.getElementById("bt-limit");
  const cacheCheckbox = document.getElementById("bt-use-cache");
  const syncLimitBounds = () => {
    if (!limitInput) return;
    const maxVal = cacheCheckbox && cacheCheckbox.checked ? 20000 : 1000;
    limitInput.max = String(maxVal);
    if (Number(limitInput.value) > maxVal) limitInput.value = String(maxVal);
  };
  if (cacheCheckbox) {
    cacheCheckbox.addEventListener("change", syncLimitBounds);
  }
  syncLimitBounds();

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.token) {
      showBanner("Connect with admin token first.", "warn");
      return;
    }
    const statusEl = document.getElementById("backtest-status");
    const comparePanel = document.getElementById("bt-compare-panel");
    if (comparePanel) comparePanel.classList.add("hidden");
    if (statusEl) statusEl.textContent = "Running...";
    setBacktestButtonsDisabled(true);
    try {
      const bodyPayload = readBacktestFormPayload();
      const res = await apiFetch(state.token, "/api/v1/backtest/run", {
        method: "POST",
        body: JSON.stringify(bodyPayload),
      });
      renderBacktestResult(res);
    } catch (err) {
      clearBacktestOutput();
      if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
        onUnauthorized();
      } else {
        if (statusEl) statusEl.textContent = "Failed";
        showBanner("Backtest failed: " + err.message, "error");
      }
    } finally {
      setBacktestButtonsDisabled(!state.token);
    }
  });

  const validateBtn = document.getElementById("btn-validate-backtest");
  if (validateBtn) {
    validateBtn.addEventListener("click", async () => {
      if (!state.token) {
        showBanner("Connect with admin token first.", "warn");
        return;
      }
      const statusEl = document.getElementById("backtest-status");
      const comparePanel = document.getElementById("bt-compare-panel");
      if (comparePanel) comparePanel.classList.add("hidden");
      if (statusEl) statusEl.textContent = "Validating (WFO + Monte Carlo)...";
      setBacktestButtonsDisabled(true);
      try {
        const bodyPayload = {
          ...readBacktestFormPayload(),
          n_windows: 4,
          monte_carlo_runs: 500,
          embargo_bars: readEmbargoBars(),
        };
        const res = await apiFetch(state.token, "/api/v1/backtest/validate", {
          method: "POST",
          body: JSON.stringify(bodyPayload),
        });
        renderValidationResult(res);
        showToast("Quant validation complete", "success");
      } catch (err) {
        clearBacktestOutput();
        if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
          onUnauthorized();
        } else {
          if (statusEl) statusEl.textContent = "Validation failed";
          showBanner("Validation failed: " + err.message, "error");
        }
      } finally {
        setBacktestButtonsDisabled(!state.token);
      }
    });
  }

  const compareBtn = document.getElementById("btn-compare-presets");
  if (compareBtn) {
    compareBtn.addEventListener("click", async () => {
      if (!state.token) {
        showBanner("Connect with admin token first.", "warn");
        return;
      }
      const statusEl = document.getElementById("backtest-status");
      if (statusEl) statusEl.textContent = "Comparing 3 presets...";
      setBacktestButtonsDisabled(true);
      try {
        const bodyPayload = readBacktestFormPayload();
        const res = await apiFetch(state.token, "/api/v1/backtest/compare", {
          method: "POST",
          body: JSON.stringify(bodyPayload),
        });
        renderCompareResults(res);
        showToast("Preset comparison complete", "success");
      } catch (err) {
        clearBacktestOutput();
        if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
          onUnauthorized();
        } else {
          if (statusEl) statusEl.textContent = "Compare failed";
          showBanner("Preset comparison failed: " + err.message, "error");
        }
      } finally {
        setBacktestButtonsDisabled(!state.token);
      }
    });
  }
}
