export function toFiniteOrNull(value) {
  if (value === null || value === undefined || value === "") return null;
  const num = Number(value);
  return Number.isFinite(num) ? num : null;
}

export function formatSignedUsd(value, decimals = 2) {
  const num = toFiniteOrNull(value);
  if (num === null) return "--";
  return (num < 0 ? "-$" : "$") + formatNumber(Math.abs(num), decimals);
}

export function formatNumber(value, decimals) {
  const num = toFiniteOrNull(value);
  if (num === null) return "--";
  return num.toLocaleString(undefined, {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

export function formatPrice(value) {
  const num = Number(value);
  if (!Number.isFinite(num)) return "--";
  if (num >= 1000) return formatNumber(num, 2);
  if (num >= 1) return formatNumber(num, 4);
  if (num >= 0.01) return formatNumber(num, 6);
  if (num >= 0.0001) return formatNumber(num, 8);
  return formatNumber(num, 10);
}

export function formatQty(value) {
  const num = Number(value);
  if (!Number.isFinite(num)) return "--";
  if (num >= 100) return formatNumber(num, 2);
  if (num >= 1) return formatNumber(num, 4);
  return formatNumber(num, 6);
}

export function formatTimestamp(ts) {
  if (!ts) return "--";
  try {
    const date = typeof ts === "number"
      ? new Date(ts > 1e12 ? ts : ts * 1000)
      : new Date(ts);
    if (Number.isNaN(date.getTime())) return String(ts);
    return date.toLocaleTimeString();
  } catch {
    return String(ts);
  }
}

export function formatDateTime(ts) {
  if (!ts) return "--";
  try {
    const date = typeof ts === "number"
      ? new Date(ts > 1e12 ? ts : ts * 1000)
      : new Date(ts);
    if (Number.isNaN(date.getTime())) return String(ts);
    return date.toLocaleString(undefined, {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return String(ts);
  }
}

export function formatCompactUsd(value) {
  const num = Number(value);
  if (!Number.isFinite(num)) return "--";
  if (num >= 1e9) return "$" + (num / 1e9).toFixed(2) + "B";
  if (num >= 1e6) return "$" + (num / 1e6).toFixed(2) + "M";
  if (num >= 1e3) return "$" + (num / 1e3).toFixed(1) + "K";
  return "$" + num.toFixed(0);
}

export function normalizeCandle(raw) {
  if (!raw || typeof raw !== "object") return null;
  let t = raw.time !== undefined && raw.time !== null ? raw.time : raw.open_time;
  if (typeof t === "string") {
    const parsed = Date.parse(t);
    if (!Number.isFinite(parsed)) return null;
    t = Math.floor(parsed / 1000);
  } else if (typeof t === "number") {
    t = t > 1e12 ? Math.floor(t / 1000) : Math.floor(t);
  } else {
    return null;
  }

  const open = Number(raw.open);
  const high = Number(raw.high);
  const low = Number(raw.low);
  const close = Number(raw.close);
  const volumeRaw = Number(raw.volume ?? raw.quote_volume ?? 0);
  const volume = Number.isFinite(volumeRaw) && volumeRaw >= 0 ? volumeRaw : 0;
  if (
    !Number.isFinite(t) ||
    !Number.isFinite(open) ||
    !Number.isFinite(high) ||
    !Number.isFinite(low) ||
    !Number.isFinite(close)
  ) {
    return null;
  }
  return { time: t, open, high, low, close, volume };
}

export function escapeCsvCell(value) {
  let str = value === null || value === undefined ? "" : String(value);
  const isNumeric = /^-?\d+(\.\d+)?([eE][+-]?\d+)?$/.test(str);
  if (!isNumeric && (/^\s*[=+\-@]/.test(str) || /^[\t\r]/.test(str))) {
    str = "'" + str;
  }
  if (/[",\n\r]/.test(str)) {
    str = '"' + str.replace(/"/g, '""') + '"';
  }
  return str;
}
