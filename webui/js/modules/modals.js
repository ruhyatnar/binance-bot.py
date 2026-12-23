import { dom, state } from "./state.js?v=13";
import { apiFetch } from "./api.js?v=13";

export function showBanner(message, type) {
  if (!dom.statusBanner) return;
  if (!message) {
    dom.statusBanner.className = "status-banner hidden";
    dom.statusBanner.setAttribute("role", "status");
    dom.statusBanner.setAttribute("aria-live", "polite");
    dom.statusBanner.textContent = "";
    return;
  }
  const isError = type === "error";
  dom.statusBanner.setAttribute("role", isError ? "alert" : "status");
  dom.statusBanner.setAttribute("aria-live", isError ? "assertive" : "polite");
  dom.statusBanner.className = "status-banner " + (type ? "banner-" + type : "");
  dom.statusBanner.textContent = message;
}

export function showToast(message, type = "info", durationMs = 3400) {
  const stack = document.getElementById("toast-stack");
  if (!stack || !message) return;

  const toast = document.createElement("div");
  toast.className = `toast-item toast-${type}`;
  toast.setAttribute("role", type === "error" ? "alert" : "status");
  toast.title = "Click to dismiss";
  toast.style.cursor = "pointer";
  toast.textContent = String(message);
  stack.appendChild(toast);

  // Keep toast stack compact
  while (stack.childElementCount > 4) {
    stack.removeChild(stack.firstElementChild);
  }

  let dismissed = false;
  let hideTimer = null;
  const dismiss = () => {
    if (dismissed) return;
    dismissed = true;
    clearTimeout(hideTimer);
    toast.classList.add("is-leaving");
    setTimeout(() => {
      if (toast.parentNode) toast.parentNode.removeChild(toast);
    }, 220);
  };
  toast.addEventListener("click", dismiss);
  hideTimer = setTimeout(dismiss, durationMs);
}

let activeStopsPos = null;

function clearStopsInvalidState() {
  for (const id of ["stops-sl-input", "stops-tp-input"]) {
    const el = document.getElementById(id);
    if (!el) continue;
    el.removeAttribute("aria-invalid");
    el.removeAttribute("aria-describedby");
  }
}

export function closeStopsModal() {
  const modal = document.getElementById("stops-modal");
  const backdrop = document.getElementById("stops-backdrop");
  clearStopsInvalidState();
  if (modal) modal.classList.add("hidden");
  if (backdrop) backdrop.classList.add("hidden");
  activeStopsPos = null;
}

export function openStopsModal(pos) {
  const modal = document.getElementById("stops-modal");
  const backdrop = document.getElementById("stops-backdrop");
  const titleEl = document.getElementById("stops-modal-title");
  const slInput = document.getElementById("stops-sl-input");
  const tpInput = document.getElementById("stops-tp-input");
  const errEl = document.getElementById("stops-modal-error");
  if (!modal || !pos) return;

  activeStopsPos = pos;
  if (titleEl) {
    titleEl.textContent = `Edit SL / TP — #${pos.id} (${pos.symbol || ""})`;
  }
  if (slInput) {
    slInput.value = pos.stop_loss_price != null ? String(pos.stop_loss_price) : "";
  }
  if (tpInput) {
    tpInput.value = pos.take_profit_price != null ? String(pos.take_profit_price) : "";
  }
  if (errEl) errEl.textContent = "";
  clearStopsInvalidState();
  if (!modal.contains(document.activeElement) && document.activeElement instanceof HTMLElement) {
    modal._returnFocusEl = document.activeElement;
  }
  if (backdrop) backdrop.classList.remove("hidden");
  modal.classList.remove("hidden");
  if (slInput) slInput.focus();
}

export function initStopsModal(onUnauthorized) {
  const form = document.getElementById("stops-form");
  const cancelBtn = document.getElementById("btn-stops-cancel");
  const backdrop = document.getElementById("stops-backdrop");

  if (cancelBtn) cancelBtn.addEventListener("click", closeStopsModal);
  if (backdrop) backdrop.addEventListener("click", closeStopsModal);
  for (const id of ["stops-sl-input", "stops-tp-input"]) {
    const input = document.getElementById(id);
    if (input) {
      input.addEventListener("input", () => {
        input.removeAttribute("aria-invalid");
        input.removeAttribute("aria-describedby");
      });
    }
  }

  if (form) {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!state.token || !activeStopsPos || activeStopsPos.id == null) return;
      const slInput = document.getElementById("stops-sl-input");
      const tpInput = document.getElementById("stops-tp-input");
      const slRaw = (slInput?.value || "").trim();
      const tpRaw = (tpInput?.value || "").trim();
      const errEl = document.getElementById("stops-modal-error");
      const saveBtn = document.getElementById("btn-stops-save");

      clearStopsInvalidState();
      const payload = {};
      if (slRaw !== "") {
        const slNum = Number(slRaw);
        if (!Number.isFinite(slNum) || slNum <= 0) {
          if (errEl) errEl.textContent = "Invalid Stop Loss price. Enter a positive number.";
          if (slInput) {
            slInput.setAttribute("aria-invalid", "true");
            slInput.setAttribute("aria-describedby", "stops-modal-error");
            slInput.focus();
          }
          return;
        }
        payload.stop_loss_price = slNum;
      }
      if (tpRaw !== "") {
        const tpNum = Number(tpRaw);
        if (!Number.isFinite(tpNum) || tpNum <= 0) {
          if (errEl) errEl.textContent = "Invalid Take Profit price. Enter a positive number.";
          if (tpInput) {
            tpInput.setAttribute("aria-invalid", "true");
            tpInput.setAttribute("aria-describedby", "stops-modal-error");
            tpInput.focus();
          }
          return;
        }
        payload.take_profit_price = tpNum;
      }
      if (Object.keys(payload).length === 0) {
        closeStopsModal();
        return;
      }

      if (saveBtn) saveBtn.disabled = true;
      if (errEl) errEl.textContent = "";
      const posId = activeStopsPos.id;
      try {
        await apiFetch(
          state.token,
          "/api/v1/positions/" + encodeURIComponent(posId) + "/stops",
          {
            method: "PATCH",
            body: JSON.stringify(payload),
          }
        );
        const stopsEl = document.getElementById("stops-modal");
        if (stopsEl && !stopsEl.classList.contains("hidden")) {
          closeStopsModal();
        }
        showBanner("Updated SL/TP for position #" + posId + ".", "success");
        showToast("Updated SL/TP for #" + posId, "success");
      } catch (err) {
        if (err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
          closeStopsModal();
          onUnauthorized();
        } else {
          const stopsEl = document.getElementById("stops-modal");
          const isOpen = stopsEl && !stopsEl.classList.contains("hidden");
          if (isOpen && errEl) {
            errEl.textContent = err.message;
          } else {
            showBanner("Failed to update SL/TP for #" + posId + ": " + err.message, "error");
            showToast("Failed to update SL/TP for #" + posId + ": " + err.message, "error");
          }
        }
      } finally {
        if (saveBtn) saveBtn.disabled = false;
      }
    });
  }
}
