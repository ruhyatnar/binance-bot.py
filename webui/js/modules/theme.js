const THEME_STORAGE_KEY = "bb_theme";
const listeners = new Set();

const CHART_PALETTES = {
  dark: {
    bg: "#0B0E14",
    text: "#8FA1B5",
    grid: "#1A2230",
    border: "#1E2636",
    up: "#2FA37C",
    down: "#E5534B",
    emaFast: "#4C8DF6",
    emaSlow: "#D99B38",
    volUp: "rgba(47, 163, 124, 0.35)",
    volDown: "rgba(229, 83, 75, 0.35)",
  },
  light: {
    bg: "#F8FAFC",
    text: "#536273",
    grid: "#E1E6ED",
    border: "#CFD8E3",
    up: "#146C43",
    down: "#B42318",
    emaFast: "#1A56A8",
    emaSlow: "#9A5B06",
    volUp: "rgba(20, 108, 67, 0.28)",
    volDown: "rgba(180, 35, 24, 0.28)",
  },
};

export function getTheme() {
  const attr = document.documentElement.dataset.theme;
  return attr === "light" || attr === "dark" ? attr : "dark";
}

export function getChartPalette(theme = getTheme()) {
  return CHART_PALETTES[theme === "light" ? "light" : "dark"];
}

export function syncThemeToggleButton() {
  const btn = document.getElementById("btn-theme-toggle");
  if (!btn) return;
  const theme = getTheme();
  const isLight = theme === "light";
  btn.setAttribute("aria-pressed", String(isLight));
  btn.title = isLight ? "Switch to Dark (Deep Maritime Slate)" : "Switch to Light (Mineral Clearing Ledger)";
  const label = btn.querySelector(".theme-toggle-label");
  if (label) {
    label.textContent = isLight ? "Light" : "Dark";
  }
}

export function setTheme(next) {
  const normalized = next === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = normalized;
  try {
    localStorage.setItem(THEME_STORAGE_KEY, normalized);
  } catch {
    // Ignore storage restriction
  }
  syncThemeToggleButton();
  const palette = getChartPalette(normalized);
  for (const cb of listeners) {
    try {
      cb(palette, normalized);
    } catch {
      // Ignore listener failure
    }
  }
  return normalized;
}

export function toggleTheme() {
  return setTheme(getTheme() === "dark" ? "light" : "dark");
}

export function onThemeChange(cb) {
  if (typeof cb === "function") {
    listeners.add(cb);
  }
  return () => listeners.delete(cb);
}
