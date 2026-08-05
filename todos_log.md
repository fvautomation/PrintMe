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

## Triaged 2026-07-24 (batch 4 — #19–#21)

Intake numbering note: these came in as 17/18/19 because the `next:` counter in
`todos.md` was never bumped after batch 3, so they collided with the already-triaged
#17/#18. Renumbered to **#19/#20/#21**; counter set to 22.

All three are fallout from batch 2/3 landing — both bugs became *reachable* only
once the new features started producing data. **P1, effort S. DONE.**

- **#19 — dashboard not showing my printer.** Not a printer/MQTT problem at all:
  `GET /api/stats/summary` was returning **500**, and `dashboard.html` fetched
  summary + printers in a single `Promise.all`, so one rejection aborted `load()`
  before the printer grid was ever rendered — blank tiles *and* no cards.
  Root cause in `stats/service.py::part_stats`: `func.max(func.iif(..., Job.ended_at,
  None))` erases the column's `DateTime` type, so SQLAlchemy applies no result
  processor and SQLite returns the raw string `"2026-07-24 07:11:51.124377"` →
  `.isoformat()` → `AttributeError`. Only triggered once a job reached SUCCESS with
  a `part_id`, i.e. **exactly after the #18 monitor fix started completing jobs.**
  **Fix:** added `_iso()`, which re-parses a string timestamp via
  `datetime.fromisoformat` so the API always emits real ISO-8601 (the old code
  would have emitted a space-separated non-ISO string even on the happy path).
  Also guarded `db.get(PrintFile, j.file_id)` against a NULL `file_id` in
  `printer_stats` (killed a recurring `SAWarning`). Hardened the dashboard: tiles
  and printer grid now load independently via `Promise.allSettled`, and a stats
  failure degrades to a "Stats unavailable" tile instead of blanking the page.
  Tests: `tests/test_stats.py`.
- **#20 — where is the general queue managed?** Question, not a bug. Answer:
  there is no separate general-queue entity — one `jobs` table, and
  `printer_id IS NULL` *is* the general queue. Logic in `jobs/service.py`
  (`backlog`, `_next_position`, `assign_to_printer`, `create_jobs(printer_id=None)`),
  endpoints in `jobs/router.py`, UI in the "General queue" section of
  `templates/jobs.html`. Three feeders (jobs dialog, files "Queue on…", approved
  part request) all funnel through `jobs.service.create_jobs`. **Documented** in a
  new "Print Queue Model" section in `architecture.md` so this stops being tribal
  knowledge.
- **#21 — can't add a job to the queue anymore.** `GET /api/jobs` was returning
  **500** whenever *any* backlog job existed: `api_list` primed a per-printer
  status cache with `manager.status(j.printer_id)` for every job, and for an
  unassigned job that meant `manager.status(None)` → `PrinterStatus(printer_id=None)`
  → pydantic `ValidationError`. So the first general-queue job (the #13 feature)
  permanently bricked the jobs page: `loadAll()` rejected silently, `files` stayed
  empty, and the add-dialog's `required` file `<select>` had no options, so
  "Queue it" did nothing. **Fix:** `manager.status()` now takes `int | None` and
  returns `None` for "no printer" (distinct from a known-but-offline printer);
  `_enrich` no longer looks up a NULL `file_id`; and `jobs.html` surfaces a load
  failure as a visible banner instead of freezing silently.
  Tests: `tests/test_jobs_api.py`.

Verified end-to-end against the running container (rebuilt): all of
`/api/jobs`, `/api/jobs/backlog`, `/api/stats/summary`, `/api/stats/parts`,
`/api/printers` return 200, and a general-queue add → list → delete round trip
works. 66 tests pass.

---

## Triaged 2026-07-27

- **#22 — log prints started from Bambu Studio / Handy / the touchscreen.** The
  jobs table only ever held prints PrintMe itself launched, so anything started
  outside the app was invisible to the history and to every stat — the "log
  book" had holes in it exactly where casual one-off prints happen. The
  telemetry was already there (`gcode_state`, `subtask_name`, `mc_percent`),
  nothing was writing it down. **Effort: M. DONE.**
  - **One table, not two.** `jobs.source` = `queue` | `external` (migration
    `a7e2c4b91d38`, existing rows backfill to `queue`). `JobMonitor._adopt_external()`
    opens a PRINTING row for any enabled printer running a print with no active
    job; normal completion detection then closes it out. Stats/history needed no
    parallel aggregation.
  - **Duplicate-adoption was the real trap.** Jobs are concluded at 100% *while
    still RUNNING* (#18's cooldown fix), so the next sweep would re-adopt the
    print it just finished — as would our own queue jobs. Guarded by
    `_cooling: {printer_id -> subtask_name}` plus a `progress_pct >= 100` skip
    for the restart-mid-cooldown case. Both are covered by tests.
  - **Attribution.** `match_file_by_name()` matches `subtask_name` to a verified
    library file (case/extension insensitive, 60-char truncation) and inherits
    its part, quantity, weight and estimate. No match → `quantity=0`,
    `part_id=NULL`: counts machine time, never inflates parts produced.
  - **Filament.** Bambu's LAN protocol never reports grams used, so
    `jobs.filament_g` is a nullable hand-entered override, resolved everywhere
    through `effective_filament_g()` (override → file weight → unknown).
    `PATCH /api/jobs/{id}` + click-to-edit on the log row.
  - **Timing.** `estimate_started_at()` back-dates a print adopted mid-flight
    from pct + minutes-remaining, so joining at 50% doesn't log a 3-hour print
    as 4 minutes.
  - UI: Jobs page "Log book" with source/filament/time columns and an
    external-only filter; stats gain an external count per printer + fleet tile.
    Toggle: `TRACK_EXTERNAL_PRINTS` (default on).
  - Tests: `tests/test_external_prints.py` (23 cases). 89 pass. Migration
    up/down verified against a scratch DB; API + page verified end-to-end.
  - **Known gap:** grams for an unmatched print are manual — the AMS `remain`
    percentage is too coarse (1% ≈ 10 g) and RFID-only to derive it. Revisit only
    if hand-entry proves annoying.

---

## Triaged 2026-07-31

- **#23 — report system (time range + selectable parts, charted).** The stats
  page only ever answered "ever, all parts"; there was no way to ask "how many
  brackets did we make in June". **Effort: M. DONE.**
  - New `reports/` feature package — **`service.py` + `router.py` only, no
    models and no migration.** A report is a pure aggregation over `jobs`, the
    same table stats reads, so it can't drift from the log book and old reports
    stay correct if a job is edited. Filament resolves through the shared
    `effective_filament_g()`.
  - **`ended_at` is the timeline**, so a print counts in the period it finished
    in and lands in exactly one bucket. SUCCESS credits parts/filament/time,
    FAILED rides along (success-rate + a "failed prints" metric); queued and
    cancelled are not history.
  - **Empty buckets are emitted** — the axis is generated from the requested
    range, not from the data, otherwise a quiet fortnight silently disappears
    and the trend line lies. `auto` granularity picks day/week/month from the
    window length; `MAX_BUCKETS=400` rejects `?bucket=day&start=1990-01-01`.
  - Part selection: none = every part that actually produced (reporting 200
    flat-zero library parts is noise); explicit selection = exactly those,
    *including* the zero rows, so "did we make any Clips?" gets an answer.
    `include_unmatched` opts in a pseudo-series for the `part_id IS NULL`
    external prints (#22) — machine time only, never parts produced.
  - `GET /api/reports/production` (+ `.csv` with the identical query params).
    Page at `/reports`, nav entry after Stats.
  - UI: date range + presets, grouping, metric switch (parts / prints / failed /
    filament / time), part picker with search, stacked-bar **or** line chart,
    clickable legend to isolate a series, totals-per-part table, CSV download.
    The chart is **hand-rolled SVG** — no chart library, because the app is
    LAN-only (no CDN) and has no build step. Report state is mirrored into the
    URL query string, so a report is bookmarkable/shareable.
  - Tests: `tests/test_reports.py` (13 cases — bucketing, window edges,
    selection, unmatched, CSV). 102 pass. Verified end-to-end against a
    throwaway instance (isolated STORAGE_DIR, port 8899) seeded with 4 months of
    jobs: page + both endpoints 200, CSV downloads, guards return 400.
  - **Known gap:** a week/month bucket at the edge of the range is partial (its
    label is the bucket start, but only in-range jobs are counted). Fine for
    "last 90 days"; matters if someone compares a partial first week against
    full ones. Revisit only if it actually confuses someone.
  - **Not built (deliberately, out of scope for the ask):** filtering a report by
    printer, and scheduled/emailed reports.

---

## Suggested order

1. #9 (mobile responsive — after per-page CSS settles)
2. #10 (docker — largest, do last / when ready to change deployment)
