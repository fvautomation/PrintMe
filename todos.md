<!-- next: 61 -->
<!-- Intake only. New item = use the number above, then bump it. Planning/triage lives in todos_log.md. -->
<!-- remove from todos once triaged -->

<!-- #55-#59 came from an external read-only review of main @ 1c22cfd, each one
     re-verified against the working tree on 2026-08-11 before being filed. The
     review's line numbers were wrong throughout (it had start_job 190 lines off);
     the locations below are the checked ones. Its sixth finding — two concurrent
     approvals both queueing jobs — is already fixed by the `_claim` compare-and-set
     in queue_requests/service.py:135-170, so it is not filed here. -->

- [ ] #55 Two starts on one printer can both pass the busy check.
      `start_job` reads `active_job_for_printer` (jobs/service.py:598) and only
      writes `STARTING` at :639, after the AMS resolution and the FTP upload.
      Nothing holds the row in between, so a double-click, a retried request or
      two people starting from two tabs all get past the guard, both upload, and
      both send `start_print`. The printer ends up with two non-terminal job rows
      pointing at it; the monitor closes out whichever one it associates with the
      telemetry and the other stays stuck or gets credited wrongly. The
      `if job.status != QUEUED` on :594 is the same shape for one job started twice.
      The fix pattern already exists in this repo: make QUEUED -> STARTING a
      compare-and-set on the row and check `rowcount`, the way
      `queue_requests/service.py:135-170` claims a request out of PENDING. A
      partial unique index over active statuses per `printer_id` would give the
      printer-level half of it.

- [ ] #56 A cancel and a completion can overwrite each other.
      `cancel_job` (jobs/service.py:706-708) and `mark_success` / `mark_failed`
      (:1116-1128) all plain-assign `status` and commit, from two different
      sessions — the request thread and the JobMonitor sweep. Whichever lands
      second wins with no idea the other happened. Cancel a print in the same few
      seconds the sweep sees it finish and either a completed print is recorded
      CANCELLED (the part credit is lost) or a cancelled one is recorded SUCCESS
      (production that never happened). Same fix as #55: guard the terminal
      transition on the status it is transitioning *from*, so the second write is
      a no-op rather than a silent overwrite.

- [ ] #57 Editing a printer mid-print strands the running job.
      `printers/service.py:42-47` is a bare `setattr` loop over every supplied
      field, with none of the guard `delete()` carries at :74-77. Change
      `ip_address`, `access_code`, or untick `enabled` while a print is running
      and `manager.sync()` tears the MQTT client down (or drops it entirely);
      `JobMonitor._sweep` skips a printer with no status or an offline one, so
      the job sits in PRINTING with no `ended_at` and never fails out — it has to
      be found and cancelled by hand.
      Fix: reuse the `ACTIVE_STATES` check from `delete()` whenever
      `ip_address` / `access_code` / `enabled` is among the changed fields, and
      leave name/model editable freely.
      **Check this against the stuck row already on the live DB** — todos_log
      #37 records job 8 sitting in `printing` since 2026-08-06 with no
      `ended_at`, and this is a mechanism that produces exactly that.

- [ ] #58 A 3mf zip member is read whole, with no size cap.
      `files/threemf.py:153` (model_settings.config), `:166` (slice_info.config),
      `:402` (the bbox json) and `files/geometry.py:247` (the 3D model XML) each
      call `zf.read(...)` on a declared member without ever looking at
      `ZipInfo.file_size`. The only limit anywhere is `max_upload_mb`
      (core/config.py, default 200MB), which bounds the *compressed* upload — a
      compression ratio does the rest. Two things make it worse than a 500 for
      the uploader: the upload path is open to `requester`, the lowest-privileged
      role, and a request attachment is parsed server-side when an *approver*
      opens the approve dialog, so the person who pays for it isn't the person
      who sent it. Single process, so an OOM is the whole app for everyone.
      Fix: check the declared `file_size` (and the ratio against the compressed
      size) before reading, with a small cap — the config members are text — and
      treat anything over it as a verification failure, not a parse error.

- [ ] #59 The add-job dialog keeps the previous plate's quantity.
      `syncFileDefaults` (templates/jobs.html:683-687) is wired to the *file*
      select only, and each `<option>` carries a single `data-plate`/`data-qty`
      pair (:679). Type a different plate number into Plate and Qty stays on the
      old plate's object count; `create_jobs` takes both fields at face value, so
      the job credits the wrong number of parts when it finishes.
      Fix: either give the dialog per-plate object counts and resync Qty when
      Plate changes, or have the server recompute quantity from the file's own
      plate metadata whenever a plate is named explicitly. The second is the
      safer one — it also covers the API being called directly.