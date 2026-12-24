import { apiFetch } from "./api.js?v=13";
import { showBanner, showToast } from "./modals.js?v=13";
import { state } from "./state.js?v=13";

const GOLIVE_STORAGE_KEY = "bb_golive_checks";

const GOLIVE_ITEMS = [
  { id: "env_secrets", label: "Secrets loaded via .env (API keys, BOT_ADMIN_TOKEN >= 32 chars)" },
  { id: "testnet_soaked", label: "Testnet soak run completed without unhandled errors or circuit trips" },
  { id: "risk_budget", label: "Daily max loss, SL/TP & exposure caps verified against capital" },
  { id: "backup_verified", label: "SQLite WAL online backup created and snapshot listed" },
  { id: "alerts_tested", label: "Telegram/Webhook test alert dispatched cleanly" },
  { id: "live_flag_armed", label: "Dual-key live arming reviewed before disabling paper_trading" },
  { id: "reconcile_clean", label: "Exchange reconcile ran with zero orphan orders or position drift" },
];

function loadGoLiveChecks() {
  try {
    const raw = localStorage.getItem(GOLIVE_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

function saveGoLiveChecks(map) {
  try {
    localStorage.setItem(GOLIVE_STORAGE_KEY, JSON.stringify(map));
  } catch {
    // ignore storage quota errors
  }
}

function renderGoLiveChecklist() {
  const container = document.getElementById("golive-checklist");
  const countEl = document.getElementById("golive-checklist-count");
  if (!container) return;

  const saved = loadGoLiveChecks();
  let checkedCount = 0;
  container.textContent = "";
  const frag = document.createDocumentFragment();

  for (const item of GOLIVE_ITEMS) {
    const checked = Boolean(saved[item.id]);
    if (checked) checkedCount += 1;

    const row = document.createElement("label");
    row.className = "golive-item" + (checked ? " is-checked" : "");

    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = checked;
    cb.dataset.checkId = item.id;
    cb.addEventListener("change", () => {
      const next = loadGoLiveChecks();
      next[item.id] = cb.checked;
      saveGoLiveChecks(next);
      row.classList.toggle("is-checked", cb.checked);
      updateGoLiveCount(next);
    });

    const span = document.createElement("span");
    span.textContent = item.label;
    row.append(cb, span);
    frag.appendChild(row);
  }

  container.appendChild(frag);
  if (countEl) {
    countEl.textContent = `${checkedCount}/${GOLIVE_ITEMS.length} verified`;
  }
}

function updateGoLiveCount(saved) {
  const countEl = document.getElementById("golive-checklist-count");
  if (!countEl) return;
  const done = GOLIVE_ITEMS.reduce((acc, item) => acc + (saved[item.id] ? 1 : 0), 0);
  countEl.textContent = `${done}/${GOLIVE_ITEMS.length} verified`;
}

function updateStorageTelemetry(sh) {
  if (!sh || typeof sh !== "object") return;
  const statusEl = document.getElementById("sys-db-status");
  const sizeEl = document.getElementById("sys-db-size");
  const latEl = document.getElementById("sys-db-latency");

  if (statusEl) {
    const st = String(sh.status || "ok").toUpperCase();
    statusEl.textContent = st;
    statusEl.className =
      "badge " + (st === "OK" ? "badge-running" : st === "WARN" ? "badge-warn" : "badge-fail");
  }
  if (sizeEl) {
    const mb = Number(sh.total_mb ?? 0);
    sizeEl.textContent = `${mb.toFixed(2)} MB`;
  }
  if (latEl) {
    const avgMs = Number(sh.avg_write_ms ?? 0);
    const maxMs = Number(sh.max_write_ms ?? 0);
    latEl.textContent = `${avgMs.toFixed(2)} ms avg (${maxMs.toFixed(2)} ms max)`;
  }
}

function renderReadinessScorecard(data) {
  const scoreEl = document.getElementById("readiness-score-badge");
  const statusEl = document.getElementById("readiness-status-badge");
  const gridEl = document.getElementById("readiness-checks-grid");

  const score = Number(data && data.score != null ? data.score : 0);
  const status = String((data && data.status) || "UNKNOWN").toUpperCase();

  if (scoreEl) {
    scoreEl.textContent = `${score} / 100`;
    scoreEl.className =
      "badge num " +
      (status === "READY" ? "badge-running" : status === "CAUTION" ? "badge-warn" : "badge-fail");
  }
  if (statusEl) {
    statusEl.textContent = status;
    statusEl.className =
      "badge " +
      (status === "READY" ? "badge-running" : status === "CAUTION" ? "badge-warn" : "badge-fail");
  }

  if (!gridEl) return;
  const checks = Array.isArray(data && data.checks) ? data.checks : [];
  if (checks.length === 0) {
    gridEl.textContent = "";
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "No readiness checks returned.";
    gridEl.appendChild(p);
    return;
  }

  gridEl.textContent = "";
  const frag = document.createDocumentFragment();
  for (const chk of checks) {
    const st = String(chk.status || (chk.ok ? "PASS" : "FAIL")).toUpperCase();
    const card = document.createElement("div");
    card.className =
      "readiness-card " +
      (st === "PASS" ? "is-pass" : st === "WARN" ? "is-warn" : "is-fail");

    const top = document.createElement("div");
    top.className = "readiness-card-head";

    const nameEl = document.createElement("span");
    nameEl.className = "readiness-card-title";
    nameEl.textContent = String(chk.name || chk.id || "Check");

    const badge = document.createElement("span");
    badge.className =
      "badge " + (st === "PASS" ? "badge-running" : st === "WARN" ? "badge-warn" : "badge-fail");
    badge.textContent = `${st} · ${chk.weight ? chk.weight : "gate"}`;

    top.append(nameEl, badge);

    const detail = document.createElement("div");
    detail.className = "readiness-card-detail";
    detail.textContent = String(chk.detail || "");

    card.append(top, detail);
    frag.appendChild(card);
  }
  gridEl.appendChild(frag);
}

function renderHardeningPanel(data) {
  const ordersEl = document.getElementById("hardening-orders-label");
  const weightLabel = document.getElementById("hardening-weight-label");
  const weightFill = document.getElementById("hardening-weight-fill");
  const filtersBody = document.getElementById("hardening-filters-body");

  const w = (data && data.weight) || {};
  const oc = (data && data.order_counts) || {};
  const usedW = Number(w.used_weight_1m ?? 0);
  const maxW = Number(w.max_weight_1m ?? 1200) || 1200;
  const wpct = Math.max(0, Math.min(100, Number(w.weight_pct ?? (usedW / maxW) * 100)));

  if (ordersEl) {
    ordersEl.textContent = `Orders 10s/1m: ${oc.order_count_10s ?? 0}/${oc.max_orders_10s ?? 100} · ${oc.order_count_1m ?? 0}/${oc.max_orders_1m ?? 1200}`;
  }
  if (weightLabel) {
    weightLabel.textContent = `${usedW} / ${maxW} (${wpct.toFixed(1)}%)`;
  }
  if (weightFill) {
    weightFill.style.width = `${wpct.toFixed(1)}%`;
    weightFill.setAttribute("aria-valuenow", String(Math.round(wpct)));
    weightFill.classList.toggle("is-warn", wpct >= 75 && wpct < 90);
    weightFill.classList.toggle("is-crit", wpct >= 90);
  }

  if (data && data.storage_health) {
    updateStorageTelemetry(data.storage_health);
  }

  if (!filtersBody) return;
  const rows = Array.isArray(data && data.filters) ? data.filters : [];
  if (rows.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 5;
    td.className = "empty-cell";
    td.textContent = "No exchange filters loaded yet";
    tr.appendChild(td);
    filtersBody.replaceChildren(tr);
    return;
  }

  const frag = document.createDocumentFragment();
  for (const flt of rows) {
    const tr = document.createElement("tr");
    const cols = [
      { text: String(flt.symbol || "--"), num: false },
      { text: String(flt.tick_size ?? "--"), num: true },
      { text: String(flt.step_size ?? "--"), num: true },
      { text: String(flt.min_qty ?? "--"), num: true },
      { text: String(flt.min_notional ?? "--"), num: true },
    ];
    for (const c of cols) {
      const td = document.createElement("td");
      if (c.num) td.className = "num";
      td.textContent = c.text;
      tr.appendChild(td);
    }
    frag.appendChild(tr);
  }
  filtersBody.replaceChildren(frag);
}

function renderBackupsList(backups) {
  const wrap = document.getElementById("backups-list");
  if (!wrap) return;
  const items = Array.isArray(backups) ? backups : [];
  wrap.textContent = "";
  if (items.length === 0) {
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "No online backups archived yet.";
    wrap.appendChild(p);
    return;
  }

  const frag = document.createDocumentFragment();
  for (const item of items) {
    const row = document.createElement("div");
    row.className = "ops-list-row";

    const info = document.createElement("div");
    info.className = "ops-list-main";
    const name = document.createElement("span");
    name.className = "ops-list-title num";
    name.textContent = String(item.filename || "backup.db");
    const meta = document.createElement("span");
    meta.className = "ops-list-sub num";
    const kb = Number(item.size_bytes || 0) / 1024;
    meta.textContent = `${kb.toFixed(1)} KB · ${String(item.created_at || "").slice(0, 19).replace("T", " ")}`;
    info.append(name, meta);

    row.appendChild(info);
    frag.appendChild(row);
  }
  wrap.appendChild(frag);
}

function renderPairLocksList(locks, onUnauthorized) {
  const wrap = document.getElementById("pair-locks-list");
  if (!wrap) return;
  const items = Array.isArray(locks) ? locks : [];
  wrap.textContent = "";
  if (items.length === 0) {
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "No active pair locks.";
    wrap.appendChild(p);
    return;
  }

  const frag = document.createDocumentFragment();
  for (const lk of items) {
    const sym = String(lk.symbol || "*");
    const row = document.createElement("div");
    row.className = "ops-list-row";

    const info = document.createElement("div");
    info.className = "ops-list-main";
    const title = document.createElement("span");
    title.className = "ops-list-title";
    title.textContent = sym === "*" ? "* (ALL PAIRS)" : sym;
    const remMin = Math.max(1, Math.ceil(Number(lk.remaining_seconds || 0) / 60));
    const sub = document.createElement("span");
    sub.className = "ops-list-sub";
    sub.textContent = `${remMin}m left · ${String(lk.reason || "locked")}`;
    info.append(title, sub);

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn btn-ghost btn-sm";
    btn.textContent = "Unlock";
    btn.addEventListener("click", async () => {
      if (!state.token) return;
      btn.disabled = true;
      try {
        const target = sym === "*" ? "_all" : encodeURIComponent(sym);
        await apiFetch(state.token, `/api/v1/risk/locks/${target}`, { method: "DELETE" });
        const fresh = await apiFetch(state.token, "/api/v1/risk/locks");
        renderPairLocksList(fresh && fresh.locks, onUnauthorized);
        showToast(`Unlocked ${sym}`, "success");
      } catch (err) {
        if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
          onUnauthorized();
        } else {
          showBanner("Failed to unlock pair: " + err.message, "error");
        }
      } finally {
        btn.disabled = !state.token;
      }
    });

    row.append(info, btn);
    frag.appendChild(row);
  }
  wrap.appendChild(frag);
}

export async function refreshSystemOps(onUnauthorized) {
  renderGoLiveChecklist();
  if (!state.token) return;

  const endpoints = [
    { key: "readiness", path: "/api/v1/system/readiness", fn: (d) => renderReadinessScorecard(d) },
    { key: "hardening", path: "/api/v1/system/hardening", fn: (d) => renderHardeningPanel(d) },
    { key: "backups", path: "/api/v1/system/backups", fn: (d) => renderBackupsList(d && d.backups) },
    { key: "locks", path: "/api/v1/risk/locks", fn: (d) => renderPairLocksList(d && d.locks, onUnauthorized) },
  ];

  let firstErr = null;
  await Promise.all(
    endpoints.map(async (ep) => {
      try {
        const res = await apiFetch(state.token, ep.path);
        ep.fn(res);
      } catch (err) {
        if (err && err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
          onUnauthorized();
        } else if (err) {
          console.warn(`System ops refresh failed (${ep.key}):`, err.message || err);
          if (!firstErr) firstErr = err.message || String(err);
        }
      }
    })
  );
  if (firstErr) {
    showBanner("System telemetry refresh failed: " + firstErr, "warn");
  }
}

function parseDiagOutputChecks(outputText) {
  if (!outputText || typeof outputText !== "string") return [];
  const parsed = [];
  outputText.split(/\r?\n/).forEach((rawLine) => {
    const line = rawLine.trim();
    if (!line) return;
    if (line.startsWith("[OK]") || line.startsWith("[FAIL]")) {
      const ok = line.startsWith("[OK]");
      const msg = line.replace(/^\[(OK|FAIL)\]\s*/, "");
      parsed.push({ ok, name: msg });
    } else if (
      line.startsWith("CLOCK_OFFSET_MS=") ||
      line.startsWith("ACCOUNT_OK") ||
      line.startsWith("FILTER_OK") ||
      line === "PREFLIGHT_OK"
    ) {
      parsed.push({ ok: true, name: line });
    } else if (line.startsWith("PREFLIGHT_FAIL:")) {
      parsed.push({ ok: false, name: line });
    }
  });
  return parsed;
}

function renderSystemDiagOutput(title, data) {
  const out = document.getElementById("system-diag-output");
  if (!out) return;
  out.textContent = "";

  const heading = document.createElement("div");
  heading.style.fontWeight = "700";
  heading.style.marginBottom = "8px";
  heading.textContent = title;
  out.appendChild(heading);

  if (data && typeof data.sent === "boolean") {
    const ul = document.createElement("ul");
    ul.className = "diag-checklist";
    const li = document.createElement("li");
    const badge = document.createElement("span");
    badge.className = "badge " + (data.sent ? "badge-running" : "badge-muted");
    badge.textContent = data.sent ? "SENT" : "NOT SENT";
    const label = document.createElement("span");
    label.textContent = data.detail
      ? String(data.detail)
      : data.sent
        ? "Notification dispatched"
        : "Notification not sent";
    li.append(badge, label);
    ul.appendChild(li);
    out.appendChild(ul);
  }

  const structuredChecks =
    data && (Array.isArray(data.checks) ? data.checks : Array.isArray(data.results) ? data.results : null);
  const parsedChecks = parseDiagOutputChecks(data && data.output);
  const checks = structuredChecks && structuredChecks.length > 0 ? structuredChecks : parsedChecks;
  if (checks && checks.length > 0) {
    const ul = document.createElement("ul");
    ul.className = "diag-checklist";
    for (const chk of checks) {
      const li = document.createElement("li");
      const ok = chk.ok === true || chk.passed === true || chk.status === "ok" || chk.status === "PASS";
      const badge = document.createElement("span");
      badge.className = "badge " + (ok ? "badge-running" : "badge-fail");
      badge.textContent = ok ? "PASS" : "FAIL";
      const label = document.createElement("span");
      label.textContent =
        (chk.name || chk.check || "Check") +
        (chk.detail || chk.message ? ": " + (chk.detail || chk.message) : "");
      li.append(badge, label);
      ul.appendChild(li);
    }
    out.appendChild(ul);
  }

  const pre = document.createElement("pre");
  pre.className = "diag-json";
  pre.textContent =
    data && typeof data.output === "string" && data.output.trim()
      ? data.output
      : JSON.stringify(data, null, 2);
  out.appendChild(pre);
}

export function renderSystemResources(snap) {
  const rssEl = document.getElementById("sys-rss");
  const cpuEl = document.getElementById("sys-cpu");
  const threadsEl = document.getElementById("sys-threads");
  const loopEl = document.getElementById("sys-loop");
  const wsEl = document.getElementById("sys-ws");

  const res = snap && snap.system_resources;
  const wsExec = snap && snap.ws_execution;

  if (rssEl) {
    rssEl.textContent = res && res.rss_mb != null ? `${Number(res.rss_mb).toFixed(1)} MB` : "--";
  }
  if (cpuEl) {
    cpuEl.textContent = res && res.cpu_pct != null ? `${Number(res.cpu_pct).toFixed(2)}%` : "--";
  }
  if (threadsEl) {
    threadsEl.textContent =
      res && res.threads != null
        ? `${res.threads}${res.ws_clients != null ? ` (${res.ws_clients} WS)` : ""}`
        : "--";
  }
  if (loopEl) {
    const loopName = (res && res.event_loop) || "--";
    const jsonTag =
      wsExec && typeof wsExec.using_orjson === "boolean"
        ? wsExec.using_orjson
          ? "orjson"
          : "stdjson"
        : "N/A";
    loopEl.textContent = `${loopName} · ${jsonTag}`;
  }
  if (wsEl) {
    const modeLabel = state.wsMode || "idle";
    const bytesKb = state.wsLastFrameBytes > 0 ? (state.wsLastFrameBytes / 1024).toFixed(2) + " KB" : "--";
    const orderMs =
      wsExec && wsExec.last_order_latency_ms != null
        ? ` · ${Number(wsExec.last_order_latency_ms).toFixed(0)}ms ord`
        : "";
    wsEl.textContent = `${modeLabel} · ${bytesKb}${orderMs}`;
  }

  const storageHealth = (res && res.storage_health) || (snap && snap.storage_health);
  if (storageHealth) {
    updateStorageTelemetry(storageHealth);
  }
}

export function resetSystemViews() {
  const scoreEl = document.getElementById("readiness-score-badge");
  const statusEl = document.getElementById("readiness-status-badge");
  const gridEl = document.getElementById("readiness-checks-grid");
  if (scoreEl) {
    scoreEl.className = "badge badge-muted num";
    scoreEl.textContent = "-- / 100";
  }
  if (statusEl) {
    statusEl.className = "badge badge-muted";
    statusEl.textContent = "--";
  }
  if (gridEl) {
    gridEl.textContent = "";
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "Connect with admin token to evaluate 8 readiness checks.";
    gridEl.appendChild(p);
  }
  const ordersEl = document.getElementById("hardening-orders-label");
  const weightLabel = document.getElementById("hardening-weight-label");
  const weightFill = document.getElementById("hardening-weight-fill");
  const filtersBody = document.getElementById("hardening-filters-body");
  if (ordersEl) ordersEl.textContent = "Orders 10s/1m: --";
  if (weightLabel) weightLabel.textContent = "0 / 1200 (0%)";
  if (weightFill) {
    weightFill.style.width = "0%";
    weightFill.setAttribute("aria-valuenow", "0");
    weightFill.classList.remove("is-warn", "is-crit");
  }
  if (filtersBody) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 5;
    td.className = "empty-cell";
    td.textContent = "No exchange filters loaded yet";
    tr.appendChild(td);
    filtersBody.replaceChildren(tr);
  }
  const backupsWrap = document.getElementById("backups-list");
  if (backupsWrap) {
    backupsWrap.textContent = "";
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "No backups listed yet.";
    backupsWrap.appendChild(p);
  }
  const locksWrap = document.getElementById("pair-locks-list");
  if (locksWrap) {
    locksWrap.textContent = "";
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "No active pair locks.";
    locksWrap.appendChild(p);
  }
  const recMeta = document.getElementById("reconcile-result-meta");
  if (recMeta) recMeta.textContent = "";
  const diagOut = document.getElementById("system-diag-output");
  if (diagOut) {
    diagOut.textContent = "";
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "Run Doctor, Preflight, or Test Notification to inspect system health.";
    diagOut.appendChild(p);
  }
  const aiOut = document.getElementById("ai-output");
  if (aiOut) aiOut.textContent = "No analysis yet.";
  const aiFocus = document.getElementById("ai-focus");
  if (aiFocus) aiFocus.value = "";
}

export function initSystemDiagnostics(onUnauthorized) {
  renderGoLiveChecklist();

  const actions = [
    { id: "btn-run-doctor", path: "/api/v1/system/doctor", label: "Doctor" },
    { id: "btn-run-preflight", path: "/api/v1/system/preflight", label: "Preflight" },
    { id: "btn-test-notification", path: "/api/v1/system/test-notification", label: "Test Notification" },
  ];
  for (const act of actions) {
    const btn = document.getElementById(act.id);
    if (!btn) continue;
    btn.addEventListener("click", async () => {
      if (!state.token) {
        showBanner("Connect with admin token first.", "warn");
        return;
      }
      btn.disabled = true;
      try {
        const res = await apiFetch(state.token, act.path, { method: "POST" });
        renderSystemDiagOutput(act.label + " Result", res);
      } catch (err) {
        if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
          onUnauthorized();
        } else {
          renderSystemDiagOutput(act.label + " Error", { error: err.message });
        }
      } finally {
        btn.disabled = !state.token;
      }
    });
  }

  const aiForm = document.getElementById("ai-form");
  const aiBtn = document.getElementById("btn-ai-analyze");
  let aiAbortController = null;
  let aiReqSeq = 0;
  const runAiAnalyze = async () => {
    if (!state.token) {
      showBanner("Connect with admin token first.", "warn");
      return;
    }
    const out = document.getElementById("ai-output");
    if (aiAbortController) {
      try {
        aiAbortController.abort();
      } catch {
        // ignore
      }
    }
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    aiAbortController = controller;
    const reqSeq = ++aiReqSeq;
    if (aiBtn) aiBtn.disabled = true;
    if (out) out.textContent = "Analyzing… (up to 2 minutes)";
    try {
      const focusEl = document.getElementById("ai-focus");
      const focus = focusEl ? focusEl.value.trim() : "";
      const res = await apiFetch(state.token, "/api/v1/ai/analyze", {
        method: "POST",
        body: JSON.stringify({ focus }),
        signal: controller ? controller.signal : undefined,
      });
      if (reqSeq !== aiReqSeq) return;
      if (out) out.textContent = res.analysis || "(empty response)";
    } catch (err) {
      if (reqSeq !== aiReqSeq || (err && err.name === "AbortError")) return;
      if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
        onUnauthorized();
      } else if (out) {
        out.textContent = `Error: ${err.message}`;
      }
    } finally {
      if (reqSeq === aiReqSeq) {
        aiAbortController = null;
        if (aiBtn) aiBtn.disabled = !state.token;
      }
    }
  };
  if (aiForm) {
    aiForm.addEventListener("submit", (e) => {
      e.preventDefault();
      runAiAnalyze();
    });
  } else if (aiBtn) {
    aiBtn.addEventListener("click", runAiAnalyze);
  }

  const refreshReadinessBtn = document.getElementById("btn-refresh-readiness");
  if (refreshReadinessBtn) {
    refreshReadinessBtn.addEventListener("click", async () => {
      if (!state.token) {
        showBanner("Connect with admin token first.", "warn");
        return;
      }
      refreshReadinessBtn.disabled = true;
      try {
        const res = await apiFetch(state.token, "/api/v1/system/readiness");
        renderReadinessScorecard(res);
      } catch (err) {
        if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") onUnauthorized();
        else showBanner("Readiness check failed: " + err.message, "error");
      } finally {
        refreshReadinessBtn.disabled = !state.token;
      }
    });
  }

  const refreshHardeningBtn = document.getElementById("btn-refresh-hardening");
  if (refreshHardeningBtn) {
    refreshHardeningBtn.addEventListener("click", async () => {
      if (!state.token) {
        showBanner("Connect with admin token first.", "warn");
        return;
      }
      refreshHardeningBtn.disabled = true;
      try {
        const res = await apiFetch(state.token, "/api/v1/system/hardening");
        renderHardeningPanel(res);
      } catch (err) {
        if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") onUnauthorized();
        else showBanner("Hardening telemetry failed: " + err.message, "error");
      } finally {
        refreshHardeningBtn.disabled = !state.token;
      }
    });
  }

  const createBackupBtn = document.getElementById("btn-create-backup");
  if (createBackupBtn) {
    createBackupBtn.addEventListener("click", async () => {
      if (!state.token) {
        showBanner("Connect with admin token first.", "warn");
        return;
      }
      createBackupBtn.disabled = true;
      try {
        const res = await apiFetch(state.token, "/api/v1/system/backups", { method: "POST" });
        const listRes = await apiFetch(state.token, "/api/v1/system/backups");
        renderBackupsList(listRes && listRes.backups);
        const rdyRes = await apiFetch(state.token, "/api/v1/system/readiness");
        renderReadinessScorecard(rdyRes);
        const fname = res && res.backup ? res.backup.filename : "snapshot";
        showToast(`Backup created: ${fname}`, "success");
      } catch (err) {
        if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") onUnauthorized();
        else showBanner("Backup failed: " + err.message, "error");
      } finally {
        createBackupBtn.disabled = !state.token;
      }
    });
  }

  const reconcileBtn = document.getElementById("btn-manual-reconcile");
  if (reconcileBtn) {
    reconcileBtn.addEventListener("click", async () => {
      if (!state.token) {
        showBanner("Connect with admin token first.", "warn");
        return;
      }
      reconcileBtn.disabled = true;
      try {
        const res = await apiFetch(state.token, "/api/v1/reconcile", { method: "POST" });
        const metaEl = document.getElementById("reconcile-result-meta");
        if (metaEl) {
          const orders = JSON.stringify(res && res.orders ? res.orders : {});
          const pos = JSON.stringify(res && res.positions ? res.positions : {});
          metaEl.textContent = `Reconciled: orders=${orders} positions=${pos}`;
        }
        showToast("Manual reconcile completed", "success");
      } catch (err) {
        if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") onUnauthorized();
        else showBanner("Reconcile failed: " + err.message, "error");
      } finally {
        reconcileBtn.disabled = !state.token;
      }
    });
  }

  const lockForm = document.getElementById("pair-lock-form");
  if (lockForm) {
    lockForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!state.token) {
        showBanner("Connect with admin token first.", "warn");
        return;
      }
      const symEl = document.getElementById("lock-symbol-input");
      const minEl = document.getElementById("lock-minutes-input");
      const reasonEl = document.getElementById("lock-reason-input");
      const addBtn = document.getElementById("btn-add-pair-lock");
      const symbol = (symEl && symEl.value ? symEl.value : "").trim().toUpperCase();
      const minutes = Number(minEl && minEl.value ? minEl.value : 30);
      const reason = (reasonEl && reasonEl.value ? reasonEl.value : "").trim() || "manual_ui";
      if (!symbol) return;

      if (addBtn) addBtn.disabled = true;
      try {
        await apiFetch(state.token, "/api/v1/risk/locks", {
          method: "POST",
          body: JSON.stringify({ symbol, minutes, reason }),
        });
        const listRes = await apiFetch(state.token, "/api/v1/risk/locks");
        renderPairLocksList(listRes && listRes.locks, onUnauthorized);
        if (symEl) symEl.value = "";
        if (reasonEl) reasonEl.value = "";
        showToast(`Locked ${symbol} for ${minutes}m`, "success");
      } catch (err) {
        if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") onUnauthorized();
        else showBanner("Pair lock failed: " + err.message, "error");
      } finally {
        if (addBtn) addBtn.disabled = !state.token;
      }
    });
  }
}
