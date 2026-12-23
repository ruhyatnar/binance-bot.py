import { formatNumber, formatPrice, formatSignedUsd } from "./format.js?v=13";
import { state } from "./state.js?v=13";
import { getChartPalette, getTheme, onThemeChange } from "./theme.js?v=13";

const SVG_NS = "http://www.w3.org/2000/svg";

const priceTrails = new Map();
let lastPerfSig = null;
let lastPortfolioSig = null;
let lastHeatmapSig = null;
let lastSelectSymbolHandler = null;
let widgetThemeBound = false;

function getSliceColors(theme = getTheme()) {
  const palette = getChartPalette(theme);
  const isLight = theme === "light";
  return [
    palette.emaFast,
    palette.up,
    palette.emaSlow,
    isLight ? "#0e7490" : "#06b6d4",
    isLight ? "#7c3aed" : "#a855f7",
    palette.text,
  ];
}

function hexToRgba(hex, alpha) {
  const clean = String(hex || "").replace("#", "");
  if (clean.length !== 6) return "";
  const r = parseInt(clean.slice(0, 2), 16);
  const g = parseInt(clean.slice(2, 4), 16);
  const b = parseInt(clean.slice(4, 6), 16);
  if (!Number.isFinite(r) || !Number.isFinite(g) || !Number.isFinite(b)) return "";
  return `rgba(${r}, ${g}, ${b}, ${alpha.toFixed(2)})`;
}

function ensureWidgetThemeListener() {
  if (widgetThemeBound) return;
  widgetThemeBound = true;
  onThemeChange(() => {
    lastPortfolioSig = null;
    lastHeatmapSig = null;
    const snap = state.lastSnapshot;
    renderPortfolioCard(snap, lastSelectSymbolHandler);
    renderHeatmapCard(snap, lastSelectSymbolHandler);
  });
}

function svgEl(tag, attrs = {}) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    el.setAttribute(k, String(v));
  }
  return el;
}

export function resetWidgetCaches() {
  lastPerfSig = null;
  lastPortfolioSig = null;
  lastHeatmapSig = null;
  priceTrails.clear();
}

function recordSymbolTrails(snap) {
  const depth = (snap && snap.depth_by_symbol) || {};
  const latest = (snap && snap.latest_candles) || {};
  const symbols = Array.isArray(snap && snap.symbols) && snap.symbols.length
    ? snap.symbols
    : state.knownSymbols;
  const keepSet = new Set(symbols.map((s) => String(s || "").toUpperCase()).filter(Boolean));
  for (const cachedSym of priceTrails.keys()) {
    if (!keepSet.has(cachedSym)) priceTrails.delete(cachedSym);
  }

  for (const sym of keepSet) {
    const mid = Number(depth[sym]?.mid_price ?? latest[sym]?.close);
    if (!Number.isFinite(mid) || mid <= 0) continue;
    let trail = priceTrails.get(sym);
    if (!trail) {
      trail = [];
      priceTrails.set(sym, trail);
    }
    if (trail.length === 0 || trail[trail.length - 1] !== mid) {
      trail.push(mid);
      if (trail.length > 20) trail.shift();
    }
  }
}

function renderPerfCard() {
  const root = document.getElementById("widget-perf-card");
  if (!root) return;

  const metrics = state.lastMetrics || {};
  const wins = Number(metrics.wins || 0);
  const losses = Number(metrics.losses || 0);
  const total = Number(metrics.total_trades || wins + losses || 0);
  const winRate = Number(metrics.win_rate_pct || 0);
  const pf = Number(metrics.profit_factor || 0);
  const exp = Number(metrics.expectancy_usdt || 0);
  const curve = Array.isArray(metrics.equity_curve) ? metrics.equity_curve : [];

  const sig = JSON.stringify([wins, losses, total, pf.toFixed(2), exp.toFixed(2), curve.length]);
  if (sig === lastPerfSig) return;
  lastPerfSig = sig;

  const body = document.getElementById("widget-perf-body");
  if (!body) return;
  body.textContent = "";

  const donutWrap = document.createElement("div");
  donutWrap.className = "bento-donut-wrap";

  const svg = svgEl("svg", {
    viewBox: "0 0 96 96",
    width: 88,
    height: 88,
    class: "bento-donut-svg",
    role: "img",
    "aria-label":
      total > 0
        ? `Win and loss breakdown: ${total} trades, ${wins} wins, ${losses} losses, ${winRate.toFixed(1)}% win rate`
        : "No closed trades yet",
  });
  const r = 34;
  const circ = 2 * Math.PI * r;
  svg.appendChild(
    svgEl("circle", {
      cx: 48,
      cy: 48,
      r,
      fill: "none",
      stroke: "var(--border-hairline)",
      "stroke-width": 10,
    })
  );

  if (total > 0) {
    const winRatio = Math.max(0, Math.min(1, wins / total));
    const winLen = circ * winRatio;
    const lossLen = Math.max(0, circ - winLen);

    if (lossLen > 0) {
      svg.appendChild(
        svgEl("circle", {
          cx: 48,
          cy: 48,
          r,
          fill: "none",
          stroke: "var(--semantic-down)",
          "stroke-width": 10,
          "stroke-dasharray": `${lossLen.toFixed(2)} ${circ.toFixed(2)}`,
          "stroke-dashoffset": (-winLen).toFixed(2),
          transform: "rotate(-90 48 48)",
        })
      );
    }
    if (winLen > 0) {
      svg.appendChild(
        svgEl("circle", {
          cx: 48,
          cy: 48,
          r,
          fill: "none",
          stroke: "var(--semantic-up)",
          "stroke-width": 10,
          "stroke-dasharray": `${winLen.toFixed(2)} ${circ.toFixed(2)}`,
          transform: "rotate(-90 48 48)",
        })
      );
    }
  }

  const centerVal = svgEl("text", {
    x: 48,
    y: 45,
    "text-anchor": "middle",
    fill: "var(--text-primary)",
    "font-size": 15,
    "font-weight": 700,
    "font-family": "var(--font-mono)",
  });
  centerVal.textContent = String(total);
  const centerSub = svgEl("text", {
    x: 48,
    y: 60,
    "text-anchor": "middle",
    fill: "var(--text-muted)",
    "font-size": 9,
    "font-weight": 600,
  });
  centerSub.textContent = "TRADES";
  svg.append(centerVal, centerSub);
  donutWrap.appendChild(svg);

  const info = document.createElement("div");
  info.className = "bento-perf-stats";

  const headline = document.createElement("div");
  headline.className = "bento-stat-line";
  const wrSpan = document.createElement("span");
  wrSpan.className = "num bento-stat-strong";
  wrSpan.textContent = `${winRate.toFixed(1)}% WR`;
  const wlSpan = document.createElement("span");
  wlSpan.className = "muted num";
  wlSpan.textContent = `${wins}W / ${losses}L`;
  headline.append(wrSpan, wlSpan);

  const subline = document.createElement("div");
  subline.className = "bento-stat-sub num";
  const pfLabel = pf >= 999.99 ? "∞" : pf.toFixed(2);
  subline.textContent = `PF ${pfLabel} · Exp ${exp > 0 ? "+" : ""}${formatSignedUsd(exp, 2)}`;

  const spark = svgEl("svg", {
    viewBox: "0 0 140 28",
    width: 140,
    height: 28,
    class: "bento-spark",
    "aria-hidden": "true",
  });
  const eqValues = curve.map((p) => Number(p.equity || 0)).slice(-20);
  if (eqValues.length >= 2) {
    const minV = Math.min(...eqValues);
    const maxV = Math.max(...eqValues);
    const span = Math.max(1e-6, maxV - minV);
    const pts = eqValues
      .map((v, i) => {
        const x = (i / (eqValues.length - 1)) * 136 + 2;
        const y = 24 - ((v - minV) / span) * 20;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(" ");
    const lastEq = eqValues[eqValues.length - 1];
    spark.appendChild(
      svgEl("polyline", {
        points: pts,
        fill: "none",
        stroke: lastEq >= 0 ? "var(--semantic-up)" : "var(--semantic-down)",
        "stroke-width": 1.8,
        "stroke-linecap": "round",
        "stroke-linejoin": "round",
      })
    );
  } else {
    spark.appendChild(
      svgEl("line", {
        x1: 2,
        y1: 14,
        x2: 138,
        y2: 14,
        stroke: "var(--border-hairline)",
        "stroke-dasharray": "3 3",
      })
    );
  }

  info.append(headline, subline, spark);
  body.append(donutWrap, info);
}

function renderPortfolioCard(snap, onSelectSymbol) {
  const body = document.getElementById("widget-portfolio-body");
  if (!body) return;

  const rawBal = snap && snap.asset_balances;
  let balances = [];
  if (Array.isArray(rawBal)) {
    balances = rawBal;
  } else if (rawBal && typeof rawBal === "object") {
    balances = Object.entries(rawBal).map(([asset, free]) => ({
      asset,
      free: Number(free || 0),
      locked: 0,
    }));
  }
  const stableAssets = new Set(["USDT", "USDC", "FDUSD", "BUSD", "TUSD", "USDP", "OTHER"]);
  const selectableSet = new Set(
    (Array.isArray(snap && snap.symbols) && snap.symbols.length ? snap.symbols : state.knownSymbols)
      .map((s) => String(s || "").toUpperCase())
      .filter(Boolean)
  );
  const depth = (snap && snap.depth_by_symbol) || {};
  const positions = Array.isArray(snap && snap.positions) ? snap.positions : [];

  const posPriceMap = new Map();
  for (const p of positions) {
    const sym = String(p.symbol || "").toUpperCase();
    const px = Number(depth[sym]?.mid_price || p.entry_price || 0);
    if (sym && px > 0) posPriceMap.set(sym, px);
  }

  const knownQuotes = ["USDT", "FDUSD", "USDC", "BUSD", "TUSD"];
  const findAssetPair = (asset) => {
    for (const q of knownQuotes) {
      const candidate = asset + q;
      if (selectableSet.has(candidate)) return candidate;
    }
    for (const sym of selectableSet) {
      if (sym.startsWith(asset) && sym.length > asset.length) return sym;
    }
    return asset + "USDT";
  };

  const slicesRaw = [];
  for (const item of balances) {
    const asset = String(item.asset || "").trim().toUpperCase();
    const free = Number(item.free || 0);
    const locked = Number(item.locked || 0);
    const totalQty = free + locked;
    if (!asset || !Number.isFinite(totalQty) || totalQty <= 0) continue;

    let usdtVal = 0;
    const targetPair = stableAssets.has(asset) ? "" : findAssetPair(asset);
    if (stableAssets.has(asset)) {
      usdtVal = totalQty;
    } else {
      const px = Number(depth[targetPair]?.mid_price || posPriceMap.get(targetPair) || 0);
      if (px > 0) usdtVal = totalQty * px;
    }
    if (usdtVal >= 0.01) {
      const clickable = !stableAssets.has(asset) && selectableSet.has(targetPair);
      slicesRaw.push({ asset, usdtVal, clickable, targetPair });
    }
  }

  const fallbackUsdtBal = Number(snap?.balance_usdt);
  if (slicesRaw.length === 0 && Number.isFinite(fallbackUsdtBal) && fallbackUsdtBal > 0) {
    slicesRaw.push({ asset: "USDT", usdtVal: fallbackUsdtBal });
  }

  slicesRaw.sort((a, b) => b.usdtVal - a.usdtVal);
  const topSlices = slicesRaw.slice(0, 5);
  if (slicesRaw.length > 5) {
    const otherVal = slicesRaw.slice(5).reduce((acc, s) => acc + s.usdtVal, 0);
    if (otherVal >= 0.01) topSlices.push({ asset: "Other", usdtVal: otherVal });
  }

  const theme = getTheme();
  const sliceColors = getSliceColors(theme);
  const totalUsd = topSlices.reduce((acc, s) => acc + s.usdtVal, 0);
  const sig = JSON.stringify([
    theme,
    totalUsd.toFixed(2),
    topSlices.map((s) => [s.asset, s.usdtVal.toFixed(2)]),
  ]);
  if (sig === lastPortfolioSig) return;
  lastPortfolioSig = sig;

  body.textContent = "";
  if (totalUsd <= 0 || topSlices.length === 0) {
    const empty = document.createElement("div");
    empty.className = "muted bento-empty";
    empty.textContent = "Connect to inspect live Spot wallet allocation";
    body.appendChild(empty);
    return;
  }

  const wrap = document.createElement("div");
  wrap.className = "portfolio-wrap";

  const svg = svgEl("svg", {
    viewBox: "0 0 112 112",
    width: 96,
    height: 96,
    class: "portfolio-svg",
    "aria-hidden": "true",
  });
  const r = 40;
  const circ = 2 * Math.PI * r;

  const centerTop = svgEl("text", {
    x: 56,
    y: 52,
    "text-anchor": "middle",
    fill: "var(--text-primary)",
    "font-size": 12.5,
    "font-weight": 700,
    "font-family": "var(--font-mono)",
  });
  centerTop.textContent = "$" + formatNumber(totalUsd, 2);

  const centerBot = svgEl("text", {
    x: 56,
    y: 67,
    "text-anchor": "middle",
    fill: "var(--text-muted)",
    "font-size": 9,
    "font-weight": 600,
  });
  centerBot.textContent = "WALLET";

  const segNodes = [];
  const legNodes = [];
  let offset = 0;

  const setHovered = (idx) => {
    segNodes.forEach((seg, j) => {
      seg.setAttribute("stroke-width", j === idx ? "13.5" : "11");
      seg.setAttribute("opacity", idx === -1 || j === idx ? "1" : "0.42");
    });
    legNodes.forEach((row, j) => {
      row.classList.toggle("is-highlighted", j === idx);
    });
    if (idx >= 0 && topSlices[idx]) {
      const s = topSlices[idx];
      const pct = (s.usdtVal / totalUsd) * 100;
      centerTop.textContent = `${pct.toFixed(1)}%`;
      centerBot.textContent = s.asset;
    } else {
      centerTop.textContent = "$" + formatNumber(totalUsd, 2);
      centerBot.textContent = "WALLET";
    }
  };

  topSlices.forEach((slice, idx) => {
    const share = slice.usdtVal / totalUsd;
    const dashLen = Math.max(2, circ * share);
    const color = sliceColors[idx % sliceColors.length];
    const seg = svgEl("circle", {
      cx: 56,
      cy: 56,
      r,
      fill: "none",
      stroke: color,
      "stroke-width": 11,
      "stroke-dasharray": `${dashLen.toFixed(2)} ${circ.toFixed(2)}`,
      "stroke-dashoffset": (-offset).toFixed(2),
      transform: "rotate(-90 56 56)",
      style: slice.clickable ? "cursor:pointer" : "cursor:default",
    });
    offset += dashLen;
    seg.addEventListener("mouseenter", () => setHovered(idx));
    seg.addEventListener("mouseleave", () => setHovered(-1));
    seg.addEventListener("click", () => {
      if (slice.clickable && typeof onSelectSymbol === "function") {
        onSelectSymbol(slice.targetPair);
      }
    });
    svg.appendChild(seg);
    segNodes.push(seg);
  });

  svg.append(centerTop, centerBot);

  const legend = document.createElement("div");
  legend.className = "portfolio-legend";
  topSlices.forEach((slice, idx) => {
    const pct = (slice.usdtVal / totalUsd) * 100;
    const row = document.createElement("button");
    row.type = "button";
    row.className = "portfolio-leg-row";
    row.setAttribute(
      "aria-label",
      slice.clickable
        ? `Select ${slice.targetPair}: ${slice.asset} ${pct.toFixed(0)}%, $${formatNumber(slice.usdtVal, 2)}`
        : `${slice.asset} ${pct.toFixed(0)}%, $${formatNumber(slice.usdtVal, 2)}`
    );
    row.title = slice.clickable
      ? `Switch chart to ${slice.targetPair}`
      : `${slice.asset} wallet balance`;
    const swatch = document.createElement("span");
    swatch.className = "portfolio-swatch";
    swatch.setAttribute("aria-hidden", "true");
    swatch.style.backgroundColor = sliceColors[idx % sliceColors.length];
    const name = document.createElement("span");
    name.className = "portfolio-asset";
    name.textContent = slice.asset;
    const val = document.createElement("span");
    val.className = "portfolio-pct num";
    val.textContent = `${pct.toFixed(0)}% · $${formatNumber(slice.usdtVal, 2)}`;

    row.append(swatch, name, val);
    row.addEventListener("mouseenter", () => setHovered(idx));
    row.addEventListener("mouseleave", () => setHovered(-1));
    row.addEventListener("click", () => {
      if (slice.clickable && typeof onSelectSymbol === "function") {
        onSelectSymbol(slice.targetPair);
      }
    });
    legend.appendChild(row);
    legNodes.push(row);
  });

  wrap.append(svg, legend);
  body.appendChild(wrap);
}

function renderHeatmapCard(snap, onSelectSymbol) {
  const grid = document.getElementById("widget-heatmap-grid");
  if (!grid) return;

  const allSymbols =
    Array.isArray(snap && snap.symbols) && snap.symbols.length
      ? snap.symbols
      : state.knownSymbols;
  const symbols = allSymbols.slice(0, 6);
  const extraCount = Math.max(0, allSymbols.length - symbols.length);
  const depth = (snap && snap.depth_by_symbol) || {};
  const latest = (snap && snap.latest_candles) || {};
  const diags = (snap && snap.signal_diagnostics) || {};

  const tilesData = symbols.map((rawSym) => {
    const sym = String(rawSym || "").toUpperCase();
    const trail = priceTrails.get(sym) || [];
    const mid = Number(depth[sym]?.mid_price ?? latest[sym]?.close ?? 0);
    const candle = latest[sym];
    const open = candle ? Number(candle.open) : 0;
    const diagGain = diags[sym] && typeof diags[sym].gain_pct === "number" ? diags[sym].gain_pct : null;
    const chgPct =
      diagGain !== null
        ? diagGain
        : open > 0 && mid > 0
          ? ((mid - open) / open) * 100
          : trail.length >= 2 && trail[0] > 0
            ? ((trail[trail.length - 1] - trail[0]) / trail[0]) * 100
            : 0;

    let volRangePct = 0;
    let volSource = "none";
    if (trail.length >= 2) {
      const minP = Math.min(...trail);
      const maxP = Math.max(...trail);
      if (minP > 0) volRangePct = ((maxP - minP) / minP) * 100;
      volSource = `${trail.length}-tick trail`;
    } else if (candle && Number(candle.low) > 0) {
      volRangePct = ((Number(candle.high) - Number(candle.low)) / Number(candle.low)) * 100;
      volSource = "latest bar";
    }

    return { sym, mid, chgPct, volRangePct, volSource, trail };
  });

  const theme = getTheme();
  const sig = JSON.stringify([
    theme,
    state.selectedSymbol,
    extraCount,
    tilesData.map((t) => [t.sym, t.mid, t.chgPct.toFixed(2), t.volRangePct.toFixed(2), t.trail.length]),
  ]);
  if (sig === lastHeatmapSig) return;
  lastHeatmapSig = sig;

  grid.textContent = "";
  if (tilesData.length === 0) {
    const empty = document.createElement("div");
    empty.className = "muted bento-empty";
    empty.textContent = "No market symbols available";
    grid.appendChild(empty);
    return;
  }
  const palette = getChartPalette(theme);
  const isLight = theme === "light";
  const maxAlpha = isLight ? 0.22 : 0.32;
  const minAlpha = isLight ? 0.05 : 0.06;
  const alphaScale = isLight ? 0.06 : 0.08;
  const frag = document.createDocumentFragment();
  for (const t of tilesData) {
    const btn = document.createElement("button");
    btn.type = "button";
    const isSelected = t.sym === state.selectedSymbol;
    btn.className =
      "heatmap-tile" +
      (isSelected ? " is-selected" : "") +
      (t.chgPct > 0.02 ? " hm-pos" : t.chgPct < -0.02 ? " hm-neg" : " hm-flat");
    btn.setAttribute("aria-pressed", String(isSelected));
    const chgText = `${t.chgPct > 0 ? "+" : ""}${t.chgPct.toFixed(2)}%`;
    const pxText = t.mid > 0 ? formatPrice(t.mid) : "unavailable";
    btn.setAttribute(
      "aria-label",
      `${t.sym} ${chgText}, price ${pxText}, volatility range ${t.volRangePct.toFixed(2)}%`
    );
    const alpha = Math.min(maxAlpha, Math.max(minAlpha, Math.abs(t.chgPct) * alphaScale));
    if (t.chgPct > 0.02) {
      btn.style.backgroundColor = hexToRgba(palette.up, alpha);
    } else if (t.chgPct < -0.02) {
      btn.style.backgroundColor = hexToRgba(palette.down, alpha);
    }

    const head = document.createElement("div");
    head.className = "hm-tile-head";
    const symSpan = document.createElement("span");
    symSpan.className = "hm-sym";
    symSpan.textContent = t.sym.replace(/(USDT|FDUSD|USDC|BUSD|TUSD)$/, "");
    const chgSpan = document.createElement("span");
    chgSpan.className = "hm-chg num " + (t.chgPct > 0 ? "positive" : t.chgPct < 0 ? "negative" : "muted");
    chgSpan.textContent = `${t.chgPct > 0 ? "+" : ""}${t.chgPct.toFixed(2)}%`;
    head.append(symSpan, chgSpan);

    const spark = svgEl("svg", {
      viewBox: "0 0 68 18",
      width: 68,
      height: 18,
      class: "hm-spark",
      "aria-hidden": "true",
    });
    const ptsArr = t.trail.length >= 2 ? t.trail : t.mid > 0 ? [t.mid, t.mid] : [];
    const isHighVol = t.volRangePct >= 1.0;
    const strokeColor = isHighVol
      ? "var(--semantic-gold, #f0b90b)"
      : t.chgPct >= 0
        ? "var(--semantic-up)"
        : "var(--semantic-down)";

    if (ptsArr.length >= 2) {
      const minV = Math.min(...ptsArr);
      const maxV = Math.max(...ptsArr);
      const span = Math.max(1e-9, maxV - minV);
      const polyPts = ptsArr
        .map((v, idx) => {
          const x = (idx / (ptsArr.length - 1)) * 64 + 2;
          const y = span <= 1e-8 ? 9 : 15 - ((v - minV) / span) * 12;
          return `${x.toFixed(1)},${y.toFixed(1)}`;
        })
        .join(" ");
      spark.appendChild(
        svgEl("polyline", {
          points: polyPts,
          fill: "none",
          stroke: strokeColor,
          "stroke-width": 1.6,
          "stroke-linecap": "round",
          "stroke-linejoin": "round",
        })
      );
    }

    const pxRow = document.createElement("div");
    pxRow.className = "hm-px num muted";
    pxRow.textContent = t.mid > 0 ? formatPrice(t.mid) : "--";

    btn.append(head, spark, pxRow);
    btn.title = `${t.sym} · Volatility range ${t.volRangePct.toFixed(2)}% (${t.volSource})`;
    btn.addEventListener("click", () => {
      if (typeof onSelectSymbol === "function") onSelectSymbol(t.sym);
    });
    frag.appendChild(btn);
  }
  if (extraCount > 0) {
    const moreEl = document.createElement("div");
    moreEl.className = "heatmap-more muted";
    moreEl.textContent = `+${extraCount} more symbols in Screener / Diagnostics`;
    frag.appendChild(moreEl);
  }
  grid.appendChild(frag);
}

export function renderBentoWidgets(onSelectSymbol) {
  if (typeof onSelectSymbol === "function") {
    lastSelectSymbolHandler = onSelectSymbol;
  }
  ensureWidgetThemeListener();
  const snap = state.lastSnapshot;
  const selectFn = typeof onSelectSymbol === "function" ? onSelectSymbol : lastSelectSymbolHandler;
  recordSymbolTrails(snap);
  renderPerfCard();
  renderPortfolioCard(snap, selectFn);
  renderHeatmapCard(snap, selectFn);
}
