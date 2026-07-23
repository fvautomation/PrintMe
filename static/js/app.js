// Shared frontend helpers. Pages call JSON API endpoints from here.
async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try { const body = await res.json(); if (body && body.detail) detail = body.detail; } catch {}
    throw new Error(detail);
  }
  return res.status === 204 ? null : res.json();
}
window.api = api;
