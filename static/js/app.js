// Shared frontend helpers. Pages call JSON API endpoints from here.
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
