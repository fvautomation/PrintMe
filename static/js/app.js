// Shared frontend helpers. Pages call JSON API endpoints from here.

// HTML-escape any value before it goes into an innerHTML/insertAdjacentHTML
// template. MANDATORY for every server-derived string: part names, filenames,
// request notes and usernames are all user-supplied, and a `requester` (the
// least-privileged role) can put text in front of staff via the request inbox.
// Prefer .textContent where the value is the whole node's content; use esc()
// when it has to be interpolated into markup.
const HTML_ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
function esc(value) {
  if (value === null || value === undefined) return "";
  return String(value).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);
}
window.esc = esc;

// --- Client-side error reporting -------------------------------------------
// Half of "the button does nothing" never reaches the server at all: a TypeError
// in a render function, a rejected promise, a request that failed before any
// handler ran. Those are invisible to anyone who cannot stand behind the person
// clicking. Post them to /api/logs/client so they land on the /logs page with
// everything else. See logs/__init__.py.
//
// Rules this must obey, because it runs inside things that are already broken:
//   * never throw, and never await — reporting must not change page behaviour;
//   * never report its own failures (that is the loop);
//   * cap per page load, on top of the server's rate limit and de-duplication.
const REPORT_URL = "/api/logs/client";
const REPORT_CAP = 20;
let reportsLeft = REPORT_CAP;

function reportClientError(message, { level = "ERROR", stack = null } = {}) {
  if (reportsLeft <= 0 || !message) return;
  reportsLeft--;
  try {
    fetch(REPORT_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message: String(message).slice(0, 2000),
        level,
        page: location.pathname + location.search,
        stack: stack ? String(stack).slice(0, 8000) : null,
      }),
      keepalive: true,   // survives the navigation an error often precedes
    }).catch(() => {});  // a failed report is dropped, never re-reported
  } catch (_) { /* nothing here may throw */ }
}
window.reportClientError = reportClientError;

window.addEventListener("error", (e) => {
  // Resource load failures (a 404 on a <script>/<img>) surface here with no
  // message and target !== window; they are not page bugs worth a row.
  if (!e.message) return;
  const where = e.filename ? ` (${e.filename}:${e.lineno}:${e.colno})` : "";
  reportClientError(e.message + where, { stack: e.error && e.error.stack });
});

window.addEventListener("unhandledrejection", (e) => {
  const reason = e.reason;
  const msg = reason instanceof Error ? `${reason.name}: ${reason.message}`
            : `Unhandled promise rejection: ${reason}`;
  reportClientError(msg, { stack: reason && reason.stack });
});

// Latched so a page polling several endpoints doesn't fire one navigation per
// in-flight call the moment a session lapses.
let redirectingToLogin = false;

async function api(path, opts = {}) {
  let res;
  try {
    res = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...opts,
    });
  } catch (netErr) {
    // The request never completed: offline, DNS, TLS, the app restarting, a
    // proxy dropping it. Nothing server-side can log this one.
    if (path !== REPORT_URL) {
      reportClientError(`${opts.method || "GET"} ${path} failed to send: ${netErr.message}`,
                        { stack: netErr.stack });
    }
    throw netErr;
  }
  if (!res.ok) {
    // An expired or revoked session. AuthMiddleware redirects *page* loads to
    // /login but answers /api/* with 401 JSON, and nothing on any page acted on
    // that — so a session that lapsed with a tab open left the fleet grid
    // polling stale data forever, a role change showing "Not authenticated" and
    // silently reverting, and the log page looping on an error. It read as the
    // app being broken rather than as being logged out. Navigate, once.
    // Plain /login, no `next=`: an unvalidated return path is an open redirect,
    // and the login handler already lands each role on a page it can load.
    if (res.status === 401 && !redirectingToLogin) {
      redirectingToLogin = true;
      location.href = "/login";
    }
    let fallback = `${res.status} ${res.statusText}`;
    let detail = null;
    try { const body = await res.json(); if (body && body.detail !== undefined) detail = body.detail; } catch {}
    // FastAPI `detail` may be a plain string or a structured object.
    const msg = (detail && typeof detail === "object") ? (detail.message || fallback)
              : (detail || fallback);
    const err = new Error(msg);
    err.detail = detail;      // structured payload (e.g. {code, missing, forceable})
    err.status = res.status;
    // Report what the page could not have caused and the user cannot explain.
    // Skipped: 401 (an expired session, which redirects to /login by design)
    // and any structured `detail`, which is a designed outcome the page handles
    // — the AMS-mismatch 409 offering a force, for one.
    const designed = detail && typeof detail === "object";
    if (path !== REPORT_URL && res.status !== 401 && !designed) {
      reportClientError(`${opts.method || "GET"} ${path} → ${res.status}: ${msg}`,
                        { level: res.status >= 500 ? "ERROR" : "WARNING" });
    }
    throw err;
  }
  return res.status === 204 ? null : res.json();
}
window.api = api;

// A destructive call the server refuses once, to say what else it would take
// with it. The 409 carries {message, confirmable: true}; if the user agrees it
// goes again with ?confirm=true. Returns true when the operation happened,
// false when the user backed out; anything else still throws.
//
// This exists because several deletes used to reach silently into work the
// confirmation never mentioned — a part delete blanking pending requests and
// un-crediting queued prints, a file delete emptying part of the queue. The
// server is what knows the count, so the server is what asks.
async function apiConfirm(path, opts = {}, param = "confirm") {
  try {
    await api(path, opts);
    return true;
  } catch (e) {
    const d = e.detail;
    if (!(d && typeof d === "object" && d.confirmable)) throw e;
    if (!confirm(`${d.message}\n\nGo ahead anyway?`)) return false;
    await api(`${path}${path.includes("?") ? "&" : "?"}${param}=true`, opts);
    return true;
  }
}
window.apiConfirm = apiConfirm;
