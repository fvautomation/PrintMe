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

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!res.ok) {
    let fallback = `${res.status} ${res.statusText}`;
    let detail = null;
    try { const body = await res.json(); if (body && body.detail !== undefined) detail = body.detail; } catch {}
    // FastAPI `detail` may be a plain string or a structured object.
    const msg = (detail && typeof detail === "object") ? (detail.message || fallback)
              : (detail || fallback);
    const err = new Error(msg);
    err.detail = detail;      // structured payload (e.g. {code, missing, forceable})
    err.status = res.status;
    throw err;
  }
  return res.status === 204 ? null : res.json();
}
window.api = api;
