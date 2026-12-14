import { dom, state } from "./state.js?v=13";
import { apiFetch } from "./api.js?v=13";

export function showBanner(message, type) {
  if (!dom.statusBanner) return;
  if (!message) {
    dom.statusBanner.className = "status-banner hidden";
    dom.statusBanner.textContent = "";
    return;
  }
  dom.statusBanner.className = "status-banner " + (type ? "banner-" + type : "");
  dom.statusBanner.textContent = message;
}

export function showToast(message, type = "info", durationMs = 3400) {
  const stack = document.getElementById("toast-stack");
  if (!stack || !message) return;

  const toast = document.createElement("div");
  toast.className = `toast-item toast-${type}`;
  toast.textContent = String(message);
  stack.appendChild(toast);

  // Keep toast stack compact
  while (stack.childElementCount > 4) {
    stack.removeChild(stack.firstElementChild);
  }

  setTimeout(() => {
    toast.classList.add("is-leaving");
    setTimeout(() => {
      if (toast.parentNode) toast.parentNode.removeChild(toast);
    }, 220);
  }, durationMs);
}

let activeStopsPos = null;

export function closeStopsModal() {
  const modal = document.getElementById("stops-modal");
  const backdrop = document.getElementById("stops-backdrop");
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

  if (form) {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!state.token || !activeStopsPos || activeStopsPos.id == null) return;
      const slRaw = (document.getElementById("stops-sl-input")?.value || "").trim();
      const tpRaw = (document.getElementById("stops-tp-input")?.value || "").trim();
      const errEl = document.getElementById("stops-modal-error");
      const saveBtn = document.getElementById("btn-stops-save");

      const payload = {};
      if (slRaw !== "") {
        const slNum = Number(slRaw);
        if (!Number.isFinite(slNum) || slNum <= 0) {
          if (errEl) errEl.textContent = "Invalid Stop Loss price.";
          return;
        }
        payload.stop_loss_price = slNum;
      }
      if (tpRaw !== "") {
        const tpNum = Number(tpRaw);
        if (!Number.isFinite(tpNum) || tpNum <= 0) {
          if (errEl) errEl.textContent = "Invalid Take Profit price.";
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
