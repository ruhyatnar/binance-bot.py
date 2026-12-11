import { apiFetch, clearStoredToken, saveStoredToken } from "./modules/api.js?v=10";
import { initBacktest, syncBacktestSymbols } from "./modules/backtest.js?v=10";
import { initChart, loadHistoricalCandles } from "./modules/chart.js?v=10";
import {
  closeConfigDrawer,
  initConfigDrawer,
  openConfigDrawer,
} from "./modules/config-drawer.js?v=11";
import {
  closeStopsModal,
  initStopsModal,
  showBanner,
  showToast,
} from "./modules/modals.js?v=10";
import { initOrderbook } from "./modules/orderbook.js?v=10";
import { flushNow, initVisibilityResume } from "./modules/render-scheduler.js?v=10";
import { closeSetupModal, initSetupWizard } from "./modules/setup.js?v=11";
import { dom, state } from "./modules/state.js?v=10";
import { initSystemDiagnostics, refreshSystemOps } from "./modules/system.js?v=10";
import {
  exportTradesCsv,
  loadAuditOrders,
  loadTcaAnalytics,
  maybeRefreshMetricsAndTrades,
  renderLogs,
  renderScreener,
} from "./modules/tables.js?v=10";
import { syncThemeToggleButton, toggleTheme } from "./modules/theme.js?v=10";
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
} from "./modules/ws.js?v=11";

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

function closeMobileNav() {
  if (dom.navRail) dom.navRail.classList.remove("is-open");
  if (dom.navRailBackdrop) dom.navRailBackdrop.classList.add("hidden");
}

function activateTab(tabName) {
  const buttons = document.querySelectorAll(".tab-nav .tab-btn");
  const panels = document.querySelectorAll(".dashboard .tab-panel");
  const targetId = "tab-" + tabName;
  state.activeTab = tabName;

  buttons.forEach((b) => b.classList.toggle("active", (b.dataset.tab || "terminal") === tabName));
  panels.forEach((p) => p.classList.toggle("active", p.id === targetId));
  closeMobileNav();

  if (tabName === "terminal") {
    flushNow("meta", "balances", "orderbook", "chart", "positions", "orders", "diagnostics", "screener", "riskGuards", "bento", "logs");
    if (typeof state.scheduleChartResize === "function") {
      state.scheduleChartResize();
    }
    window.dispatchEvent(new Event("resize"));
  } else if (tabName === "trades") {
    if (state.token) {
      loadAuditOrders();
      loadTcaAnalytics();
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
    });
  }
  if (dom.navRailBackdrop) {
    dom.navRailBackdrop.addEventListener("click", closeMobileNav);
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
      btn.classList.toggle("active", btn.dataset.wsPreset === active);
    });
  };

  if (dom.btnWsTelemetry && dom.wsLatencyPopover) {
    syncPresetHighlight();
    dom.btnWsTelemetry.addEventListener("click", (event) => {
      event.stopPropagation();
      syncPresetHighlight();
      dom.wsLatencyPopover.classList.toggle("hidden");
    });
    dom.wsLatencyPopover.querySelectorAll("[data-ws-preset]").forEach((btn) => {
      btn.addEventListener("click", () => {
        setWsThresholdsPreset(btn.dataset.wsPreset || "default");
        syncPresetHighlight();
        dom.wsLatencyPopover.classList.add("hidden");
      });
    });
    const closePop = document.getElementById("btn-ws-popover-close");
    if (closePop) {
      closePop.addEventListener("click", () => {
        dom.wsLatencyPopover.classList.add("hidden");
      });
    }
    document.addEventListener("click", (event) => {
      if (
        !dom.wsLatencyPopover.classList.contains("hidden") &&
        !dom.wsLatencyPopover.contains(event.target) &&
        !dom.btnWsTelemetry.contains(event.target)
      ) {
        dom.wsLatencyPopover.classList.add("hidden");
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
        b.classList.toggle("active", (b.dataset.tapeFilter || "all") === cat);
      });
      if (state.lastSnapshot) renderLogs(state.lastSnapshot.logs, true);
    });
  });
}

function bindTopbarAndActions() {
  if (dom.btnTokenHelp && dom.tokenHelpHint) {
    dom.btnTokenHelp.addEventListener("click", () => {
      dom.tokenHelpHint.classList.toggle("hidden");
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
    dom.authForm.addEventListener("submit", (event) => {
      event.preventDefault();
      const entered = dom.tokenInput.value.trim();
      if (!entered) {
        showBanner("Please enter an admin token.", "warn");
        return;
      }
      state.token = entered;
      saveStoredToken(entered);
      if (dom.tokenHelpHint) dom.tokenHelpHint.classList.add("hidden");
      bootstrapSession();
      if (state.activeTab === "system") refreshSystemOps(handleUnauthorized);
    });
  }

  if (dom.btnLogout) {
    dom.btnLogout.addEventListener("click", () => {
      disconnectWebSocket(true);
      state.token = "";
      clearStoredToken();
      setAuthBarState(false);
      if (dom.tokenInput) dom.tokenInput.value = "";
      if (dom.btnToggle) dom.btnToggle.disabled = true;
      if (dom.btnPanic) dom.btnPanic.disabled = true;
      if (dom.btnConfig) dom.btnConfig.disabled = true;
      if (dom.btnSystemSetup) dom.btnSystemSetup.disabled = true;
      if (dom.btnScreenerRefresh) dom.btnScreenerRefresh.disabled = true;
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
    });
  }

  if (dom.btnPanicCancel) {
    dom.btnPanicCancel.addEventListener("click", () => {
      if (dom.panicConfirmBar) dom.panicConfirmBar.classList.add("hidden");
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
  if (refreshAuditBtn) refreshAuditBtn.addEventListener("click", loadAuditOrders);

  const refreshTcaBtn = document.getElementById("btn-refresh-tca");
  if (refreshTcaBtn) refreshTcaBtn.addEventListener("click", loadTcaAnalytics);

  const exportBtn = document.getElementById("btn-export-csv");
  if (exportBtn) exportBtn.addEventListener("click", exportTradesCsv);

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      closeConfigDrawer();
      closeSetupModal();
      closeStopsModal();
      closeMobileNav();
      if (dom.panicConfirmBar) dom.panicConfirmBar.classList.add("hidden");
      if (dom.wsLatencyPopover) dom.wsLatencyPopover.classList.add("hidden");
      return;
    }
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
      if (!state.token) return;
      const setupOpen = !document.getElementById("setup-modal")?.classList.contains("hidden");
      const stopsOpen = !document.getElementById("stops-modal")?.classList.contains("hidden");
      if (setupOpen || stopsOpen) return;
      event.preventDefault();
      openConfigDrawer(closeSetupModal, handleUnauthorized);
    }
  });
}

function init() {
  initVisibilityResume(() => {
    if (state.token) {
      loadHistoricalCandles(state.selectedSymbol, handleUnauthorized, state.chartViewInterval || undefined);
      maybeRefreshMetricsAndTrades(true, handleUnauthorized);
    }
  });
  initRenderPipeline();
  initOrderbook();
  initChart();
  initTabs();
  initChromeControls();
  initConfigDrawer(handleUnauthorized, closeSetupModal);
  initStopsModal(handleUnauthorized);
  initBacktest(handleUnauthorized);
  initSystemDiagnostics(handleUnauthorized);
  initSetupWizard(bootstrapSession);
  initAlertsButton();
  bindTopbarAndActions();

  updateOfflineBanner();
  window.addEventListener("online", updateOfflineBanner);
  window.addEventListener("offline", updateOfflineBanner);

  if (dom.btnSystemSetup) dom.btnSystemSetup.disabled = !state.token;
  if (dom.btnScreenerRefresh) dom.btnScreenerRefresh.disabled = !state.token;

  if (state.token) {
    if (dom.tokenInput) dom.tokenInput.value = state.token;
    bootstrapSession();
  } else {
    fetchPreAuthHealth();
    showBanner("Enter your admin token to connect to the trading bot.", "warn");
  }
}

init();
