import { apiFetch } from "./api.js?v=13";
import { closeConfigDrawer } from "./config-drawer.js?v=13";
import { showBanner } from "./modals.js?v=13";
import { state } from "./state.js?v=13";

function getSelectedRadioValue(name, fallback) {
  const el = document.querySelector(`input[name="${name}"]:checked`);
  return el ? el.value : fallback;
}

function syncSetupAuthFields() {
  const method = getSelectedRadioValue("setup-auth-method", "hmac");
  const hmacGroup = document.getElementById("setup-hmac-group");
  const edGroup = document.getElementById("setup-ed25519-group");
  if (hmacGroup) hmacGroup.classList.toggle("hidden", method !== "hmac");
  if (edGroup) edGroup.classList.toggle("hidden", method !== "ed25519");
}

let setupOpenSeq = 0;
let hasSavedApiKey = false;
let hasSavedApiSecret = false;

export function isSetupRestarting() {
  const overlay = document.getElementById("setup-restart-overlay");
  return Boolean(overlay && !overlay.classList.contains("hidden"));
}

async function fetchHealthBootId() {
  try {
    const res = await fetch("/api/v1/health", { cache: "no-store" });
    if (!res.ok) return null;
    const data = await res.json();
    return data && data.boot_id ? String(data.boot_id) : null;
  } catch {
    return null;
  }
}

export function closeSetupModal(force = false) {
  if (!force && isSetupRestarting()) return;
  setupOpenSeq += 1;
  const modal = document.getElementById("setup-modal");
  const backdrop = document.getElementById("setup-backdrop");
  if (modal) modal.classList.add("hidden");
  if (backdrop) backdrop.classList.add("hidden");
}

export async function openSetupModal(onUnauthorized = null) {
  const modal = document.getElementById("setup-modal");
  const backdrop = document.getElementById("setup-backdrop");
  if (!modal || !state.token) return;
  closeConfigDrawer();
  const overlay = document.getElementById("setup-restart-overlay");
  if (overlay) overlay.classList.add("hidden");
  const saveStatus = document.getElementById("setup-save-status");
  if (saveStatus) saveStatus.textContent = "";
  const testResult = document.getElementById("setup-test-result");
  if (testResult) testResult.textContent = "";
  const notifHint = document.getElementById("setup-notif-status");
  if (notifHint) notifHint.textContent = "";
  const clearNotifs = document.getElementById("setup-clear-notifs");
  if (clearNotifs) clearNotifs.checked = false;
  const defaultModeRadio = document.querySelector('input[name="setup-mode"][value="testnet_paper"]');
  if (defaultModeRadio) defaultModeRadio.checked = true;
  const defaultAuthRadio = document.querySelector('input[name="setup-auth-method"][value="hmac"]');
  if (defaultAuthRadio) defaultAuthRadio.checked = true;
  hasSavedApiKey = false;
  hasSavedApiSecret = false;
  const apiKeyInput = document.getElementById("setup-api-key");
  if (apiKeyInput) apiKeyInput.placeholder = "Your Binance API Key";
  const apiSecretInput = document.getElementById("setup-api-secret");
  if (apiSecretInput) apiSecretInput.placeholder = "Your Binance API Secret";
  for (const fieldId of [
    "setup-api-key",
    "setup-api-secret",
    "setup-tg-token",
    "setup-tg-chat-id",
    "setup-discord-webhook",
  ]) {
    const inp = document.getElementById(fieldId);
    if (inp) inp.value = "";
  }
  const pubBox = document.getElementById("setup-pubkey-box");
  if (pubBox) {
    pubBox.textContent = "";
    pubBox.classList.add("hidden");
  }

  if (backdrop) backdrop.classList.remove("hidden");
  modal.classList.remove("hidden");
  syncSetupAuthFields();

  const reqSeq = ++setupOpenSeq;
  try {
    const info = await apiFetch(state.token, "/api/v1/setup/status");
    if (reqSeq !== setupOpenSeq || modal.classList.contains("hidden")) return;
    if (info && info.mode) {
      const radioMode = info.mode === "live_armed" ? "live_disarmed" : info.mode;
      const modeRadio = document.querySelector(`input[name="setup-mode"][value="${radioMode}"]`);
      if (modeRadio) modeRadio.checked = true;
      if (info.mode === "live_armed" && saveStatus) {
        saveStatus.textContent =
          "Note: Bot is currently LIVE ARMED. Saving setup will disarm live orders unless re-armed.";
      }
    }
    if (info && info.auth_method) {
      const authRadio = document.querySelector(`input[name="setup-auth-method"][value="${info.auth_method}"]`);
      if (authRadio) authRadio.checked = true;
    }
    state.setupPrivateKeyPath = info && info.private_key_path ? String(info.private_key_path) : "";
    hasSavedApiKey = Boolean(info && (info.has_api_key || info.api_key_preview));
    hasSavedApiSecret = Boolean(info && (info.has_api_secret || info.has_credentials));
    if (apiKeyInput) {
      apiKeyInput.placeholder = info && info.api_key_preview
        ? String(info.api_key_preview)
        : hasSavedApiKey
          ? "Configured (leave blank to keep)"
          : "Your Binance API Key";
    }
    if (apiSecretInput) {
      apiSecretInput.placeholder = hasSavedApiSecret
        ? "Configured (leave blank to keep)"
        : "Your Binance API Secret";
    }
    const tgTokenInput = document.getElementById("setup-tg-token");
    if (tgTokenInput) {
      tgTokenInput.placeholder = info && info.has_telegram
        ? "Configured (leave blank to keep)"
        : "123456:ABC-DEF...";
    }
    const discordInput = document.getElementById("setup-discord-webhook");
    if (discordInput) {
      discordInput.placeholder = info && info.has_discord
        ? "Configured (leave blank to keep)"
        : "https://discord.com/api/webhooks/...";
    }
    if (notifHint) {
      const parts = [];
      if (info && info.has_telegram) parts.push("Telegram configured");
      if (info && info.has_discord) parts.push("Discord configured");
      notifHint.textContent = parts.length ? `${parts.join(" · ")} (leave blank to preserve)` : "";
    }
    const pubKeyPem = info && (info.public_key_pem || info.public_key);
    if (pubKeyPem && pubBox) {
      pubBox.textContent = pubKeyPem;
      pubBox.classList.remove("hidden");
    }
  } catch (err) {
    if (reqSeq !== setupOpenSeq) return;
    if (err && err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
      closeSetupModal();
      onUnauthorized();
      return;
    }
    // Keep modal open with defaults if status fetch is unavailable
  }
  syncSetupAuthFields();
}

async function pollHealthAndRebootstrap(onBootstrap, prevBootId = null) {
  const deadline = Date.now() + 30000;
  const overlay = document.getElementById("setup-restart-overlay");
  const saveStatus = document.getElementById("setup-save-status");
  let sawRestartBoundary = false;
  let pollCount = 0;

  while (Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    pollCount += 1;
    try {
      const res = await fetch("/api/v1/health", { cache: "no-store" });
      if (!res.ok) {
        sawRestartBoundary = true;
        continue;
      }
      const health = await res.json().catch(() => null);
      const nextBootId = health && health.boot_id ? String(health.boot_id) : null;
      const readyByBootId = Boolean(prevBootId && nextBootId && nextBootId !== prevBootId);
      const readyByLegacy = !prevBootId || !nextBootId ? (sawRestartBoundary || pollCount >= 2) : false;
      if (readyByBootId || sawRestartBoundary || readyByLegacy) {
        if (overlay) overlay.classList.add("hidden");
        closeSetupModal(true);
        if (typeof onBootstrap === "function") await onBootstrap();
        if (state.token) {
          showBanner("Setup saved and bot restarted.", "info");
        }
        return;
      }
    } catch {
      sawRestartBoundary = true;
    }
  }

  if (overlay) overlay.classList.add("hidden");
  if (saveStatus) {
    saveStatus.textContent = "Restart timeout (30s). Please refresh the page or check server status.";
  }
}

export function initSetupWizard(onBootstrap, onUnauthorized = null) {
  const btnOpen = document.getElementById("btn-open-setup");
  const btnSystem = document.getElementById("btn-system-setup");
  const btnCancel = document.getElementById("btn-setup-cancel");
  const setupBackdrop = document.getElementById("setup-backdrop");
  const btnKeygen = document.getElementById("btn-setup-keygen");
  const btnTest = document.getElementById("btn-setup-test");
  const form = document.getElementById("setup-form");

  if (btnOpen) btnOpen.addEventListener("click", () => openSetupModal(onUnauthorized));
  if (btnSystem) btnSystem.addEventListener("click", () => openSetupModal(onUnauthorized));
  if (btnCancel) btnCancel.addEventListener("click", () => closeSetupModal());
  if (setupBackdrop) setupBackdrop.addEventListener("click", () => closeSetupModal());

  document.querySelectorAll('input[name="setup-mode"]').forEach((radio) => {
    radio.addEventListener("change", () => {
      const testResult = document.getElementById("setup-test-result");
      if (testResult) testResult.textContent = "";
    });
  });

  document.querySelectorAll('input[name="setup-auth-method"]').forEach((radio) => {
    radio.addEventListener("change", syncSetupAuthFields);
  });

  if (btnKeygen) {
    btnKeygen.addEventListener("click", async () => {
      if (!state.token) return;
      const pubBox = document.getElementById("setup-pubkey-box");
      btnKeygen.disabled = true;
      try {
        const res = await apiFetch(state.token, "/api/v1/setup/keygen", { method: "POST" });
        state.setupPrivateKeyPath = res && res.private_key_path ? String(res.private_key_path) : "";
        const pubKeyPem = res && (res.public_key_pem || res.public_key);
        if (pubBox) {
          pubBox.textContent = pubKeyPem || JSON.stringify(res, null, 2);
          pubBox.classList.remove("hidden");
        }
      } catch (err) {
        if (err && err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
          closeSetupModal();
          onUnauthorized();
        } else if (pubBox) {
          pubBox.textContent = "Keygen failed: " + err.message;
          pubBox.classList.remove("hidden");
        }
      } finally {
        btnKeygen.disabled = !state.token;
      }
    });
  }

  if (btnTest) {
    btnTest.addEventListener("click", async () => {
      if (!state.token) return;
      const resultEl = document.getElementById("setup-test-result");
      if (resultEl) resultEl.textContent = "Testing connection...";
      btnTest.disabled = true;
      try {
        const authMethod = getSelectedRadioValue("setup-auth-method", "hmac");
        const apiKeyVal = (document.getElementById("setup-api-key")?.value || "").trim();
        const apiSecretVal = (document.getElementById("setup-api-secret")?.value || "").trim();
        const payload = {
          mode: getSelectedRadioValue("setup-mode", "testnet_paper"),
          auth_method: authMethod,
        };
        if (apiKeyVal || !hasSavedApiKey) payload.api_key = apiKeyVal;
        if (apiSecretVal || !hasSavedApiSecret) payload.api_secret = apiSecretVal;
        if (authMethod === "ed25519") {
          payload.private_key_path = state.setupPrivateKeyPath || "keys/binance_ed25519.pem";
        }
        const res = await apiFetch(state.token, "/api/v1/setup/test-connection", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        if (resultEl) {
          resultEl.textContent = res.ok
            ? `Connected (${res.message || "OK"})`
            : `Failed: ${res.error || res.message || "Unknown error"}`;
        }
      } catch (err) {
        if (err && err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
          closeSetupModal();
          onUnauthorized();
        } else if (resultEl) {
          resultEl.textContent = "Test failed: " + err.message;
        }
      } finally {
        btnTest.disabled = !state.token;
      }
    });
  }

  if (form) {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!state.token) return;
      const saveBtn = document.getElementById("btn-setup-save");
      const saveStatus = document.getElementById("setup-save-status");
      const overlay = document.getElementById("setup-restart-overlay");

      if (saveStatus) saveStatus.textContent = "Saving configuration...";
      if (saveBtn) saveBtn.disabled = true;

      try {
        const authMethod = getSelectedRadioValue("setup-auth-method", "hmac");
        const apiKeyVal = (document.getElementById("setup-api-key")?.value || "").trim();
        const apiSecretVal = (document.getElementById("setup-api-secret")?.value || "").trim();
        const payload = {
          mode: getSelectedRadioValue("setup-mode", "testnet_paper"),
          auth_method: authMethod,
        };
        if (apiKeyVal || !hasSavedApiKey) payload.api_key = apiKeyVal;
        if (apiSecretVal || !hasSavedApiSecret) payload.api_secret = apiSecretVal;
        const clearNotifs = Boolean(document.getElementById("setup-clear-notifs")?.checked);
        if (clearNotifs) {
          payload.clear_notifications = true;
        } else {
          const tgTok = (document.getElementById("setup-tg-token")?.value || "").trim();
          const tgChat = (document.getElementById("setup-tg-chat-id")?.value || "").trim();
          const discUrl = (document.getElementById("setup-discord-webhook")?.value || "").trim();
          if (tgTok) payload.telegram_bot_token = tgTok;
          if (tgChat) payload.telegram_chat_id = tgChat;
          if (discUrl) payload.discord_webhook_url = discUrl;
        }
        if (authMethod === "ed25519") {
          payload.private_key_path = state.setupPrivateKeyPath || "keys/binance_ed25519.pem";
        }
        const preSaveBootId = await fetchHealthBootId();
        const res = await apiFetch(state.token, "/api/v1/setup/complete", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        if (res && res.restarting) {
          if (overlay) overlay.classList.remove("hidden");
          const prevBootId = (res && res.boot_id) ? String(res.boot_id) : preSaveBootId;
          await pollHealthAndRebootstrap(onBootstrap, prevBootId);
        } else {
          closeSetupModal(true);
          if (typeof onBootstrap === "function") await onBootstrap();
          showBanner("Setup saved.", "info");
        }
      } catch (err) {
        if (err && err.message === "UNAUTHORIZED" && typeof onUnauthorized === "function") {
          closeSetupModal();
          onUnauthorized();
        } else if (saveStatus) {
          saveStatus.textContent = "Save failed: " + err.message;
        }
      } finally {
        if (saveBtn) saveBtn.disabled = !state.token;
      }
    });
  }
}
