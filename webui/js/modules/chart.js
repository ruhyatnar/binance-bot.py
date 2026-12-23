import { apiFetch } from "./api.js?v=13";
import { formatPrice, normalizeCandle, toFiniteOrNull } from "./format.js?v=13";
import { showBanner, showToast } from "./modals.js?v=13";
import { dom, state } from "./state.js?v=13";
import { getChartPalette, getTheme, onThemeChange } from "./theme.js?v=13";

const OVERLAY_STORAGE_KEY = "bb_chart_overlays";
const EMA_FAST_PERIOD = 9;
const EMA_SLOW_PERIOD = 21;
let activePriceLines = [];
let chartThemeUnsub = null;
let emaFastState = null;
let emaSlowState = null;

export function getChartOverlays() {
  const defaults = { vol: true, ema: true, brackets: true, markers: true };
  try {
    const raw = localStorage.getItem(OVERLAY_STORAGE_KEY);
    if (!raw) return defaults;
    return Object.assign(defaults, JSON.parse(raw) || {});
  } catch {
    return defaults;
  }
}

export function setChartOverlay(key, enabled) {
  const next = getChartOverlays();
  if (!(key in next)) return next;
  next[key] = Boolean(enabled);
  try {
    localStorage.setItem(OVERLAY_STORAGE_KEY, JSON.stringify(next));
  } catch {
    // ignore storage errors
  }
  applyOverlayVisibility();
  return next;
}

function computeEmaSeries(candles, period) {
  if (!Array.isArray(candles) || candles.length === 0) return [];
  const k = 2 / (period + 1);
  let ema = candles[0].close;
  const out = [];
  for (let i = 0; i < candles.length; i++) {
    const c = candles[i];
    ema = i === 0 ? c.close : c.close * k + ema * (1 - k);
    out.push({ time: c.time, value: ema });
  }
  return out;
}

function seedEmaState(series) {
  if (!Array.isArray(series) || series.length === 0) return null;
  const last = series[series.length - 1];
  const prev = series.length >= 2 ? series[series.length - 2] : null;
  return {
    time: last.time,
    prevValue: prev ? prev.value : null,
    value: last.value,
  };
}

function resetEmaStates() {
  emaFastState = null;
  emaSlowState = null;
}

function stepEmaState(emaState, period, bar, hist) {
  if (!bar || !Number.isFinite(bar.close)) return null;
  const k = 2 / (period + 1);
  if (!emaState || emaState.time === null) {
    if (Array.isArray(hist) && hist.length > 1) {
      return seedEmaState(computeEmaSeries(hist, period));
    }
    return { time: bar.time, prevValue: null, value: bar.close };
  }
  if (bar.time === emaState.time) {
    const value =
      emaState.prevValue === null
        ? bar.close
        : bar.close * k + emaState.prevValue * (1 - k);
    return { time: bar.time, prevValue: emaState.prevValue, value };
  }
  if (bar.time > emaState.time) {
    const prevValue = emaState.value;
    const value = bar.close * k + prevValue * (1 - k);
    return { time: bar.time, prevValue, value };
  }
  return seedEmaState(computeEmaSeries(hist, period));
}

function computeLocalRsi14(candles) {
  const period = 14;
  if (!Array.isArray(candles) || candles.length < period + 1) return null;
  let gainSum = 0;
  let lossSum = 0;
  for (let i = 1; i <= period; i++) {
    const diff = candles[i].close - candles[i - 1].close;
    if (diff >= 0) gainSum += diff;
    else lossSum += -diff;
  }
  let avgGain = gainSum / period;
  let avgLoss = lossSum / period;
  for (let i = period + 1; i < candles.length; i++) {
    const diff = candles[i].close - candles[i - 1].close;
    const gain = diff > 0 ? diff : 0;
    const loss = diff < 0 ? -diff : 0;
    avgGain = (avgGain * (period - 1) + gain) / period;
    avgLoss = (avgLoss * (period - 1) + loss) / period;
  }
  if (avgLoss === 0) return avgGain > 0 ? 100 : 50;
  const rs = avgGain / avgLoss;
  return 100 - 100 / (1 + rs);
}

function computeLocalAdx14(candles) {
  const period = 14;
  if (!Array.isArray(candles) || candles.length < period * 2 + 1) return null;
  const trs = [];
  const plusDms = [];
  const minusDms = [];
  for (let i = 1; i < candles.length; i++) {
    const cur = candles[i];
    const prev = candles[i - 1];
    const upMove = cur.high - prev.high;
    const downMove = prev.low - cur.low;
    plusDms.push(upMove > downMove && upMove > 0 ? upMove : 0);
    minusDms.push(downMove > upMove && downMove > 0 ? downMove : 0);
    trs.push(Math.max(cur.high - cur.low, Math.abs(cur.high - prev.close), Math.abs(cur.low - prev.close)));
  }
  let smTr = 0;
  let smPlus = 0;
  let smMinus = 0;
  for (let i = 0; i < period; i++) {
    smTr += trs[i];
    smPlus += plusDms[i];
    smMinus += minusDms[i];
  }
  const dxList = [];
  const pushDx = () => {
    if (smTr <= 0) {
      dxList.push(0);
      return;
    }
    const pdi = (100 * smPlus) / smTr;
    const mdi = (100 * smMinus) / smTr;
    const denom = pdi + mdi;
    dxList.push(denom > 0 ? (100 * Math.abs(pdi - mdi)) / denom : 0);
  };
  pushDx();
  for (let i = period; i < trs.length; i++) {
    smTr = smTr - smTr / period + trs[i];
    smPlus = smPlus - smPlus / period + plusDms[i];
    smMinus = smMinus - smMinus / period + minusDms[i];
    pushDx();
  }
  if (dxList.length < period) return null;
  let adx = 0;
  for (let i = 0; i < period; i++) adx += dxList[i];
  adx /= period;
  for (let i = period; i < dxList.length; i++) {
    adx = (adx * (period - 1) + dxList[i]) / period;
  }
  return Number.isFinite(adx) ? adx : null;
}

function computeLocalAtrPct(candles) {
  if (!Array.isArray(candles) || candles.length < 15) return null;
  const start = candles.length - 14;
  let trSum = 0;
  for (let i = start; i < candles.length; i++) {
    const cur = candles[i];
    const prevClose = candles[i - 1].close;
    const tr = Math.max(
      cur.high - cur.low,
      Math.abs(cur.high - prevClose),
      Math.abs(cur.low - prevClose)
    );
    trSum += tr;
  }
  const lastClose = candles[candles.length - 1].close;
  if (!lastClose || lastClose <= 0) return null;
  return ((trSum / 14) / lastClose) * 100;
}

export function applyOverlayVisibility() {
  const overlays = getChartOverlays();
  if (state.volumeSeries) {
    state.volumeSeries.applyOptions({ visible: overlays.vol });
  }
  if (state.emaFastSeries) {
    state.emaFastSeries.applyOptions({ visible: overlays.ema });
  }
  if (state.emaSlowSeries) {
    state.emaSlowSeries.applyOptions({ visible: overlays.ema });
  }
  const snap = state.lastSnapshot;
  syncPositionPriceLines(snap ? snap.positions : [], state.selectedSymbol);
  syncTradeMarkers(state.lastTrades, state.selectedSymbol);

  document.querySelectorAll("[data-chart-overlay]").forEach((btn) => {
    const key = btn.dataset.chartOverlay;
    btn.classList.toggle("active", Boolean(overlays[key]));
    btn.setAttribute("aria-pressed", String(Boolean(overlays[key])));
  });
}

function renderSeriesDataFromHistory(candles) {
  const palette = getChartPalette(getTheme());
  if (state.candleSeries) {
    state.candleSeries.setData(
      candles.map((c) => ({
        time: c.time,
        open: c.open,
        high: c.high,
        low: c.low,
        close: c.close,
      }))
    );
  }
  if (state.volumeSeries) {
    state.volumeSeries.setData(
      candles.map((c) => ({
        time: c.time,
        value: c.volume || 0,
        color: c.close >= c.open ? palette.volUp : palette.volDown,
      }))
    );
  }
  if (state.emaFastSeries) {
    const ema9 = computeEmaSeries(candles, EMA_FAST_PERIOD);
    emaFastState = seedEmaState(ema9);
    state.emaFastSeries.setData(ema9);
  } else {
    emaFastState = null;
  }
  if (state.emaSlowSeries) {
    const ema21 = computeEmaSeries(candles, EMA_SLOW_PERIOD);
    emaSlowState = seedEmaState(ema21);
    state.emaSlowSeries.setData(ema21);
  } else {
    emaSlowState = null;
  }
}

export function clearChartSeries() {
  state.lastCandleTime = null;
  state.lastCandleBar = null;
  state.candleHistory = [];
  state.candleLoadedSymbol = "";
  state.candleLoadingSymbol = "";
  resetEmaStates();
  if (state.candleSeries) {
    try {
      state.candleSeries.setData([]);
      if (state.volumeSeries) state.volumeSeries.setData([]);
      if (state.emaFastSeries) state.emaFastSeries.setData([]);
      if (state.emaSlowSeries) state.emaSlowSeries.setData([]);
    } catch {
      // ignore transient clear errors
    }
  }
  syncPositionPriceLines([], state.selectedSymbol);
  syncTradeMarkers([], state.selectedSymbol);
}

export function syncPositionPriceLines(positions, symbol) {
  if (!state.candleSeries) return;
  for (const line of activePriceLines) {
    try {
      state.candleSeries.removePriceLine(line);
    } catch {
      // ignore stale handle
    }
  }
  activePriceLines = [];

  const overlays = getChartOverlays();
  if (!overlays.brackets) return;

  const sym = String(symbol || state.selectedSymbol || "").toUpperCase();
  const list = Array.isArray(positions) ? positions : [];
  const palette = getChartPalette(getTheme());
  const lineStyleDashed = window.LightweightCharts?.LineStyle?.Dashed ?? 2;
  const lineStyleDotted = window.LightweightCharts?.LineStyle?.Dotted ?? 1;

  for (const pos of list) {
    if (!pos || String(pos.symbol || "").toUpperCase() !== sym) continue;
    const entry = Number(pos.entry_price);
    const sl = Number(pos.stop_loss_price);
    const tp = Number(pos.take_profit_price);

    if (Number.isFinite(entry) && entry > 0) {
      activePriceLines.push(
        state.candleSeries.createPriceLine({
          price: entry,
          color: palette.text,
          lineWidth: 1,
          lineStyle: lineStyleDotted,
          axisLabelVisible: true,
          title: `ENTRY #${pos.id ?? ""}`.trim(),
        })
      );
    }
    if (Number.isFinite(sl) && sl > 0) {
      const isBe = Number.isFinite(entry) && sl >= entry;
      activePriceLines.push(
        state.candleSeries.createPriceLine({
          price: sl,
          color: isBe ? palette.emaSlow : palette.down,
          lineWidth: 1,
          lineStyle: lineStyleDashed,
          axisLabelVisible: true,
          title: isBe ? "BE/TRAIL SL" : "SL",
        })
      );
    }
    if (Number.isFinite(tp) && tp > 0) {
      activePriceLines.push(
        state.candleSeries.createPriceLine({
          price: tp,
          color: palette.up,
          lineWidth: 1,
          lineStyle: 0,
          axisLabelVisible: true,
          title: "TP",
        })
      );
    }
  }
}

export function syncTradeMarkers(trades, symbol) {
  if (!state.candleSeries || typeof state.candleSeries.setMarkers !== "function") return;
  const overlays = getChartOverlays();
  const candles = Array.isArray(state.candleHistory) ? state.candleHistory : [];
  if (!overlays.markers || candles.length === 0 || !Array.isArray(trades)) {
    state.candleSeries.setMarkers([]);
    return;
  }

  const sym = String(symbol || state.selectedSymbol || "").toUpperCase();
  const minTime = candles[0].time;
  const maxTime = candles[candles.length - 1].time;
  const palette = getChartPalette(getTheme());
  const markers = [];

  const snapTime = (rawTs) => {
    if (!rawTs) return null;
    const ms = typeof rawTs === "number" ? (rawTs > 1e12 ? rawTs : rawTs * 1000) : Date.parse(rawTs);
    if (!Number.isFinite(ms)) return null;
    const sec = Math.floor(ms / 1000);
    if (sec < minTime || sec > maxTime + 3600) return null;
    let nearest = candles[0].time;
    let bestDiff = Math.abs(nearest - sec);
    for (let i = 1; i < candles.length; i++) {
      const d = Math.abs(candles[i].time - sec);
      if (d < bestDiff) {
        bestDiff = d;
        nearest = candles[i].time;
      }
    }
    return nearest;
  };

  for (const t of trades) {
    if (!t || String(t.symbol || "").toUpperCase() !== sym) continue;
    const openT = snapTime(t.opened_at);
    if (openT !== null) {
      markers.push({
        time: openT,
        position: "belowBar",
        color: palette.up,
        shape: "arrowUp",
        text: `BUY @ ${formatPrice(t.entry_price)}`,
      });
    }
    const closeT = snapTime(t.closed_at);
    if (closeT !== null) {
      markers.push({
        time: closeT,
        position: "aboveBar",
        color: palette.down,
        shape: "arrowDown",
        text: `${t.exit_reason || "SELL"}`,
      });
    }
  }
  markers.sort((a, b) => a.time - b.time);
  try {
    state.candleSeries.setMarkers(markers);
  } catch {
    // Ignore transient marker errors
  }
}

export function updateChartIndicatorStrip() {
  const snap = state.lastSnapshot;
  const sym = state.selectedSymbol;
  const diag = snap && snap.signal_diagnostics ? snap.signal_diagnostics[sym] : null;
  const book = snap && snap.depth_by_symbol ? snap.depth_by_symbol[sym] : null;
  const scCands = snap && snap.screener && Array.isArray(snap.screener.candidates)
    ? snap.screener.candidates
    : [];
  const scRow = scCands.find((c) => String(c.symbol || "").toUpperCase() === sym) || null;
  const candles = Array.isArray(state.candleHistory) ? state.candleHistory : [];

  const adxEl = document.getElementById("ind-adx");
  const rsiEl = document.getElementById("ind-rsi");
  const atrEl = document.getElementById("ind-atr");
  const volEl = document.getElementById("ind-vol-ratio");
  const spdEl = document.getElementById("ind-spread-bps");

  let adx = scRow && toFiniteOrNull(scRow.adx) !== null ? toFiniteOrNull(scRow.adx) : toFiniteOrNull(diag && diag.adx);
  if (adx === null) {
    adx = computeLocalAdx14(candles);
  }
  if (adxEl) {
    if (adx !== null) {
      adxEl.textContent = adx.toFixed(1);
      adxEl.title = "";
    } else if (snap && snap.screener && snap.screener.enabled === false) {
      adxEl.textContent = "Screener off";
      adxEl.title = "Pair screener is disabled; waiting for 29+ candles for local ADX";
    } else {
      adxEl.textContent = "--";
      adxEl.title = "";
    }
  }

  let rsi = scRow && toFiniteOrNull(scRow.rsi) !== null ? toFiniteOrNull(scRow.rsi) : toFiniteOrNull(diag && diag.rsi);
  if (rsi === null) {
    const localRsi = computeLocalRsi14(candles);
    if (localRsi !== null) rsi = localRsi;
  }
  if (rsiEl) {
    rsiEl.classList.remove("positive", "negative");
    if (rsi !== null) {
      rsiEl.textContent = rsi.toFixed(1);
      if (rsi >= 70) rsiEl.classList.add("negative");
      else if (rsi <= 35) rsiEl.classList.add("positive");
    } else {
      rsiEl.textContent = "--";
    }
  }

  let atrPct = toFiniteOrNull(diag && diag.atr_pct);
  if (atrPct === null) {
    const localAtr = computeLocalAtrPct(candles);
    if (localAtr !== null) atrPct = localAtr;
  }
  if (atrEl) atrEl.textContent = atrPct !== null ? atrPct.toFixed(2) + "%" : "--";

  const volRatio = toFiniteOrNull(diag && diag.vol_ratio);
  if (volEl) volEl.textContent = volRatio !== null ? volRatio.toFixed(2) + "x" : "--";

  const spreadPct = toFiniteOrNull(book ? book.spread_pct : diag && diag.spread_pct);
  if (spdEl) {
    spdEl.textContent = spreadPct !== null ? (spreadPct * 100).toFixed(1) + " bps" : "--";
  }

  const activeTf = state.chartViewInterval || state.klineInterval || (snap && snap.kline_interval) || "";
  document.querySelectorAll("[data-chart-tf]").forEach((btn) => {
    const isActive = btn.dataset.chartTf === activeTf;
    btn.classList.toggle("active", isActive);
    btn.setAttribute("aria-pressed", String(isActive));
  });
}

function bindChartToolbarControls(onUnauthorized = null) {
  document.querySelectorAll("[data-chart-overlay]").forEach((btn) => {
    if (btn.dataset.bound === "1") return;
    btn.dataset.bound = "1";
    btn.addEventListener("click", () => {
      const key = btn.dataset.chartOverlay;
      const cur = getChartOverlays();
      setChartOverlay(key, !cur[key]);
    });
  });

  document.querySelectorAll("[data-chart-tf]").forEach((btn) => {
    if (btn.dataset.bound === "1") return;
    btn.dataset.bound = "1";
    btn.addEventListener("click", async () => {
      const tf = btn.dataset.chartTf;
      if (!tf || !state.token) {
        showBanner("Connect with admin token to switch chart timeframe.", "warn");
        return;
      }
      if ((state.chartViewInterval || state.klineInterval) === tf) return;
      const prevTf = state.chartViewInterval;
      const prevFitKey = state.chartFittedKey;
      btn.disabled = true;
      btn.setAttribute("aria-busy", "true");
      try {
        const ok = await loadHistoricalCandles(state.selectedSymbol, onUnauthorized, tf);
        if (ok) {
          state.chartViewInterval = tf;
          updateChartIndicatorStrip();
          showToast(`Viewing ${tf} chart`, "info");
        } else {
          state.chartViewInterval = prevTf;
          state.chartFittedKey = prevFitKey;
          updateChartIndicatorStrip();
        }
      } finally {
        btn.disabled = false;
        btn.removeAttribute("aria-busy");
      }
    });
  });
}

export function showChartFallback(message) {
  if (!dom.chartFallback) return;
  dom.chartFallback.textContent = message;
  dom.chartFallback.classList.remove("hidden");
}

export function hideChartFallback() {
  if (!dom.chartFallback) return;
  dom.chartFallback.textContent = "";
  dom.chartFallback.classList.add("hidden");
}

export function initChart(onUnauthorized = null) {
  if (
    typeof window.LightweightCharts === "undefined" ||
    typeof window.LightweightCharts.createChart !== "function"
  ) {
    showChartFallback(
      "Chart unavailable: TradingView Lightweight Charts library could not be loaded."
    );
    if (dom.chartMeta) dom.chartMeta.textContent = "Chart offline";
    return;
  }

  hideChartFallback();

  const palette = getChartPalette(getTheme());
  const chart = window.LightweightCharts.createChart(dom.chartContainer, {
    layout: {
      background: { color: palette.bg },
      textColor: palette.text,
    },
    grid: {
      vertLines: { color: palette.grid },
      horzLines: { color: palette.grid },
    },
    crosshair: {
      mode: window.LightweightCharts.CrosshairMode
        ? window.LightweightCharts.CrosshairMode.Normal
        : 0,
    },
    rightPriceScale: {
      borderColor: palette.border,
    },
    timeScale: {
      borderColor: palette.border,
      timeVisible: true,
      secondsVisible: false,
    },
    width: dom.chartContainer.clientWidth || 600,
    height: dom.chartContainer.clientHeight || 380,
  });

  const candleSeries = chart.addCandlestickSeries({
    upColor: palette.up,
    downColor: palette.down,
    borderUpColor: palette.up,
    borderDownColor: palette.down,
    wickUpColor: palette.up,
    wickDownColor: palette.down,
  });

  const volumeSeries = chart.addHistogramSeries({
    priceFormat: { type: "volume" },
    priceScaleId: "",
  });
  volumeSeries.priceScale().applyOptions({
    scaleMargins: { top: 0.82, bottom: 0 },
  });

  const emaFastSeries = chart.addLineSeries({
    color: palette.emaFast,
    lineWidth: 1.5,
    priceLineVisible: false,
    lastValueVisible: false,
  });

  const emaSlowSeries = chart.addLineSeries({
    color: palette.emaSlow,
    lineWidth: 1.5,
    priceLineVisible: false,
    lastValueVisible: false,
  });

  state.chart = chart;
  state.candleSeries = candleSeries;
  state.volumeSeries = volumeSeries;
  state.emaFastSeries = emaFastSeries;
  state.emaSlowSeries = emaSlowSeries;
  resetEmaStates();

  bindChartToolbarControls(onUnauthorized);
  applyOverlayVisibility();
  updateChartIndicatorStrip();

  if (typeof chartThemeUnsub === "function") {
    chartThemeUnsub();
    chartThemeUnsub = null;
  }
  chartThemeUnsub = onThemeChange((nextPalette) => {
    if (!state.chart || !state.candleSeries) return;
    state.chart.applyOptions({
      layout: {
        background: { color: nextPalette.bg },
        textColor: nextPalette.text,
      },
      grid: {
        vertLines: { color: nextPalette.grid },
        horzLines: { color: nextPalette.grid },
      },
      rightPriceScale: { borderColor: nextPalette.border },
      timeScale: { borderColor: nextPalette.border },
    });
    state.candleSeries.applyOptions({
      upColor: nextPalette.up,
      downColor: nextPalette.down,
      borderUpColor: nextPalette.up,
      borderDownColor: nextPalette.down,
      wickUpColor: nextPalette.up,
      wickDownColor: nextPalette.down,
    });
    if (state.emaFastSeries) state.emaFastSeries.applyOptions({ color: nextPalette.emaFast });
    if (state.emaSlowSeries) state.emaSlowSeries.applyOptions({ color: nextPalette.emaSlow });
    if (Array.isArray(state.candleHistory) && state.candleHistory.length > 0) {
      renderSeriesDataFromHistory(state.candleHistory);
    }
    const snap = state.lastSnapshot;
    syncPositionPriceLines(snap ? snap.positions : [], state.selectedSymbol);
    syncTradeMarkers(state.lastTrades, state.selectedSymbol);
  });

  if (state.chartResizeRaf !== null && typeof cancelAnimationFrame === "function") {
    cancelAnimationFrame(state.chartResizeRaf);
    state.chartResizeRaf = null;
  }
  if (state.chartResizeObserver) {
    state.chartResizeObserver.disconnect();
    state.chartResizeObserver = null;
  }
  if (state.chartResizeHandler) {
    window.removeEventListener("resize", state.chartResizeHandler);
    state.chartResizeHandler = null;
  }

  function scheduleChartResize() {
    if (state.chartResizeRaf !== null) return;
    const applySize = () => {
      state.chartResizeRaf = null;
      if (!state.chart || !dom.chartContainer) return;
      const w = dom.chartContainer.clientWidth;
      const h = dom.chartContainer.clientHeight;
      if (w > 0 && h > 0) {
        state.chart.applyOptions({ width: w, height: h });
      }
    };
    if (typeof requestAnimationFrame === "function") {
      state.chartResizeRaf = requestAnimationFrame(applySize);
    } else {
      applySize();
    }
  }

  state.scheduleChartResize = scheduleChartResize;

  if (typeof ResizeObserver === "function") {
    const ro = new ResizeObserver(scheduleChartResize);
    ro.observe(dom.chartContainer);
    state.chartResizeObserver = ro;
  } else {
    window.addEventListener("resize", scheduleChartResize);
    state.chartResizeHandler = scheduleChartResize;
  }
}

export async function loadHistoricalCandles(symbol, onUnauthorized, overrideInterval = null) {
  const effectiveTf = overrideInterval || state.chartViewInterval || state.klineInterval || "";
  const tfTag = effectiveTf ? ` (${effectiveTf})` : "";
  if (!overrideInterval && dom.chartTitle) {
    dom.chartTitle.textContent = symbol + " Candlestick Chart" + tfTag;
  }
  if (!state.token) {
    if (dom.chartMeta) dom.chartMeta.textContent = "Connect to load candles";
    return false;
  }

  if (state.candleAbortController) {
    try {
      state.candleAbortController.abort();
    } catch {
      // ignore
    }
  }
  const ac = typeof AbortController === "function" ? new AbortController() : null;
  state.candleAbortController = ac;

  const reqId = ++state.candleRequestSeq;
  state.candleLoadingSymbol = symbol;
  if (dom.chartMeta) dom.chartMeta.textContent = "Loading candles...";

  try {
    const querySuffix = effectiveTf ? `?interval=${encodeURIComponent(effectiveTf)}` : "";
    const payload = await apiFetch(
      state.token,
      "/api/v1/candles/" + encodeURIComponent(symbol) + querySuffix,
      ac ? { signal: ac.signal } : undefined
    );
    if (reqId !== state.candleRequestSeq) return false;

    if (dom.chartTitle) dom.chartTitle.textContent = symbol + " Candlestick Chart" + tfTag;
    const rawList = Array.isArray(payload && payload.candles) ? payload.candles : [];
    const dedupMap = new Map();
    for (let i = 0; i < rawList.length; i++) {
      const bar = normalizeCandle(rawList[i]);
      if (bar) dedupMap.set(bar.time, bar);
    }
    const candles = Array.from(dedupMap.values()).sort((a, b) => a.time - b.time);

    const latest = candles.length > 0 ? candles[candles.length - 1] : null;
    state.candleHistory = candles;
    state.lastCandleTime = latest ? latest.time : null;
    state.lastCandleBar = latest ? Object.assign({}, latest) : null;
    state.candleLoadedSymbol = symbol;
    resetEmaStates();

    if (state.candleSeries) {
      renderSeriesDataFromHistory(candles);
      const fitKey = `${symbol}:${effectiveTf}`;
      if (candles.length > 0 && state.chart && state.chartFittedKey !== fitKey) {
        state.chart.timeScale().fitContent();
        state.chartFittedKey = fitKey;
      }
      if (candles.length > 0) {
        hideChartFallback();
        if (dom.chartMeta) {
          dom.chartMeta.textContent = `${candles.length} bars${tfTag}`;
        }
      } else if (dom.chartMeta) {
        dom.chartMeta.textContent = "No candle history yet";
      }
      const snap = state.lastSnapshot;
      syncPositionPriceLines(snap ? snap.positions : [], symbol);
      syncTradeMarkers(state.lastTrades, symbol);
      updateChartIndicatorStrip();
    } else if (dom.chartMeta) {
      dom.chartMeta.textContent = candles.length + " bars (chart offline)";
    }
    return true;
  } catch (err) {
    if (err && err.name === "AbortError") return false;
    if (reqId !== state.candleRequestSeq) return false;
    if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
      onUnauthorized();
    } else if (dom.chartMeta) {
      dom.chartMeta.textContent = "Candle load failed: " + err.message;
    }
    return false;
  } finally {
    if (reqId === state.candleRequestSeq) {
      state.candleLoadingSymbol = "";
    }
  }
}

export function updateLatestCandle(latestCandles) {
  if (!state.candleSeries || !latestCandles || typeof latestCandles !== "object") return;
  if (state.candleLoadedSymbol !== state.selectedSymbol) return;
  if (state.chartViewInterval && state.klineInterval && state.chartViewInterval !== state.klineInterval) {
    return;
  }
  const raw = latestCandles[state.selectedSymbol];
  if (!raw) return;

  const bar = normalizeCandle(raw);
  if (!bar) return;

  if (state.lastCandleTime !== null && bar.time < state.lastCandleTime) {
    return;
  }
  try {
    state.candleSeries.update({
      time: bar.time,
      open: bar.open,
      high: bar.high,
      low: bar.low,
      close: bar.close,
    });
    const hist = Array.isArray(state.candleHistory) ? state.candleHistory : [];
    if (hist.length > 0 && hist[hist.length - 1].time === bar.time) {
      hist[hist.length - 1] = bar;
    } else {
      hist.push(bar);
      if (hist.length > 1000) hist.shift();
    }
    state.candleHistory = hist;

    const palette = getChartPalette(getTheme());
    if (state.volumeSeries) {
      state.volumeSeries.update({
        time: bar.time,
        value: bar.volume || 0,
        color: bar.close >= bar.open ? palette.volUp : palette.volDown,
      });
    }
    if (state.emaFastSeries && hist.length > 0) {
      const nextFast = stepEmaState(emaFastState, EMA_FAST_PERIOD, bar, hist);
      if (nextFast) {
        state.emaFastSeries.update({ time: nextFast.time, value: nextFast.value });
        emaFastState = nextFast;
      }
    }
    if (state.emaSlowSeries && hist.length > 0) {
      const nextSlow = stepEmaState(emaSlowState, EMA_SLOW_PERIOD, bar, hist);
      if (nextSlow) {
        state.emaSlowSeries.update({ time: nextSlow.time, value: nextSlow.value });
        emaSlowState = nextSlow;
      }
    }
    state.lastCandleTime = bar.time;
    state.lastCandleBar = Object.assign({}, bar);
    updateChartIndicatorStrip();
  } catch {
    // Ignore out-of-order updates during historical refresh
  }
}

export function updateLiveMidPriceCandle(depthBySymbol) {
  if (!state.candleSeries || !state.lastCandleBar || !depthBySymbol) return;
  if (state.candleLoadedSymbol !== state.selectedSymbol) return;
  if (state.chartViewInterval && state.klineInterval && state.chartViewInterval !== state.klineInterval) {
    return;
  }
  const book = depthBySymbol[state.selectedSymbol];
  if (!book) return;
  const mid = Number(book.mid_price);
  if (!Number.isFinite(mid) || mid <= 0) return;

  const prev = state.lastCandleBar;
  if (prev.close === mid && mid >= prev.low && mid <= prev.high) return;

  const updated = {
    time: prev.time,
    open: prev.open,
    high: Math.max(prev.high, mid),
    low: Math.min(prev.low, mid),
    close: mid,
  };
  try {
    state.candleSeries.update(updated);
    state.lastCandleBar = updated;
  } catch {
    // Ignore transient chart update errors
  }
}
