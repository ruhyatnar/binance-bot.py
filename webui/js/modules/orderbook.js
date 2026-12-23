import { formatNumber, formatPrice, formatQty } from "./format.js?v=13";
import { dom, state } from "./state.js?v=13";

const MAX_ORDERBOOK_ROWS = 10;

let asksPool = null;
let bidsPool = null;

function createSidePool(container, sideClass, emptyText) {
  if (!container) return null;
  const emptyEl = document.createElement("div");
  emptyEl.className = "ob-empty";
  emptyEl.textContent = emptyText;

  const slots = [];
  const frag = document.createDocumentFragment();
  frag.appendChild(emptyEl);

  for (let i = 0; i < MAX_ORDERBOOK_ROWS; i++) {
    const row = document.createElement("div");
    row.className = "ob-row " + sideClass + " hidden";

    const bar = document.createElement("div");
    bar.className = "ob-depth-bar";
    bar.setAttribute("aria-hidden", "true");

    const priceEl = document.createElement("span");
    priceEl.className = "ob-price";

    const qtyEl = document.createElement("span");
    qtyEl.className = "num";

    const totalEl = document.createElement("span");
    totalEl.className = "num";

    row.append(bar, priceEl, qtyEl, totalEl);
    frag.appendChild(row);
    slots.push({
      row,
      bar,
      priceEl,
      qtyEl,
      totalEl,
      visible: false,
      p: "",
      q: "",
      t: "",
      s: -1,
    });
  }
  container.replaceChildren(frag);
  return { emptyEl, slots, emptyVisible: true };
}

export function initOrderbook() {
  asksPool = createSidePool(dom.orderbookAsks, "ask", "No ask depth");
  bidsPool = createSidePool(dom.orderbookBids, "bid", "No bid depth");
}

function patchSidePool(pool, levels, maxQty, emptyMessage) {
  if (!pool) return;
  const hasRows = levels.length > 0;

  if (!hasRows) {
    if (pool.emptyEl.textContent !== emptyMessage) {
      pool.emptyEl.textContent = emptyMessage;
    }
    if (!pool.emptyVisible) {
      pool.emptyEl.classList.remove("hidden");
      pool.emptyVisible = true;
    }
  } else if (pool.emptyVisible) {
    pool.emptyEl.classList.add("hidden");
    pool.emptyVisible = false;
  }

  for (let i = 0; i < pool.slots.length; i++) {
    const slot = pool.slots[i];
    if (i >= levels.length) {
      if (slot.visible) {
        slot.row.classList.add("hidden");
        slot.visible = false;
      }
      continue;
    }
    if (!slot.visible) {
      slot.row.classList.remove("hidden");
      slot.visible = true;
    }

    const price = levels[i][0];
    const qty = levels[i][1];
    const total = price * qty;
    const pText = formatPrice(price);
    const qText = formatQty(qty);
    const tText = formatNumber(total, 2);
    const scale = maxQty > 0 ? Math.min(1, qty / maxQty) : 0;
    const scaleQ = Math.round(scale * 200) / 200;

    if (slot.p !== pText) {
      slot.priceEl.textContent = pText;
      slot.p = pText;
    }
    if (slot.q !== qText) {
      slot.qtyEl.textContent = qText;
      slot.q = qText;
    }
    if (slot.t !== tText) {
      slot.totalEl.textContent = tText;
      slot.t = tText;
    }
    if (slot.s !== scaleQ) {
      slot.bar.style.transform = `scaleX(${scaleQ})`;
      slot.s = scaleQ;
    }
  }
}

let tickFlashTimer = null;
function applyMidTickFlash(midPrice) {
  const prev = state.lastMidPrice;
  if (!Number.isFinite(midPrice) || midPrice <= 0) {
    state.lastMidPrice = null;
    return;
  }
  state.lastMidPrice = midPrice;
  if (prev === null || midPrice === prev) return;
  const cls = midPrice > prev ? "tick-up" : "tick-down";
  const targets = [dom.kpiMid, dom.obMidPrice];
  for (const el of targets) {
    if (!el) continue;
    el.classList.remove("tick-up", "tick-down");
    el.classList.add(cls);
  }
  if (tickFlashTimer !== null) clearTimeout(tickFlashTimer);
  tickFlashTimer = setTimeout(() => {
    tickFlashTimer = null;
    for (const el of targets) {
      if (el) el.classList.remove("tick-up", "tick-down");
    }
  }, 260);
}

export function renderOrderbook(depthBySymbol) {
  if (!asksPool || !bidsPool) {
    initOrderbook();
  }
  const sym = state.selectedSymbol;
  if (dom.orderbookSymbol && dom.orderbookSymbol.textContent !== sym) {
    dom.orderbookSymbol.textContent = sym;
  }
  if (dom.kpiSymbolLabel && dom.kpiSymbolLabel.textContent !== sym) {
    dom.kpiSymbolLabel.textContent = sym;
  }

  const book = depthBySymbol && depthBySymbol[sym];
  if (!book) {
    state.lastMidPrice = null;
    if (tickFlashTimer !== null) {
      clearTimeout(tickFlashTimer);
      tickFlashTimer = null;
    }
    if (dom.kpiMid) {
      dom.kpiMid.classList.remove("tick-up", "tick-down");
      dom.kpiMid.textContent = "--";
    }
    if (dom.kpiSpread) dom.kpiSpread.textContent = "--";
    if (dom.obMidPrice) {
      dom.obMidPrice.classList.remove("tick-up", "tick-down");
      dom.obMidPrice.textContent = "--";
    }
    if (dom.obSpreadPct) dom.obSpreadPct.textContent = "Spread: --";
    patchSidePool(asksPool, [], 0, "No ask depth for " + sym);
    patchSidePool(bidsPool, [], 0, "No bid depth for " + sym);
    return;
  }

  const midNum = Number(book.mid_price);
  const midText = formatPrice(midNum);
  const spreadNum = Number(book.spread_pct);
  const spreadText = Number.isFinite(spreadNum) ? spreadNum.toFixed(4) + "%" : "--";

  if (dom.kpiMid && dom.kpiMid.textContent !== midText) dom.kpiMid.textContent = midText;
  if (dom.kpiSpread && dom.kpiSpread.textContent !== spreadText) dom.kpiSpread.textContent = spreadText;
  if (dom.obMidPrice && dom.obMidPrice.textContent !== midText) dom.obMidPrice.textContent = midText;
  if (dom.obSpreadPct) dom.obSpreadPct.textContent = "Spread: " + spreadText;
  applyMidTickFlash(midNum);

  const rawAsks = Array.isArray(book.asks) ? book.asks : [];
  const rawBids = Array.isArray(book.bids) ? book.bids : [];

  const asks = [];
  for (let i = 0; i < rawAsks.length; i++) {
    if (!Array.isArray(rawAsks[i])) continue;
    const p = Number(rawAsks[i][0]);
    const q = Number(rawAsks[i][1]);
    if (Number.isFinite(p) && Number.isFinite(q) && p > 0 && q > 0) asks.push([p, q]);
  }
  asks.sort((a, b) => a[0] - b[0]);
  const topAsks = asks.slice(0, MAX_ORDERBOOK_ROWS).reverse();

  const bids = [];
  for (let i = 0; i < rawBids.length; i++) {
    if (!Array.isArray(rawBids[i])) continue;
    const p = Number(rawBids[i][0]);
    const q = Number(rawBids[i][1]);
    if (Number.isFinite(p) && Number.isFinite(q) && p > 0 && q > 0) bids.push([p, q]);
  }
  bids.sort((a, b) => b[0] - a[0]);
  const topBids = bids.slice(0, MAX_ORDERBOOK_ROWS);

  let maxQty = 0;
  for (let i = 0; i < topAsks.length; i++) {
    if (topAsks[i][1] > maxQty) maxQty = topAsks[i][1];
  }
  for (let i = 0; i < topBids.length; i++) {
    if (topBids[i][1] > maxQty) maxQty = topBids[i][1];
  }

  patchSidePool(asksPool, topAsks, maxQty, "No ask depth for " + sym);
  patchSidePool(bidsPool, topBids, maxQty, "No bid depth for " + sym);
}
