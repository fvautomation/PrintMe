# Todos Log

Triage + light planning for items pulled from `todos.md`. `todos.md` is intake only;
work gets scoped here. Each entry: source #, area, effort (S/M/L), priority, notes.

Legend — effort: S ≈ <1hr, M ≈ half day, L ≈ multi-session. Priority: P1 do soon, P2 normal, P3 nice-to-have.

Once completed, remove from here. 

---

## Triaged 2026-07-23

### Cross-cutting / larger (P2–P3)

- **#9 — mobile phone friendly.** Responsive audit across all templates. Current CSS in
  `static/css/app.css` is likely desktop-first. Scope: viewport meta, fluid layouts,
  collapsible nav, touch-sized controls, tables → cards on narrow screens. Do this AFTER
  the per-page CSS fixes (#4/#6/#8) so we're not restyling twice. **Effort: L.**
- **#10 — dockerize + move data.** Wrap the app in a container, isolate it, migrate
  existing data. Note the current runtime layout already lives OFF OneDrive at
  `C:/Users/joel.otten/AppData/Local/PrintMe/` (storage/DB/bin) — the container needs
  volume mounts for storage + SQLite, and access to bundled `go2rtc.exe`/`ffmpeg.exe`
  (Linux binaries in-image instead). LAN-only MQTT/FTP to printers must still work from
  inside the container (host networking or explicit port mapping). **Effort: L.**
  Biggest unknown: go2rtc camera restream + printer LAN reachability from a container.

---

## Suggested order

1. #9 (mobile responsive — after per-page CSS settles)
2. #10 (docker — largest, do last / when ready to change deployment)
