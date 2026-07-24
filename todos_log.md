# Todos Log

Triage + light planning for items pulled from `todos.md`. `todos.md` is intake only;
work gets scoped here. Each entry: source #, area, effort (S/M/L), priority, notes.

Legend — effort: S ≈ <1hr, M ≈ half day, L ≈ multi-session. Priority: P1 do soon, P2 normal, P3 nice-to-have.

Once completed, remove from here. 

---

## Triaged 2026-07-23

### Cross-cutting / larger (P2–P3)

- **#9 — mobile phone friendly.** Responsive audit across all templates. **Effort: L.**
  Findings: viewport meta already present (`base.html`); card grids (dashboard/stats/
  printers) already fluid via `auto-fill minmax()`. Real work was nav, tables, dialogs.
  - **DONE (first pass, all global in `app.css` + `base.html`):**
    - CSS-only collapsible nav (hamburger via hidden checkbox) at `max-width:640px`.
    - `.tbl-wrap` scroll container + `min-width:640px` on mobile → the files/jobs/stats
      tables scroll instead of blowing out the page width (wrapped in all 3 templates).
    - Global `dialog { max-width: calc(100vw - 32px) }` caps the jobs/printers dialogs
      (files dialog already had it from #6).
    - `.content` padding tightened + `.btn.sm` bumped to a touch-sized target on mobile.
  - **REMAINING (optional polish):** table→card treatment for `files.html` (currently
    scrolls; cards would be nicer for the interactive row); real-device pass on the
    printer card controls + AMS trays; consider hoisting duplicated component CSS
    (`.btn`/`.tbl`/`.badge`/`dialog`) out of the per-page `<style>` blocks into `app.css`
    so there's one breakpoint to maintain instead of repeating `@media` per template.
- **#10 — dockerize + move data.** Wrap the app in a container, isolate it, migrate
  existing data. Note the current runtime layout already lives OFF OneDrive at
  `C:/Users/joel.otten/AppData/Local/PrintMe/` (storage/DB/bin) — the container needs
  volume mounts for storage + SQLite, and access to bundled `go2rtc.exe`/`ffmpeg.exe`
  (Linux binaries in-image instead). LAN-only MQTT/FTP to printers must still work from
  inside the container (host networking or explicit port mapping). **Effort: L.**
  Biggest unknown: go2rtc camera restream + printer LAN reachability from a container.

---

## Triaged 2026-07-23 (batch 2 — #12–#16)

These five interlock around one theme: a **general (global) queue** plus a way for
non-admins to feed it. Built together this session.

- **#14 — poll printers for error messages.** Telemetry already streams over MQTT;
  the printer `print` report carries an `hms` array (health-management alerts) plus
  `print_error`/`mc_print_error_code`, none of which were captured or surfaced.
  **Effort: M. DONE.** Added `printers/errors.py` (pure HMS/print-error → code string
  + severity + wiki URL, unit-tested), captured `hms` in `parse_status`, exposed on
  `PrinterStatus.hms` + `print_error_text`, and surfaced as alert rows on the printer
  cards + a fleet alert banner on the dashboard. No new polling loop needed — the MQTT
  push stream already is the poll; the JobMonitor cadence covers freshness.
- **#13 — global queue + per-printer.** Queue was per-printer only (`Job.printer_id`
  NOT NULL). **Effort: L. DONE.** Made `printer_id` nullable → a NULL printer means the
  job sits in the **general backlog**. Added `service.backlog()`, `assign_to_printer()`,
  guarded `start_job` against unassigned jobs, `GET /api/jobs/backlog`,
  `POST /api/jobs/{id}/assign`. Backlog section + "Assign ▸" control on the jobs page.
- **#15 — files "Send to" queues (printer or general).** The files-page "Send to…"
  only FTP-transferred. **Effort: S. DONE.** Replaced with a "Queue on…" control:
  each printer (queues a job on that printer) + "General queue" (backlog). Old
  `/transfer` endpoint kept for the raw-transfer case.
- **#16 — bulk add.** **Effort: S. DONE.** `JobCreate.copies` (1–99) creates N queued
  jobs at once; copies input on both the jobs add-dialog and the files quick-queue.
- **#12 — user requests + login + MS login.** Login already existed (session cookie +
  PBKDF2 admin). **Effort: L. DONE (MS OAuth stubbed).**
  - Added `role` (admin/operator/requester) + `email`/`oauth_sub` to `users`; role gate
    in `AuthMiddleware` (requesters are confined to `/requests`).
  - New `queue_requests/` feature package (named to avoid shadowing PyPI `requests`):
    requesters submit "I want N of <part>" with a note; admins/operators see an inbox
    and **approve** (creates backlog job(s), bridging #13/#16) or **reject**.
  - Microsoft OAuth wiring via authlib behind `ms_oauth_enabled` config, **disabled
    until Azure app creds (client id/secret/tenant) are supplied** — the only piece
    that can't be finished here. authlib is lazy-imported so the app boots without it.
  - **REMAINING (needs you):** create an Azure app registration, set MS_CLIENT_ID /
    MS_CLIENT_SECRET / MS_TENANT_ID / MS_OAUTH_ENABLED=true in `.env`, add the redirect
    URI. See `.env.example`.

---

## Triaged 2026-07-24 (batch 3 — #17–#18 bug fixes)

Two correctness bugs, both **P1, effort S. DONE.**

- **#17 — deleting a file does nothing.** Root cause: `jobs.file_id` was NOT NULL
  with `ondelete="RESTRICT"` and SQLite FK enforcement is on, so any file that had
  ever been queued/printed couldn't be deleted — `db.delete(pf)` raised
  IntegrityError → 500 — and the files-page `del` handler didn't catch errors, so
  the failure was swallowed and the row never re-rendered ("doesn't *seem* to do
  anything"). **Fix:** made `file_id` nullable (migration `f4c6da2b8e91`, mirrors
  the printer_id one); `delete_file` now blocks on an ACTIVE (starting/printing)
  job (→ `FileInUseError` → HTTP 409), deletes still-QUEUED jobs (pending intent),
  and clears `file_id` to NULL on terminal jobs so the **audit log / stats survive**
  (part_id + quantity are already denormalized). Kept RESTRICT as a safety net —
  references are cleared before the file row is deleted. `JobRead.file_id` →
  `int | None`; files-page delete handler now surfaces success/errors. Tests:
  `tests/test_file_delete.py`. Note: a deleted file's *estimated filament weight*
  drops out of per-printer stats (read live from the file); parts-produced and
  actual print-time are unaffected.
- **#18 — stats didn't update when a print finished.** Stats are a live
  aggregation and the stats page auto-refreshes every 10s, so the real gap was the
  **JobMonitor** never marking the job SUCCESS: it only concluded on catching a
  transient `gcode_state=="FINISH"` in a 3s poll, but telemetry is delta-merged and
  the printer flips FINISH→IDLE quickly, so a poll landing after IDLE overwrote
  FINISH left the job stuck in PRINTING forever. **Fix:** completion is now detected
  by FINISH **or** progress reaching 100% (which holds through the whole
  finish/cooldown window) — caught even while still "RUNNING" so a percent reset at
  IDLE can't lose it; a drop to IDLE after running without FINISH/100% is treated as
  a stop → FAILED. Tests: `tests/test_monitor.py`.

---

## Suggested order

1. #9 (mobile responsive — after per-page CSS settles)
2. #10 (docker — largest, do last / when ready to change deployment)
