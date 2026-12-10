import { state } from "./state.js?v=10";

const dirtySections = new Set();
const renderers = new Map();
let rafId = null;
let lastHiddenAt = 0;

export function registerRenderer(section, fn) {
  renderers.set(section, fn);
}

function flush() {
  rafId = null;
  if (document.hidden) return;
  const activeTab = state.activeTab;

  // Always run lightweight chrome/KPI updates regardless of active tab
  const toRun = Array.from(dirtySections);
  for (const section of toRun) {
    // Defer off-screen heavy tab renders until the user views that tab
    if (
      activeTab !== "terminal" &&
      (section === "orderbook" ||
        section === "chart" ||
        section === "positions" ||
        section === "orders" ||
        section === "diagnostics" ||
        section === "screener" ||
        section === "bento")
    ) {
      continue;
    }
    if (activeTab !== "system" && activeTab !== "terminal" && section === "logs") {
      continue;
    }
    if (activeTab !== "system" && section === "resources") {
      continue;
    }
    dirtySections.delete(section);
    const fn = renderers.get(section);
    if (typeof fn === "function") {
      try {
        fn();
      } catch (err) {
        console.error("Renderer error for section", section, err);
      }
    }
  }
}

export function markDirty(...sections) {
  for (const section of sections) {
    dirtySections.add(section);
  }
  if (document.hidden || rafId !== null) return;
  if (typeof requestAnimationFrame === "function") {
    rafId = requestAnimationFrame(flush);
  } else {
    flush();
  }
}

export function flushNow(...extraSections) {
  for (const section of extraSections) {
    dirtySections.add(section);
  }
  if (rafId !== null && typeof cancelAnimationFrame === "function") {
    cancelAnimationFrame(rafId);
    rafId = null;
  }
  flush();
}

export function initVisibilityResume(onStaleResume = null) {
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      lastHiddenAt = Date.now();
      return;
    }
    if (dirtySections.size > 0) {
      markDirty();
    }
    if (lastHiddenAt > 0 && Date.now() - lastHiddenAt >= 10000 && typeof onStaleResume === "function") {
      onStaleResume();
    }
    lastHiddenAt = 0;
  });
}
