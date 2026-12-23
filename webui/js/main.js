import { apiFetch, clearStoredToken, saveStoredToken } from "./modules/api.js?v=13";
import { initBacktest, syncBacktestSymbols } from "./modules/backtest.js?v=13";
import { initChart, loadHistoricalCandles } from "./modules/chart.js?v=13";
import {
  closeConfigDrawer,
  initConfigDrawer,
  isConfigDrawerOpen,
  openConfigDrawer,
} from "./modules/config-drawer.js?v=13";
import {
  closeStopsModal,
  initStopsModal,
  showBanner,
  showToast,
} from "./modules/modals.js?v=13";
import { initOrderbook } from "./modules/orderbook.js?v=13";
import { flushNow, initVisibilityResume } from "./modules/render-scheduler.js?v=13";
import { closeSetupModal, initSetupWizard, isSetupRestarting } from "./modules/setup.js?v=13";
import { dom, state } from "./modules/state.js?v=13";
import { initSystemDiagnostics, refreshSystemOps } from "./modules/system.js?v=13";
import * as tablesMod from "./modules/tables.js?v=13";
import {
  exportTradesCsv,
  loadAuditOrders,
  loadTcaAnalytics,
  maybeRefreshMetricsAndTrades,
  renderLogs,
  renderScreener,
} from "./modules/tables.js?v=13";
import { syncThemeToggleButton, toggleTheme } from "./modules/theme.js?v=13";
import {
  bootstrapSession,
  disconnectWebSocket,
  fetchPreAuthHealth,
  getWsThresholds,
  handleUnauthorized,
  initRenderPipeline,
  renderSnapshot,
  resetDashboardState,
  selectSymbol,
  setAuthBarState,
  setConnectionState,
  setWsThresholdsPreset,
} from "./modules/ws.js?v=13";

function updateOfflineBanner() {
  const banner = document.getElementById("offline-banner");
  if (!banner) return;
  banner.classList.toggle("hidden", navigator.onLine !== false);
}

function initAlertsButton() {
  const btn = document.getElementById("btn-enable-alerts");
  if (!btn) return;
  if (typeof Notification === "undefined") {
    btn.disabled = true;
    btn.textContent = "Alerts N/A";
    return;
  }
  const syncLabel = () => {
    if (Notification.permission === "granted") {
      btn.textContent = "Alerts On";
    } else if (Notification.permission === "denied") {
      btn.textContent = "Alerts Blocked";
    } else {
      btn.textContent = "Enable Alerts";
    }
  };
  syncLabel();
  btn.addEventListener("click", async () => {
    try {
      await Notification.requestPermission();
    } catch {
      // ignore
    }
    syncLabel();
  });
}

const mobileNavMql =
  typeof window.matchMedia === "function" ? window.matchMedia("(max-width: 1024px)") : null;

function syncMobileNavA11y() {
  if (!dom.navRail) return;
  const isMobile = mobileNavMql ? mobileNavMql.matches : window.innerWidth <= 1024;
  const isOpen = dom.navRail.classList.contains("is-open");
  const hideFromA11y = isMobile && !isOpen;
  dom.navRail.inert = hideFromA11y;
  dom.navRail.setAttribute("aria-hidden", hideFromA11y ? "true" : "false");
  if (dom.btnMobileNav) {
    dom.btnMobileNav.setAttribute("aria-expanded", String(isMobile && isOpen));
  }
}

function closeMobileNav() {
  const hadFocusInside =
    dom.navRail && document.activeElement && dom.navRail.contains(document.activeElement);
  if (dom.navRail) dom.navRail.classList.remove("is-open");
  if (dom.navRailBackdrop) dom.navRailBackdrop.classList.add("hidden");
  syncMobileNavA11y();
  if (hadFocusInside && dom.btnMobileNav && typeof dom.btnMobileNav.focus === "function") {
    dom.btnMobileNav.focus();
  }
}

function activateTab(tabName) {
  const buttons = document.querySelectorAll(".tab-nav .tab-btn");
  const panels = document.querySelectorAll(".dashboard .tab-panel");
  const targetId = "tab-" + tabName;
  state.activeTab = tabName;

  buttons.forEach((b) => {
    const isActive = (b.dataset.tab || "terminal") === tabName;
    b.classList.toggle("active", isActive);
    if (isActive) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  });
  panels.forEach((p) => p.classList.toggle("active", p.id === targetId));
  closeMobileNav();

  if (tabName === "terminal") {
    flushNow("meta", "balances", "orderbook", "chart", "positions", "orders", "diagnostics", "screener", "riskGuards", "bento", "logs");
    if (typeof tablesMod.scrollLogsToBottomIfPinned === "function") {
      tablesMod.scrollLogsToBottomIfPinned();
    }
    if (typeof state.scheduleChartResize === "function") {
      state.scheduleChartResize();
    }
    window.dispatchEvent(new Event("resize"));
  } else if (tabName === "trades") {
    if (state.token) {
      loadAuditOrders(handleUnauthorized);
      loadTcaAnalytics(handleUnauthorized);
    }
    const eqEl = document.getElementById("live-equity-chart");
    if (state.liveEquityChart && eqEl && eqEl.clientWidth > 0) {
      state.liveEquityChart.applyOptions({ width: eqEl.clientWidth });
      state.liveEquityChart.timeScale().fitContent();
    }
  } else if (tabName === "backtest") {
    syncBacktestSymbols();
  } else if (tabName === "system") {
    flushNow("logs", "resources");
    if (typeof tablesMod.scrollLogsToBottomIfPinned === "function") {
      tablesMod.scrollLogsToBottomIfPinned();
    }
    refreshSystemOps(handleUnauthorized);
  }
}

function initTabs() {
  const buttons = document.querySelectorAll(".tab-nav .tab-btn");
  if (!buttons.length) return;

  buttons.forEach((btn) => {
    btn.addEventListener("click", () => {
      activateTab(btn.dataset.tab || "terminal");
    });
  });

  if (dom.btnMobileNav && dom.navRail) {
    dom.btnMobileNav.addEventListener("click", () => {
      const opening = !dom.navRail.classList.contains("is-open");
      dom.navRail.classList.toggle("is-open", opening);
      if (dom.navRailBackdrop) dom.navRailBackdrop.classList.toggle("hidden", !opening);
      syncMobileNavA11y();
      if (opening) {
        const firstBtn = dom.navRail.querySelector(".tab-btn:not([disabled])");
        if (firstBtn && typeof firstBtn.focus === "function") firstBtn.focus();
      }
    });
  }
  if (dom.navRailBackdrop) {
    dom.navRailBackdrop.addEventListener("click", closeMobileNav);
  }
  syncMobileNavA11y();
  if (mobileNavMql && typeof mobileNavMql.addEventListener === "function") {
    mobileNavMql.addEventListener("change", syncMobileNavA11y);
  } else {
    window.addEventListener("resize", syncMobileNavA11y);
  }
}

function initChromeControls() {
  syncThemeToggleButton();
  if (dom.btnThemeToggle) {
    dom.btnThemeToggle.addEventListener("click", () => {
      toggleTheme();
    });
  }

  if (dom.btnDbHealthChip) {
    dom.btnDbHealthChip.addEventListener("click", () => {
      activateTab("system");
    });
  }

  const syncPresetHighlight = () => {
    if (!dom.wsLatencyPopover) return;
    const active = getWsThresholds().key;
    dom.wsLatencyPopover.querySelectorAll("[data-ws-preset]").forEach((btn) => {
      const isActive = btn.dataset.wsPreset === active;
      btn.classList.toggle("active", isActive);
      btn.setAttribute("aria-pressed", String(isActive));
    });
  };

  if (dom.btnWsTelemetry && dom.wsLatencyPopover) {
    const setWsPopoverOpen = (open, restoreFocus = false) => {
      const hadFocusInside =
        !open &&
        document.activeElement &&
        dom.wsLatencyPopover.contains(document.activeElement);
      dom.wsLatencyPopover.classList.toggle("hidden", !open);
      dom.btnWsTelemetry.setAttribute("aria-expanded", String(open));
      if (restoreFocus && hadFocusInside && typeof dom.btnWsTelemetry.focus === "function") {
        dom.btnWsTelemetry.focus();
      }
    };
    syncPresetHighlight();
    dom.btnWsTelemetry.addEventListener("click", (event) => {
      event.stopPropagation();
      const willOpen = dom.wsLatencyPopover.classList.contains("hidden");
      if (willOpen) syncPresetHighlight();
      setWsPopoverOpen(willOpen, !willOpen);
    });
    dom.wsLatencyPopover.querySelectorAll("[data-ws-preset]").forEach((btn) => {
      btn.addEventListener("click", () => {
        setWsThresholdsPreset(btn.dataset.wsPreset || "default");
        syncPresetHighlight();
        setWsPopoverOpen(false, true);
      });
    });
    const closePop = document.getElementById("btn-ws-popover-close");
    if (closePop) {
      closePop.addEventListener("click", () => {
        setWsPopoverOpen(false, true);
      });
    }
    document.addEventListener("click", (event) => {
      if (
        !dom.wsLatencyPopover.classList.contains("hidden") &&
        !dom.wsLatencyPopover.contains(event.target) &&
        !dom.btnWsTelemetry.contains(event.target)
      ) {
        setWsPopoverOpen(false, false);
      }
    });
  }

  const btnDiagCards = document.getElementById("btn-diag-view-cards");
  const btnDiagTable = document.getElementById("btn-diag-view-table");
  const diagCardsEl = document.getElementById("signal-diagnostics-cards");
  const diagTableWrap = document.getElementById("signal-diagnostics-table-wrap");
  if (btnDiagCards && btnDiagTable && diagCardsEl && diagTableWrap) {
    const syncDiagView = (mode) => {
      state.signalViewMode = mode;
      btnDiagCards.classList.toggle("active", mode === "cards");
      btnDiagTable.classList.toggle("active", mode === "table");
      btnDiagCards.setAttribute("aria-pressed", String(mode === "cards"));
      btnDiagTable.setAttribute("aria-pressed", String(mode === "table"));
      diagCardsEl.classList.toggle("hidden", mode !== "cards");
      diagTableWrap.classList.toggle("hidden", mode !== "table");
    };
    btnDiagCards.addEventListener("click", () => syncDiagView("cards"));
    btnDiagTable.addEventListener("click", () => syncDiagView("table"));
  }

  document.querySelectorAll("[data-tape-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const cat = btn.dataset.tapeFilter || "all";
      state.logsTapeCategory = cat;
      document.querySelectorAll("[data-tape-filter]").forEach((b) => {
        const isActive = (b.dataset.tapeFilter || "all") === cat;
        b.classList.toggle("active", isActive);
        b.setAttribute("aria-pressed", String(isActive));
      });
      if (state.lastSnapshot) renderLogs(state.lastSnapshot.logs, true);
    });
  });
}

function bindTopbarAndActions() {
  if (dom.btnTokenHelp && dom.tokenHelpHint) {
    dom.btnTokenHelp.addEventListener("click", () => {
      const opening = dom.tokenHelpHint.classList.contains("hidden");
      dom.tokenHelpHint.classList.toggle("hidden", !opening);
      dom.btnTokenHelp.setAttribute("aria-expanded", String(opening));
    });
  }

  if (dom.btnScreenerRefresh) {
    dom.btnScreenerRefresh.addEventListener("click", async () => {
      if (!state.token) return;
      dom.btnScreenerRefresh.disabled = true;
      try {
        const res = await apiFetch(state.token, "/api/v1/screener/refresh", { method: "POST" });
        const snap =
          res && res.screener
            ? res.screener
            : res && (Array.isArray(res.candidates) || Array.isArray(res.pairs))
              ? res
              : null;
        if (snap) renderScreener(snap, selectSymbol);
        showBanner("Pair screener scan completed.", "info");
        showToast("Pair screener refreshed", "success");
      } catch (err) {
        if (err.message === "UNAUTHORIZED") handleUnauthorized();
        else showBanner("Screener refresh failed: " + err.message, "error");
      } finally {
        dom.btnScreenerRefresh.disabled = !state.token;
      }
    });
  }

  if (dom.authForm) {
    dom.authForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const entered = dom.tokenInput.value.trim();
      if (!entered) {
        showBanner("Please enter an admin token.", "warn");
        return;
      }
      state.token = entered;
      saveStoredToken(entered);
      if (dom.tokenHelpHint) dom.tokenHelpHint.classList.add("hidden");
      if (dom.btnTokenHelp) dom.btnTokenHelp.setAttribute("aria-expanded", "false");
      await bootstrapSession();
      if (state.activeTab === "system" && state.token) refreshSystemOps(handleUnauthorized);
    });
  }

  if (dom.btnLogout) {
    dom.btnLogout.addEventListener("click", () => {
      disconnectWebSocket(true);
      state.token = "";
      clearStoredToken();
      if (dom.tokenInput) dom.tokenInput.value = "";
      setAuthBarState(false);
      setConnectionState("idle");
      resetDashboardState();
      fetchPreAuthHealth();
      showBanner("Session token cleared.", "warn");
    });
  }

  if (dom.symbolSelect) {
    dom.symbolSelect.addEventListener("change", () => {
      selectSymbol(dom.symbolSelect.value);
    });
  }

  if (dom.btnCbOpenConfig) {
    dom.btnCbOpenConfig.addEventListener("click", () => {
      if (!state.token) return;
      openConfigDrawer(closeSetupModal, handleUnauthorized, { group: "circuit" });
    });
  }

  if (dom.btnToggle) {
    dom.btnToggle.addEventListener("click", async () => {
      if (!state.token) return;
      dom.btnToggle.disabled = true;
      try {
        const res = await apiFetch(state.token, "/api/v1/control/toggle", { method: "POST" });
        const msg =
          res && typeof res.is_running === "boolean"
            ? res.is_running
              ? "Bot started (RUNNING)."
              : "Bot paused (PAUSED)."
            : res && res.message
              ? String(res.message)
              : "Bot state toggled.";
        showBanner(msg, "success");
        showToast(msg, "success");
        const status = await apiFetch(state.token, "/api/v1/status");
        renderSnapshot(status);
        flushNow("meta");
      } catch (err) {
        if (err.message === "UNAUTHORIZED") handleUnauthorized();
        else showBanner("Toggle failed: " + err.message, "error");
      } finally {
        dom.btnToggle.disabled = !state.token || state.setupRequired;
        if (dom.btnConfig) dom.btnConfig.disabled = !state.token;
      }
    });
  }

  if (dom.btnPanic) {
    dom.btnPanic.addEventListener("click", () => {
      if (!state.token) return;
      if (!dom.panicConfirmBar) return;
      const snap = state.lastSnapshot || {};
      const posCount = Array.isArray(snap.positions) ? snap.positions.length : 0;
      const ordCount = Array.isArray(snap.open_orders) ? snap.open_orders.length : 0;
      if (dom.panicConfirmText) {
        dom.panicConfirmText.textContent = `Close ${posCount} open position(s) at market and cancel ${ordCount} open order(s)?`;
      }
      dom.panicConfirmBar.classList.remove("hidden");
      if (dom.btnPanicCancel && typeof dom.btnPanicCancel.focus === "function") {
        dom.btnPanicCancel.focus();
      }
    });
  }

  if (dom.btnPanicCancel) {
    dom.btnPanicCancel.addEventListener("click", () => {
      if (dom.panicConfirmBar) dom.panicConfirmBar.classList.add("hidden");
      if (dom.btnPanic && typeof dom.btnPanic.focus === "function") dom.btnPanic.focus();
    });
  }

  if (dom.btnPanicConfirm) {
    dom.btnPanicConfirm.addEventListener("click", async () => {
      if (!state.token) return;
      dom.btnPanicConfirm.disabled = true;
      if (dom.btnPanic) dom.btnPanic.disabled = true;
      if (dom.btnToggle) dom.btnToggle.disabled = true;
      try {
        const res = await apiFetch(state.token, "/api/v1/control/panic-exit", { method: "POST" });
        const canceled =
          typeof (res && res.canceled_orders) === "number"
            ? res.canceled_orders
            : Array.isArray(res && res.canceled_orders)
              ? res.canceled_orders.length
              : 0;
        const closed =
          typeof (res && res.closed_positions) === "number"
            ? res.closed_positions
            : Array.isArray(res && res.closed_positions)
              ? res.closed_positions.length
              : 0;
        const errors = Array.isArray(res && res.errors) ? res.errors : [];
        const summary = `Panic exit executed: ${canceled} order(s) canceled, ${closed} position(s) closed.`;
        const msg = errors.length > 0 ? `${summary} Errors: ${errors.join("; ")}` : summary;
        showBanner(msg, errors.length > 0 ? "error" : "warn");
        showToast(summary, errors.length > 0 ? "error" : "warn");
        if (dom.panicConfirmBar) dom.panicConfirmBar.classList.add("hidden");
        const status = await apiFetch(state.token, "/api/v1/status");
        renderSnapshot(status);
        flushNow("meta", "positions", "orders");
      } catch (err) {
        if (err.message === "UNAUTHORIZED") handleUnauthorized();
        else showBanner("Panic exit failed: " + err.message, "error");
      } finally {
        dom.btnPanicConfirm.disabled = false;
        if (dom.btnPanic) dom.btnPanic.disabled = !state.token;
        if (dom.btnToggle) dom.btnToggle.disabled = !state.token || state.setupRequired;
        if (dom.btnConfig) dom.btnConfig.disabled = !state.token;
      }
    });
  }

  if (dom.logsLevelFilter) {
    dom.logsLevelFilter.addEventListener("change", () => {
      if (state.lastSnapshot) renderLogs(state.lastSnapshot.logs, true);
    });
  }
  if (dom.logsSearch) {
    dom.logsSearch.addEventListener("input", () => {
      if (state.lastSnapshot) renderLogs(state.lastSnapshot.logs, true);
    });
  }
  if (dom.tradesLimit) {
    dom.tradesLimit.addEventListener("change", () => {
      maybeRefreshMetricsAndTrades(true, handleUnauthorized);
    });
  }

  const refreshAuditBtn = document.getElementById("btn-refresh-audit-orders");
  if (refreshAuditBtn) refreshAuditBtn.addEventListener("click", () => loadAuditOrders(handleUnauthorized));

  const refreshTcaBtn = document.getElementById("btn-refresh-tca");
  if (refreshTcaBtn) refreshTcaBtn.addEventListener("click", () => loadTcaAnalytics(handleUnauthorized));

  const exportBtn = document.getElementById("btn-export-csv");
  if (exportBtn) exportBtn.addEventListener("click", exportTradesCsv);

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      if (isSetupRestarting()) return;
      if (dom.tokenHelpHint && !dom.tokenHelpHint.classList.contains("hidden")) {
        dom.tokenHelpHint.classList.add("hidden");
        if (dom.btnTokenHelp) dom.btnTokenHelp.setAttribute("aria-expanded", "false");
      }
      closeConfigDrawer();
      closeSetupModal();
      closeStopsModal();
      closeMobileNav();
      if (dom.panicConfirmBar && !dom.panicConfirmBar.classList.contains("hidden")) {
        const panicFocused = dom.panicConfirmBar.contains(document.activeElement);
        dom.panicConfirmBar.classList.add("hidden");
        if (panicFocused && dom.btnPanic && typeof dom.btnPanic.focus === "function") {
          dom.btnPanic.focus();
        }
      }
      if (dom.wsLatencyPopover && !dom.wsLatencyPopover.classList.contains("hidden")) {
        const popFocused = dom.wsLatencyPopover.contains(document.activeElement);
        dom.wsLatencyPopover.classList.add("hidden");
        if (dom.btnWsTelemetry) {
          dom.btnWsTelemetry.setAttribute("aria-expanded", "false");
          if (popFocused && typeof dom.btnWsTelemetry.focus === "function") {
            dom.btnWsTelemetry.focus();
          }
        }
      }
      return;
    }
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
      if (!state.token) return;
      const setupOpen = !document.getElementById("setup-modal")?.classList.contains("hidden");
      const stopsOpen = !document.getElementById("stops-modal")?.classList.contains("hidden");
      if (setupOpen || stopsOpen) return;
      event.preventDefault();
      if (isConfigDrawerOpen()) {
        if (dom.configSearch) dom.configSearch.focus();
        return;
      }
      openConfigDrawer(closeSetupModal, handleUnauthorized);
    }
  });
}

function getFocusableElements(container) {
  if (!container) return [];
  const selector =
    'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
  return Array.from(container.querySelectorAll(selector)).filter((el) => {
    if (el.closest(".hidden")) return false;
    return el.offsetParent !== null || el === document.activeElement;
  });
}

function initModalFocusManagement() {
  const modalIds = ["config-modal", "setup-modal", "stops-modal"];
  const lastTriggerByModal = new Map();
  const wasOpenByModal = new Map();

  const syncModalState = (modal) => {
    const isOpen = !modal.classList.contains("hidden");
    const wasOpen = Boolean(wasOpenByModal.get(modal));
    if (isOpen === wasOpen) return;
    wasOpenByModal.set(modal, isOpen);

    if (isOpen) {
      const active = document.activeElement;
      if (active && active instanceof HTMLElement && !modal.contains(active)) {
        lastTriggerByModal.set(modal, active);
      }
      if (!modal.contains(document.activeElement)) {
        const focusables = getFocusableElements(modal);
        if (focusables.length > 0 && typeof focusables[0].focus === "function") {
          focusables[0].focus();
        }
      }
    } else {
      const prev = lastTriggerByModal.get(modal) || modal._returnFocusEl;
      lastTriggerByModal.delete(modal);
      delete modal._returnFocusEl;
      if (prev && prev.isConnected && typeof prev.focus === "function") {
        prev.focus();
      }
    }
  };

  for (const id of modalIds) {
    const modal = document.getElementById(id);
    if (!modal) continue;
    wasOpenByModal.set(modal, !modal.classList.contains("hidden"));
    if (typeof MutationObserver === "function") {
      const obs = new MutationObserver(() => syncModalState(modal));
      obs.observe(modal, { attributes: true, attributeFilter: ["class"] });
    }
  }

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Tab") return;
    const openModals = modalIds
      .map((id) => document.getElementById(id))
      .filter((el) => el && !el.classList.contains("hidden"));
    if (openModals.length === 0) return;
    const activeModal = openModals[openModals.length - 1];
    const focusables = getFocusableElements(activeModal);
    if (focusables.length === 0) return;

    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (!activeModal.contains(document.activeElement)) {
      event.preventDefault();
      first.focus();
      return;
    }
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  });
}

function init() {
  initVisibilityResume(() => {
    if (state.activeTab === "terminal" || state.activeTab === "system") {
      if (typeof tablesMod.scrollLogsToBottomIfPinned === "function") {
        tablesMod.scrollLogsToBottomIfPinned();
      }
    }
    if (state.token) {
      loadHistoricalCandles(state.selectedSymbol, handleUnauthorized, state.chartViewInterval || undefined);
      maybeRefreshMetricsAndTrades(true, handleUnauthorized);
    }
  });
  initRenderPipeline();
  initOrderbook();
  initChart(handleUnauthorized);
  initTabs();
  initChromeControls();
  initConfigDrawer(handleUnauthorized, closeSetupModal);
  initStopsModal(handleUnauthorized);
  initBacktest(handleUnauthorized);
  initSystemDiagnostics(handleUnauthorized);
  initSetupWizard(bootstrapSession, handleUnauthorized);
  initModalFocusManagement();
  initAlertsButton();
  bindTopbarAndActions();

  updateOfflineBanner();
  window.addEventListener("online", updateOfflineBanner);
  window.addEventListener("offline", updateOfflineBanner);

  if (!state.token) setAuthBarState(false);

  if (state.token) {
    if (dom.tokenInput) dom.tokenInput.value = state.token;
    bootstrapSession();
  } else {
    fetchPreAuthHealth();
    showBanner("Enter your admin token to connect to the trading bot.", "warn");
  }
}

init();
