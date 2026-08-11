// The print-file inspector (#47), shared by every page that can reach a file
// (#50). Pair it with templates/_inspector.html, which carries the dialog.
//
// "Is there a way to see the print file before printing it?" — this is that. A
// sliced 3mf has no model mesh in it, so there is nothing to render in 3D; what
// it does have is the plate preview Bambu Studio baked in, the bounding box of
// what's on the bed, the support profile and the entire resolved slicer config.
// All of it is read off disk when the dialog opens
// (GET /api/files/{id}/analysis), so a file uploaded long before this existed
// shows just as much as a new one.
//
// This started as ~100 lines inside files.html. It moved out when the queue
// needed the same dialog (#50): the queue is where "should I print this?" is
// actually asked, and a second copy of a settings sheet is a second copy to
// drift. Nothing here reads page state — no `files` array, no page-local
// formatter — because the two pages hold different things; every figure comes
// from the analysis response, including the file's own name and size.
(function () {
  const dlg = document.getElementById('inspect-dialog');
  if (!dlg) return;                 // page didn't include _inspector.html
  const iEl = (id) => document.getElementById(id);

  // Which file/plate the dialog is currently showing, so the plate switcher can
  // re-request without the caller having to hold it.
  let fileId = null;

  const closeBtn = iEl('ins-close');
  if (closeBtn) closeBtn.onclick = () => dlg.close();

  const mm = (v) => (v == null ? '—' : `${(+v).toFixed(1)} mm`);
  const dims = (a) => ((a && a.length)
    ? a.map((v) => (+v).toFixed(1)).join(' × ') + ' mm' : '—');
  const grams = (g) => (g == null ? '—' : `${(+g).toFixed(1)} g`);
  const bytes = (b) => `${(b / 1048576).toFixed(1)} MB`;
  const hhmm = (s) => (!s ? '—'
    : (s >= 3600 ? `${Math.floor(s / 3600)}h ${Math.round((s % 3600) / 60)}m`
                 : `${Math.round(s / 60)}m`));

  // A slicer colour is '#RRGGBB' or 'RRGGBBAA' off the wire. Anything that isn't
  // plainly hex is dropped rather than interpolated into a style attribute.
  function cssColor(c) {
    const hex = String(c || '').replace('#', '').slice(0, 6);
    return /^[0-9a-fA-F]{6}$/.test(hex) ? '#' + hex : 'transparent';
  }
  window.cssColor = cssColor;

  // `plate` picks which plate to report on; omit it for the file's first.
  // `name` is only the title shown while the read is in flight — the response
  // carries the authoritative filename, so a caller that has none may skip it.
  async function openInspector(id, { plate = null, name = null } = {}) {
    fileId = id;
    // Keep whatever title is up when none is offered — the plate switcher
    // re-enters here with no name, and blanking it to a placeholder for the
    // length of a zip read reads as the dialog losing its place.
    const title = iEl('ins-title');
    if (name) title.textContent = name;
    else if (!dlg.open) title.textContent = 'Print file';
    iEl('ins-body').innerHTML = '<p class="muted">Reading the file…</p>';
    if (!dlg.open) dlg.showModal();
    let a;
    try {
      a = await api(`/api/files/${id}/analysis${plate ? '?plate=' + plate : ''}`);
    } catch (e) {
      iEl('ins-body').innerHTML =
        `<div class="alert-error">Could not read it: ${esc(e.message)}</div>`;
      return;
    }
    if (a.file && a.file.name) title.textContent = a.file.name;
    render(a);
  }
  window.openInspector = openInspector;

  const figure = (k, v) =>
    `<div class="ins-fig"><div class="k">${k}</div><div class="v">${v}</div></div>`;

  // A (label, value) sheet the server already picked and labelled — 545 keys come
  // out of the gcode and dumping them all would answer nothing.
  const sheet = (rows) => `<table class="ins-tbl">${rows.map((s) =>
    `<tr><td class="k">${esc(s.label)}</td><td>${esc(s.value)}</td></tr>`).join('')}</table>`;

  function render(a) {
    if (!a.ok || !a.plate) {
      iEl('ins-body').innerHTML = `<div class="alert-error">Nothing to show: ${
        esc(a.error || 'this file could not be parsed')}</div>`;
      return;
    }
    const p = a.plate;
    const src = `/api/files/${a.file.id}/thumbnail?plate=${p.index}&v=${
      String(a.file.sha256 || '').slice(0, 8)}`;
    const figs = [
      figure('Print time', hhmm(p.prediction_s)),
      figure('Filament', grams(p.weight_g)),
      figure('Objects', p.object_count || '—'),
      // The parts' own box — the prime tower is on the plate but isn't a part of
      // anything, so it's kept out of this and shown as the bed footprint below.
      figure('Size', dims(p.size_mm)),
      figure('Layers', p.layers != null ? `${p.layers} × ${
        p.objects[0] && p.objects[0].layer_height ? p.objects[0].layer_height + ' mm' : ''}`.trim() : '—'),
      figure('Nozzle', mm(p.nozzle_mm)),
    ].join('');

    const plateSwitch = a.plate_indexes.length > 1
      ? `<div class="ins-plates">${a.plate_indexes.map((i) =>
          `<button class="btn sm ${i === p.index ? '' : 'ghost'} plate-btn" data-plate="${i}">Plate ${i}</button>`).join('')}
         </div>` : '';

    const fits = (p.fits || []).filter((x) => x.fits !== null);
    const fitHtml = fits.length ? `<div class="ins-sec"><h3>Fits on</h3><div class="ins-fits">${
      fits.map((x) => `<span class="fit ${x.fits ? 'yes' : 'no'}" title="${esc(x.model)} build volume ${
        x.volume_mm.join(' × ')} mm">${x.fits ? '✓' : '✗'} ${esc(x.model)}</span>`).join('')
      }</div></div>` : '';

    const filaments = (p.filaments || []).length ? `<div class="ins-sec"><h3>Filament</h3>
      <table class="ins-tbl">${p.filaments.map((fl) => `<tr>
        <td class="k"><span class="swatch" style="background:${cssColor(fl.color)}"></span>${
          esc(fl.type || 'filament')}</td>
        <td>${fl.used_g != null ? (+fl.used_g).toFixed(2) + ' g' : '—'}${
          fl.used_m != null ? ` <span class="muted">· ${(+fl.used_m).toFixed(2)} m</span>` : ''}</td>
        </tr>`).join('')}</table></div>` : '';

    const objects = (p.objects || []).length ? `<div class="ins-sec"><h3>On the plate</h3>
      <table class="ins-tbl">${p.objects.map((o) => `<tr>
        <td class="k">${esc(o.name)}</td>
        <td>${dims(o.size_mm)}${o.layer_height ? ` <span class="muted">· ${o.layer_height} mm layers</span>` : ''}</td>
        </tr>`).join('')}
        ${p.bed_footprint_mm ? `<tr><td class="k">Used on the bed</td><td>${
          dims(p.bed_footprint_mm)}<span class="muted"> — including any prime tower</span></td></tr>` : ''}
        </table></div>` : '';

    // Supports, in their own section (#51). Present only for a plate that has
    // them: Bambu leaves the whole support block at its last value when they are
    // switched off, so the server reports nothing rather than describing supports
    // that will never be laid down. The sheet below still carries its one-line
    // `Supports` row either way — for a plate with none, "off" is the whole
    // answer and belongs beside the shell and infill settings it was sliced with.
    const supports = (p.support_settings || []).length
      ? `<div class="ins-sec"><h3>Supports</h3>${sheet(p.support_settings)}</div>` : '';

    const settings = (p.settings || []).length
      ? `<div class="ins-sec"><h3>Sliced with</h3>${sheet(p.settings)}</div>`
      : `<div class="ins-sec"><h3>Sliced with</h3><p class="ins-note">This export
         carries no settings block — it was made by an older Bambu Studio, or by
         another slicer.</p></div>`;

    iEl('ins-body').innerHTML = `${plateSwitch}
      <div class="ins-top">
        <img class="ins-img" src="${src}" alt="Plate ${p.index} preview"
             onerror="this.style.visibility='hidden'">
        <div class="ins-figs">${figs}</div>
      </div>
      ${fitHtml}${objects}${filaments}${supports}${settings}
      <p class="ins-note" style="margin-top:14px">${esc(a.file.name)} —
        ${esc(bytes(a.file.size_bytes))}, plate ${p.index} of ${a.file.plate_count || 1}${
        a.sliced_with ? `, Bambu Studio ${esc(a.sliced_with)}` : ''}${
        a.printer_model_id ? `, sliced for ${esc(a.printer_model_id)}` : ''}.</p>`;

    iEl('ins-body').querySelectorAll('.plate-btn').forEach((b) => {
      b.onclick = () => openInspector(fileId, { plate: +b.dataset.plate });
    });
  }
})();
