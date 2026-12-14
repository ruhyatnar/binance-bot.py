const TOKEN_STORAGE_KEY = "bot_admin_token";

function generateIdempotencyKey() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return "req-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
}

export function loadStoredToken() {
  // Tokens remain strictly in-memory; purge any legacy Web Storage values.
  clearStoredToken();
  return "";
}

export function saveStoredToken(_tok) {
  // Intentionally in-memory only (state.token); never persist secrets to Web Storage.
}

export function clearStoredToken() {
  try {
    localStorage.removeItem(TOKEN_STORAGE_KEY);
  } catch {
    // ignore
  }
  try {
    sessionStorage.removeItem(TOKEN_STORAGE_KEY);
  } catch {
    // ignore
  }
}

export async function apiFetch(token, path, options) {
  const opts = Object.assign({ method: "GET" }, options || {});
  const method = String(opts.method || "GET").toUpperCase();
  const mergedHeaders = Object.assign(
    {
      Authorization: "Bearer " + token,
      Accept: "application/json",
    },
    opts.headers || {}
  );
  if ((method === "POST" || method === "PATCH" || method === "DELETE")) {
    const hasIdem = Object.keys(mergedHeaders).some(
      (k) => k.toLowerCase() === "idempotency-key" || k.toLowerCase() === "x-request-id"
    );
    if (!hasIdem) {
      mergedHeaders["Idempotency-Key"] = generateIdempotencyKey();
    }
  }
  if (typeof opts.body === "string") {
    const hasContentType = Object.keys(mergedHeaders).some(
      (k) => k.toLowerCase() === "content-type"
    );
    if (!hasContentType) {
      mergedHeaders["Content-Type"] = "application/json";
    }
  }
  opts.headers = mergedHeaders;
  const res = await fetch(path, opts);
  if (res.status === 401 || res.status === 403) {
    const err = new Error("UNAUTHORIZED");
    err.status = res.status;
    err.code = "UNAUTHORIZED";
    throw err;
  }
  if (!res.ok) {
    let detail = "HTTP " + res.status;
    try {
      const body = await res.json();
      if (body && body.detail !== undefined && body.detail !== null) {
        if (Array.isArray(body.detail)) {
          detail = body.detail
            .map((item) => {
              if (item && typeof item === "object") {
                const loc = Array.isArray(item.loc) ? item.loc.join(".") : "";
                const msg = item.msg || JSON.stringify(item);
                return loc ? loc + ": " + msg : String(msg);
              }
              return String(item);
            })
            .join("; ");
        } else if (typeof body.detail === "object") {
          detail = JSON.stringify(body.detail);
        } else {
          detail = String(body.detail);
        }
      }
    } catch {
      // ignore non-JSON error body
    }
    const err = new Error(detail);
    err.status = res.status;
    if (res.status === 429) {
      err.code = "RATE_LIMITED";
      const ra = res.headers.get("Retry-After");
      const raNum = ra !== null ? Number(ra) : NaN;
      err.retryAfter = Number.isFinite(raNum) && raNum > 0 ? raNum : null;
    }
    throw err;
  }
  return res.json();
}
