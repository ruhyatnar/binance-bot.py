import { apiFetch } from "./api.js?v=13";
import { showBanner, showToast } from "./modals.js?v=13";
import { dom, state } from "./state.js?v=13";

const CONFIG_SCHEMA_HINTS = {
  "strategy.symbol_overrides": 'JSON object by symbol, e.g. {"BTCUSDT": {"gain_threshold_pct": 1.5}}',
  "risk.grid_tp_steps": 'JSON array of TP legs, e.g. [{"trigger_pct": 1.2, "sell_pct": 50}]',
};

const RESTART_REQUIRED_KEYS = new Set([
  "exchange.testnet",
  "exchange.symbols",
  "risk.paper_trading",
  "risk.local_paper_broker_on_testnet",
  "risk.shadow_db_path",
  "risk.shadow_initial_usdt",
  "risk.shadow_maker_fee_pct",
  "risk.shadow_taker_fee_pct",
  "risk.shadow_latency_ms",
  "risk.paper_starting_balance_usdt",
  "risk.paper_maker_fee_pct",
  "risk.paper_taker_fee_pct",
  "risk.paper_slippage_bps",
  "risk.paper_latency_ms",
  "database.path",
  "server.host",
  "server.port",
  "server.enable_webui",
  "server.ws_push_interval_seconds",
  "notifications.cooldown_seconds",
]);

const CONFIG_ENUMS = {
  sizing_mode: [
    "fixed",
    "fixed_usdt",
    "risk_based",
    "fixed_fractional",
    "volatility_targeted",
    "fractional_kelly",
  ],
  sl_mode: ["fixed_pct", "atr"],
  cusum_action: ["throttle", "pause", "alert_only"],
  kline_interval: ["1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "1d"],
  mtf_kline_interval: ["5m", "15m", "30m", "1h", "4h", "1d"],
  trend_kline_interval: ["5m", "15m", "30m", "1h", "4h"],
  entry_order_type: ["MARKET", "LIMIT", "LIMIT_MAKER"],
  limit_order_timeout_action: ["cancel", "market_fallback"],
};

const CONFIG_GROUPS = [
  {
    id: "scanner",
    title: "Scanner & Signal",
    sections: ["strategy"],
    keys: [
      "kline_interval",
      "kline_limit",
      "gain_threshold_pct",
      "window_seconds",
      "min_window_coverage_ratio",
      "min_volume_multiplier",
      "volume_lookback_bars",
      "enable_mtf_regime",
      "mtf_kline_interval",
      "mtf_ema_period",
      "mtf_slope_bars",
      "max_rsi",
      "rsi_period",
      "atr_period",
      "anti_chase_ema_period",
      "atr_expansion_sma_period",
      "candle_min_close_strength",
      "candle_min_body_ratio",
      "atr_expansion_min_ratio",
      "symbol_overrides",
    ],
  },
  {
    id: "guards",
    title: "Filters & Guards",
    sections: ["strategy", "risk"],
    keys: [
      "max_spread_pct",
      "chase_guard_pct",
      "chase_guard_allow_breakout",
      "knife_guard_pct",
      "knife_guard_lookback_bars",
      "anti_chase_max_atr_dist",
      "max_bar_gap_multiplier",
      "max_fee_to_target_pct",
      "btc_crash_drop_pct",
      "btc_crash_window_seconds",
      "btc_crash_stale_seconds",
      "utc_session_windows",
      "symbol_cooldown_seconds",
      "correlation_guard_enabled",
      "max_portfolio_correlation",
      "correlation_lookback_bars",
    ],
  },
  {
    id: "sizing",
    title: "Position Sizing & Orders",
    sections: ["risk"],
    keys: [
      "sizing_mode",
      "order_quote_usdt",
      "risk_per_trade_pct",
      "target_volatility_pct",
      "kelly_fraction",
      "kelly_min_trades",
      "max_symbol_allocation_pct",
      "max_order_notional_usdt",
      "max_total_exposure_usdt",
      "max_total_open_risk_usdt",
      "sl_mode",
      "stop_loss_pct",
      "take_profit_pct",
      "atr_sl_multiplier",
      "atr_tp_multiplier",
      "grid_tp_enabled",
      "grid_tp_steps",
      "trailing_stop_pct",
      "trailing_activation_pct",
      "trailing_amend_step_pct",
      "trailing_rsi_exhaustion_threshold",
      "trailing_rsi_tighten_factor",
      "max_step_dust_pct",
      "order_timeout_seconds",
      "entry_order_type",
      "limit_entry_offset_bps",
      "limit_order_timeout_seconds",
      "limit_order_max_reprices",
      "limit_order_max_chase_pct",
      "limit_order_timeout_action",
      "pending_smart_cancel_enabled",
      "pending_max_runaway_atr",
      "pending_max_bars_ttl",
      "max_open_positions",
      "max_slippage_pct",
      "breakeven_trigger_pct",
      "breakeven_fee_buffer_pct",
      "estimated_fee_rate_pct",
      "time_stop_seconds",
      "enable_exchange_stop_loss",
      "exchange_stop_limit_offset_pct",
      "enable_orphan_adoption",
      "orphan_adopt_window_hours",
      "enable_order_test_preflight",
      "paper_trading",
      "local_paper_broker_on_testnet",
      "shadow_db_path",
      "shadow_initial_usdt",
      "shadow_latency_ms",
      "shadow_maker_fee_pct",
      "shadow_taker_fee_pct",
    ],
  },
  {
    id: "circuit",
    title: "Risk Circuit Breakers",
    sections: ["risk"],
    keys: [
      "daily_max_loss_usdt",
      "include_unrealized_in_daily_loss",
      "daily_profit_lock_usdt",
      "pair_daily_max_loss_usdt",
      "rolling_drawdown_limit_usdt",
      "rolling_drawdown_window_trades",
      "rolling_drawdown_reset_daily",
      "max_trades_per_day",
      "max_loss_streak",
      "loss_streak_pause_seconds",
      "cusum_enabled",
      "cusum_min_trades",
      "cusum_slack_k",
      "cusum_threshold_h",
      "cusum_hard_threshold_h",
      "cusum_action",
      "enforce_readiness_arming_gate",
      "armed_for_live_orders",
      "min_shadow_soak_trades",
    ],
  },
  {
    id: "exchange",
    title: "Exchange & Market Data",
    sections: ["exchange"],
    keys: [
      "testnet",
      "symbols",
      "recv_window_ms",
      "ws_stale_seconds",
      "request_timeout_sec",
      "engine_poll_interval_seconds",
      "kline_refresh_interval_seconds",
      "htf_refresh_interval_seconds",
      "reconcile_interval_seconds",
      "enable_ws_klines",
    ],
  },
  {
    id: "screener",
    title: "Pair Screener",
    sections: ["screener"],
    keys: [
      "enabled",
      "scan_interval_minutes",
      "top_n_symbols",
      "candidate_pool_size",
      "trend_kline_interval",
      "trend_kline_limit",
      "min_quote_volume_usdt",
      "testnet_min_quote_volume_usdt",
      "max_spread_pct",
      "testnet_max_spread_pct",
      "min_adx",
      "min_rsi",
      "max_rsi",
      "ema_fast_period",
      "ema_slow_period",
      "adx_period",
      "rsi_period",
      "atr_period",
      "atr_score_min_pct",
      "atr_score_max_pct",
      "retain_score_bonus",
      "denylist_symbols",
    ],
  },
  {
    id: "runtime",
    title: "Server, Storage & Notifications",
    sections: ["server", "database", "notifications"],
    keys: [
      "host",
      "port",
      "ws_push_interval_seconds",
      "max_ws_clients",
      "path",
      "cooldown_seconds",
    ],
  },
];

let lastLoadedConfig = null;
let activeCategoryFilter = "all";
let configLoadSeq = 0;

function formatConfigLabel(key) {
  return String(key)
    .replace(/_/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

function isCsvListField(section, key) {
  return (
    (section === "exchange" && key === "symbols") ||
    (section === "risk" && key === "utc_session_windows") ||
    (section === "screener" && key === "denylist_symbols")
  );
}

function readFieldValue(field) {
  const typ = field.dataset.type;
  if (typ === "boolean") return field.checked;
  if (typ === "number") {
    const rawNum = field.value.trim();
    if (rawNum === "") {
      throw new Error(`${field.dataset.section}.${field.dataset.key} must not be empty`);
    }
    const num = Number(rawNum);
    if (!Number.isFinite(num)) {
      throw new Error(`${field.dataset.section}.${field.dataset.key} must be a finite number`);
    }
    return num;
  }
  if (typ === "csv_list") {
    return field.value
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
  }
  if (typ === "json") {
    const raw = field.value.trim();
    if (!raw) {
      return field.dataset.jsonKind === "array" || field.dataset.key === "grid_tp_steps" ? [] : {};
    }
    return JSON.parse(raw);
  }
  return field.value;
}

function valuesEqual(a, b) {
  if (a === b) return true;
  if (Array.isArray(a) || Array.isArray(b) || (typeof a === "object" && a !== null)) {
    return JSON.stringify(a) === JSON.stringify(b);
  }
  return false;
}

function updateDirtyState() {
  if (!dom.configFields || !lastLoadedConfig) return 0;
  let dirtyCount = 0;
  const wraps = dom.configFields.querySelectorAll(".config-field-item");
  for (const wrap of wraps) {
    const input = wrap.querySelector("input, select, textarea");
    if (!input) continue;
    const sec = input.dataset.section;
    const key = input.dataset.key;
    const baseVal = lastLoadedConfig[sec] ? lastLoadedConfig[sec][key] : undefined;
    let curVal;
    let isInvalid = false;
    try {
      curVal = readFieldValue(input);
    } catch {
      curVal = input.value;
      isInvalid = true;
    }
    if (isInvalid) input.setAttribute("aria-invalid", "true");
    else input.removeAttribute("aria-invalid");
    const isDirty = isInvalid || !valuesEqual(curVal, baseVal);
    wrap.classList.toggle("is-dirty", isDirty);
    if (isDirty) dirtyCount++;
  }
  if (dom.configDirtyBadge) {
    dom.configDirtyBadge.textContent =
      dirtyCount === 0 ? "No changes" : `${dirtyCount} modified`;
    dom.configDirtyBadge.classList.toggle("has-dirty", dirtyCount > 0);
  }
  return dirtyCount;
}

function setActiveCategoryFilter(groupId) {
  const target = typeof groupId === "string" && groupId ? groupId : "all";
  activeCategoryFilter = target;
  const catButtons = document.querySelectorAll("#config-filter-tabs .cfg-cat-btn");
  for (const b of catButtons) {
    const isActive = (b.dataset.group || "all") === target;
    b.classList.toggle("active", isActive);
    b.setAttribute("aria-selected", String(isActive));
    b.setAttribute("tabindex", isActive ? "0" : "-1");
  }
}

function applyFieldFilters() {
  if (!dom.configFields) return;
  const q = (dom.configSearch ? dom.configSearch.value : "").trim().toLowerCase();
  const headings = dom.configFields.querySelectorAll(".config-category");
  let totalVisible = 0;

  for (const heading of headings) {
    const groupId = heading.dataset.group || "other";
    const groupMatch = activeCategoryFilter === "all" || activeCategoryFilter === groupId;
    let nextEl = heading.nextElementSibling;
    let visibleCount = 0;

    while (nextEl && !nextEl.classList.contains("config-category")) {
      if (nextEl.dataset.emptyFilter === "1") {
        nextEl = nextEl.nextElementSibling;
        continue;
      }
      const labelText = (nextEl.dataset.search || "").toLowerCase();
      const matchesSearch = !q || labelText.includes(q);
      const show = groupMatch && matchesSearch;
      nextEl.classList.toggle("hidden", !show);
      if (show) visibleCount++;
      nextEl = nextEl.nextElementSibling;
    }
    heading.classList.toggle("hidden", visibleCount === 0);
    totalVisible += visibleCount;
  }

  let emptyEl = dom.configFields.querySelector("[data-empty-filter='1']");
  if (totalVisible === 0) {
    if (!emptyEl) {
      emptyEl = document.createElement("p");
      emptyEl.className = "empty-cell";
      emptyEl.dataset.emptyFilter = "1";
      dom.configFields.appendChild(emptyEl);
    }
    emptyEl.textContent = q
      ? `No settings match "${q}".`
      : "No settings available in this category.";
    emptyEl.classList.remove("hidden");
  } else if (emptyEl) {
    emptyEl.classList.add("hidden");
  }
}

export function renderConfigFields(cfg) {
  if (!dom.configFields) return;
  dom.configFields.textContent = "";

  const items = [];
  ["exchange", "strategy", "risk", "server", "database", "notifications", "screener"].forEach((section) => {
    const sectionData = cfg[section] || {};
    Object.keys(sectionData).forEach((key) => {
      const val = sectionData[key];
      const special =
        isCsvListField(section, key) ||
        (section === "strategy" && key === "symbol_overrides") ||
        (section === "risk" && key === "grid_tp_steps");
      if (typeof val === "object" && val !== null && !special) return;
      items.push({ section, key, val });
    });
  });

  const assigned = new Set();

  function appendConfigGroup(groupId, titleText, groupItems) {
    const heading = document.createElement("div");
    heading.className = "config-category";
    heading.dataset.group = groupId;
    heading.textContent = titleText;
    dom.configFields.appendChild(heading);

    for (const it of groupItems) {
      const wrap = document.createElement("label");
      wrap.className = "config-field-item";
      wrap.dataset.group = groupId;
      const labelText = formatConfigLabel(it.key);
      wrap.dataset.search = `${labelText} ${it.section}.${it.key} ${titleText}`;

      const title = document.createElement("span");
      title.className = "config-field-label";
      title.textContent = labelText;
      title.title = it.section + "." + it.key;
      if (RESTART_REQUIRED_KEYS.has(it.section + "." + it.key) || it.key.startsWith("paper_")) {
        const tag = document.createElement("span");
        tag.className = "cfg-restart-tag";
        tag.textContent = "Restart";
        tag.title = "Changing this setting requires a bot restart";
        title.appendChild(tag);
      }
      wrap.appendChild(title);

      const enumOptions = CONFIG_ENUMS[it.key];
      let control;
      if (enumOptions) {
        const select = document.createElement("select");
        select.dataset.section = it.section;
        select.dataset.key = it.key;
        select.dataset.type = typeof it.val;
        const currentStr = String(it.val ?? "");
        const optionsList =
          enumOptions.includes(currentStr) || currentStr === ""
            ? enumOptions
            : [currentStr].concat(enumOptions);
        for (const optVal of optionsList) {
          const opt = document.createElement("option");
          opt.value = optVal;
          opt.textContent = optVal;
          if (currentStr === optVal) opt.selected = true;
          select.appendChild(opt);
        }
        control = select;
      } else if (isCsvListField(it.section, it.key)) {
        const input = document.createElement("input");
        input.type = "text";
        input.dataset.section = it.section;
        input.dataset.key = it.key;
        input.dataset.type = "csv_list";
        input.placeholder =
          it.section === "screener" ? "USDCUSDT, FDUSDUSDT" : "00:00-08:00, 13:00-21:00";
        input.value = Array.isArray(it.val) ? it.val.join(", ") : String(it.val || "");
        control = input;
      } else {
        const input = document.createElement("input");
        input.dataset.section = it.section;
        input.dataset.key = it.key;
        input.dataset.type = typeof it.val;
        if (typeof it.val === "boolean") {
          input.type = "checkbox";
          input.checked = it.val;
          control = input;
        } else if (typeof it.val === "object" && it.val !== null) {
          const area = document.createElement("textarea");
          area.dataset.section = it.section;
          area.dataset.key = it.key;
          area.dataset.type = "json";
          area.dataset.jsonKind = Array.isArray(it.val) ? "array" : "object";
          area.rows = 3;
          const hint = CONFIG_SCHEMA_HINTS[it.section + "." + it.key];
          if (hint) area.placeholder = hint;
          area.value = JSON.stringify(it.val, null, 2);
          control = area;
        } else if (typeof it.val === "number") {
          input.type = "number";
          input.step = "any";
          input.value = String(it.val);
          control = input;
        } else {
          input.type = "text";
          input.value = String(it.val ?? "");
          control = input;
        }
      }
      const controlId = `cfg-${it.section}-${it.key}`.replace(/[^a-zA-Z0-9_-]/g, "-");
      control.id = controlId;
      wrap.htmlFor = controlId;
      control.addEventListener("input", updateDirtyState);
      control.addEventListener("change", updateDirtyState);
      wrap.appendChild(control);
      const schemaHint = CONFIG_SCHEMA_HINTS[it.section + "." + it.key];
      if (schemaHint) {
        const hintEl = document.createElement("span");
        hintEl.className = "cfg-field-hint";
        hintEl.id = `${controlId}-hint`;
        hintEl.textContent = schemaHint;
        control.setAttribute("aria-describedby", hintEl.id);
        wrap.appendChild(hintEl);
      }
      dom.configFields.appendChild(wrap);
    }
  }

  for (const group of CONFIG_GROUPS) {
    const groupItems = [];
    for (const k of group.keys) {
      for (const it of items) {
        if (group.sections && group.sections.indexOf(it.section) === -1) continue;
        if (it.key === k && !assigned.has(it.section + "." + it.key)) {
          assigned.add(it.section + "." + it.key);
          groupItems.push(it);
        }
      }
    }
    if (groupItems.length > 0) appendConfigGroup(group.id, group.title, groupItems);
  }

  const remaining = items.filter((it) => !assigned.has(it.section + "." + it.key));
  if (remaining.length > 0) {
    appendConfigGroup("other", "Other Settings", remaining);
  }

  updateDirtyState();
  applyFieldFilters();
}

function resetLiveSaveConfirm() {
  const saveBtn = document.getElementById("btn-config-save");
  if (!saveBtn) return;
  clearTimeout(Number(saveBtn.dataset.liveTimer || 0));
  delete saveBtn.dataset.liveTimer;
  saveBtn.dataset.liveArmed = "0";
  saveBtn.textContent = "Save Configuration";
  saveBtn.classList.remove("is-confirming");
}

export function resetConfigDrawerState() {
  configLoadSeq += 1;
  lastLoadedConfig = null;
  resetLiveSaveConfirm();
  if (dom.configFields) dom.configFields.textContent = "";
  if (dom.configStatus) dom.configStatus.textContent = "";
  if (dom.configSearch) dom.configSearch.value = "";
  if (dom.configDirtyBadge) {
    dom.configDirtyBadge.textContent = "No changes";
    dom.configDirtyBadge.classList.remove("has-dirty");
  }
}

export function isConfigDrawerOpen() {
  return Boolean(dom.configModal && !dom.configModal.classList.contains("hidden"));
}

export function closeConfigDrawer() {
  configLoadSeq += 1;
  resetLiveSaveConfirm();
  if (dom.configModal) {
    dom.configModal.classList.add("hidden");
    dom.configModal.classList.remove("is-open");
  }
  if (dom.configBackdrop) dom.configBackdrop.classList.add("hidden");
  if (dom.btnConfig) dom.btnConfig.setAttribute("aria-expanded", "false");
}

export async function openConfigDrawer(closeSetupFn, onUnauthorized, opts = {}) {
  if (!state.token || !dom.configModal) return;
  if (typeof closeSetupFn === "function") closeSetupFn();
  if (opts && typeof opts.group === "string" && opts.group) {
    setActiveCategoryFilter(opts.group);
  } else {
    setActiveCategoryFilter("all");
  }
  if (dom.configSearch) dom.configSearch.value = "";
  if (dom.configStatus) dom.configStatus.textContent = "Loading...";
  if (dom.configBackdrop) dom.configBackdrop.classList.remove("hidden");
  dom.configModal.classList.remove("hidden");
  dom.configModal.classList.add("is-open");
  if (dom.btnConfig) dom.btnConfig.setAttribute("aria-expanded", "true");

  const reqSeq = ++configLoadSeq;
  try {
    const cfg = await apiFetch(state.token, "/api/v1/config");
    if (reqSeq !== configLoadSeq || !isConfigDrawerOpen()) return;
    lastLoadedConfig = cfg;
    renderConfigFields(cfg);
    if (dom.configStatus) dom.configStatus.textContent = "";
    if (dom.configSearch) dom.configSearch.focus();
  } catch (err) {
    if (reqSeq !== configLoadSeq) return;
    if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
      closeConfigDrawer();
      onUnauthorized();
    } else if (dom.configStatus) {
      dom.configStatus.textContent = "Failed to load config: " + err.message;
    }
  }
}

export function syncConfigFromWs(serverConfig) {
  if (!serverConfig || typeof serverConfig !== "object") return;
  lastLoadedConfig = serverConfig;
  if (!isConfigDrawerOpen() || !dom.configFields) return;

  // Preserve dirty inputs being edited while syncing clean controls
  const fields = dom.configFields.querySelectorAll("input, select, textarea");
  for (const field of fields) {
    const wrap = field.closest(".config-field-item");
    if (wrap && wrap.classList.contains("is-dirty")) continue;
    const sec = field.dataset.section;
    const key = field.dataset.key;
    if (!serverConfig[sec] || !(key in serverConfig[sec])) continue;
    const val = serverConfig[sec][key];
    const typ = field.dataset.type;
    if (typ === "boolean") field.checked = Boolean(val);
    else if (typ === "csv_list") field.value = Array.isArray(val) ? val.join(", ") : String(val || "");
    else if (typ === "json") {
      const fallback = field.dataset.jsonKind === "array" || key === "grid_tp_steps" ? [] : {};
      field.value = JSON.stringify(val ?? fallback, null, 2);
    }
    else field.value = String(val ?? "");
  }
  updateDirtyState();
  if (dom.configStatus && !dom.configStatus.textContent) {
    dom.configStatus.textContent = "Synced live update from server.";
  }
}

export function initConfigDrawer(onUnauthorized, closeSetupFn) {
  if (dom.btnConfig) {
    dom.btnConfig.addEventListener("click", () => openConfigDrawer(closeSetupFn, onUnauthorized));
  }
  if (dom.btnConfigClose) dom.btnConfigClose.addEventListener("click", closeConfigDrawer);
  if (dom.configBackdrop) dom.configBackdrop.addEventListener("click", closeConfigDrawer);

  if (dom.btnConfigReset) {
    dom.btnConfigReset.addEventListener("click", () => {
      if (!lastLoadedConfig) return;
      renderConfigFields(lastLoadedConfig);
      if (dom.configStatus) dom.configStatus.textContent = "Reset to loaded values.";
    });
  }

  if (dom.configSearch) {
    dom.configSearch.addEventListener("input", applyFieldFilters);
  }

  const tablist = document.getElementById("config-filter-tabs");
  const catButtons = Array.from(document.querySelectorAll("#config-filter-tabs .cfg-cat-btn"));
  for (const btn of catButtons) {
    btn.addEventListener("click", () => {
      setActiveCategoryFilter(btn.dataset.group || "all");
      applyFieldFilters();
    });
  }
  if (tablist && catButtons.length > 0) {
    tablist.addEventListener("keydown", (event) => {
      const idx = catButtons.indexOf(document.activeElement);
      if (idx === -1) return;
      let nextIdx = -1;
      if (event.key === "ArrowRight") nextIdx = (idx + 1) % catButtons.length;
      else if (event.key === "ArrowLeft") nextIdx = (idx - 1 + catButtons.length) % catButtons.length;
      else if (event.key === "Home") nextIdx = 0;
      else if (event.key === "End") nextIdx = catButtons.length - 1;
      if (nextIdx === -1) return;
      event.preventDefault();
      const target = catButtons[nextIdx];
      setActiveCategoryFilter(target.dataset.group || "all");
      applyFieldFilters();
      target.focus();
    });
  }

  if (dom.configForm) {
    dom.configForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!state.token || !dom.configFields) return;

      const flagFieldError = (sec, key, message) => {
        if (dom.configStatus) dom.configStatus.textContent = message;
        const field = dom.configFields.querySelector(`[data-section="${sec}"][data-key="${key}"]`);
        if (field) {
          field.setAttribute("aria-invalid", "true");
          if (typeof field.focus === "function") field.focus();
        }
      };

      const patch = {};
      const fields = dom.configFields.querySelectorAll("input, select, textarea");
      for (const field of fields) {
        field.removeAttribute("aria-invalid");
        const sec = field.dataset.section;
        const key = field.dataset.key;
        if (!sec || !key) continue;
        let curVal;
        try {
          curVal = readFieldValue(field);
        } catch (parseErr) {
          field.setAttribute("aria-invalid", "true");
          if (typeof field.focus === "function") field.focus();
          if (dom.configStatus) dom.configStatus.textContent = "Invalid input: " + parseErr.message;
          return;
        }
        const baseVal = lastLoadedConfig && lastLoadedConfig[sec] ? lastLoadedConfig[sec][key] : undefined;
        if (lastLoadedConfig && valuesEqual(curVal, baseVal)) continue;
        if (!patch[sec]) patch[sec] = {};
        patch[sec][key] = curVal;
      }

      if (Object.keys(patch).length === 0) {
        if (dom.configStatus) dom.configStatus.textContent = "No changes to save.";
        return;
      }

      // Cross-field validation against effective config
      const effRisk = Object.assign({}, (lastLoadedConfig && lastLoadedConfig.risk) || {}, patch.risk || {});
      const effScr = Object.assign({}, (lastLoadedConfig && lastLoadedConfig.screener) || {}, patch.screener || {});
      if (typeof effRisk.stop_loss_pct === "number" && typeof effRisk.take_profit_pct === "number") {
        if (!(effRisk.stop_loss_pct < effRisk.take_profit_pct)) {
          flagFieldError("risk", "stop_loss_pct", "Validation error: stop_loss_pct must be less than take_profit_pct.");
          return;
        }
      }
      if (typeof effScr.min_rsi === "number" && typeof effScr.max_rsi === "number") {
        if (!(effScr.min_rsi < effScr.max_rsi)) {
          flagFieldError("screener", "min_rsi", "Validation error: screener.min_rsi must be less than screener.max_rsi.");
          return;
        }
      }
      if (typeof effScr.ema_fast_period === "number" && typeof effScr.ema_slow_period === "number") {
        if (!(effScr.ema_fast_period < effScr.ema_slow_period)) {
          flagFieldError("screener", "ema_fast_period", "Validation error: screener.ema_fast_period must be less than screener.ema_slow_period.");
          return;
        }
      }
      if (typeof effScr.atr_score_min_pct === "number" && typeof effScr.atr_score_max_pct === "number") {
        if (!(effScr.atr_score_min_pct < effScr.atr_score_max_pct)) {
          flagFieldError("screener", "atr_score_min_pct", "Validation error: screener.atr_score_min_pct must be less than screener.atr_score_max_pct.");
          return;
        }
      }

      const saveBtn = document.getElementById("btn-config-save");
      const enablesLiveTrading =
        effRisk.paper_trading === false && effRisk.armed_for_live_orders === true;
      const changesLiveSwitch =
        patch.risk &&
        ("paper_trading" in patch.risk || "armed_for_live_orders" in patch.risk);
      const baseRisk = (lastLoadedConfig && lastLoadedConfig.risk) || {};
      const baseExchange = (lastLoadedConfig && lastLoadedConfig.exchange) || {};
      const effectiveTestnet =
        patch.exchange && "testnet" in patch.exchange
          ? patch.exchange.testnet
          : baseExchange.testnet;
      const currentSoak = Number(baseRisk.min_shadow_soak_trades || 0);
      const lowersShadowSoak = Boolean(
        patch.risk &&
          "min_shadow_soak_trades" in patch.risk &&
          typeof patch.risk.min_shadow_soak_trades === "number" &&
          patch.risk.min_shadow_soak_trades < currentSoak
      );
      const disablesMainnetExchangeStop = Boolean(
        patch.risk &&
          patch.risk.enable_exchange_stop_loss === false &&
          baseRisk.enable_exchange_stop_loss === true &&
          effectiveTestnet === false
      );
      const loosensLiveGuard =
        (patch.exchange && patch.exchange.testnet === false) ||
        (patch.risk && patch.risk.enforce_readiness_arming_gate === false) ||
        lowersShadowSoak ||
        disablesMainnetExchangeStop;
      const needsLiveConfirm = (enablesLiveTrading && changesLiveSwitch) || loosensLiveGuard;
      if (needsLiveConfirm && saveBtn && saveBtn.dataset.liveArmed !== "1") {
        saveBtn.dataset.liveArmed = "1";
        saveBtn.textContent = "Confirm Live Save?";
        saveBtn.classList.add("is-confirming");
        if (dom.configStatus) {
          dom.configStatus.textContent =
            "Click Save again within 6s to confirm live orders / safety guard changes.";
        }
        clearTimeout(Number(saveBtn.dataset.liveTimer || 0));
        const tId = setTimeout(() => {
          resetLiveSaveConfirm();
        }, 6000);
        saveBtn.dataset.liveTimer = String(tId);
        return;
      }
      resetLiveSaveConfirm();
      if (needsLiveConfirm) {
        patch.confirm_live_trading = true;
      }

      if (saveBtn) saveBtn.disabled = true;
      if (dom.configStatus) dom.configStatus.textContent = "Saving...";

      try {
        const res = await apiFetch(state.token, "/api/v1/config", {
          method: "PATCH",
          body: JSON.stringify(patch),
        });
        if (res && res.config_version != null) {
          state.lastPatchedConfigVersion = Number(res.config_version);
        }
        if (res && res.strategy && res.risk && res.screener) {
          lastLoadedConfig = Object.fromEntries(
            ["exchange", "strategy", "risk", "server", "database", "notifications", "screener"]
              .filter((section) => res[section])
              .map((section) => [section, res[section]])
          );
        }
        renderConfigFields(lastLoadedConfig);
        const restartRequired = Array.isArray(res && res.restart_required)
          ? res.restart_required
          : [];
        const statusText = restartRequired.length
          ? `Saved. Restart required for: ${restartRequired.join(", ")}`
          : "Saved and applied live.";
        if (dom.configStatus) dom.configStatus.textContent = statusText;
        showBanner(
          restartRequired.length
            ? "Configuration saved. Some changes require a bot restart."
            : "Runtime configuration updated.",
          restartRequired.length ? "info" : "success"
        );
        showToast(
          restartRequired.length ? "Config saved; restart required" : "Config saved & applied live",
          restartRequired.length ? "info" : "success"
        );
      } catch (err) {
        if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
          closeConfigDrawer();
          onUnauthorized();
        } else if (dom.configStatus) {
          dom.configStatus.textContent = "Error: " + err.message;
        }
      } finally {
        if (saveBtn) saveBtn.disabled = !state.token;
      }
    });
  }
}
