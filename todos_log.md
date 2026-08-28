# Todos Log

Triage + light planning for items pulled from `todos.md`. `todos.md` is intake only;
work gets scoped here. Each entry: source #, area, effort (S/M/L), priority, notes.

Legend — effort: S ≈ <1hr, M ≈ half day, L ≈ multi-session. Priority: P1 do soon, P2 normal, P3 nice-to-have.

**This file holds only OPEN work.** When an item is finished, delete its entry from
this file in the same change that finishes it — do not leave it behind marked "DONE".
The commit message and the code are the record of what was done; git history keeps the
old triage notes if they're ever needed (`git log -p -- todos_log.md`). The only things
that survive a completed item are (a) follow-up work that is still open, which stays
below as its own entry, and (b) a deliberate deferral, which goes in "Deferred by
decision" as a one-liner.

---

## Open

- **#61 (leftover) — the AMS cannot distinguish an empty slot from one holding a
  spool it can't identify.** `printers/status.py` sets `empty = not tray_type`,
  because `tray_type` is the only material field the LAN protocol documents
  (`docs/bambu-lan-protocol.md`) — a third-party spool nobody told the AMS about
  reports the same empty string a bare slot does. The consequence, now that #61
  refuses a positively-wrong material: if A1 holds TPU and the ABS-GF is really
  in A2 *unidentified*, forcing lands on A1 (identity fallback) and is refused,
  and the chooser won't offer A2 because it reads empty. There is no start.
  That combination was already unreachable before #61 — force went to A1 and
  printed ABS-GF out of TPU, which is the accident #61 exists to stop — so
  nothing regressed, but the honest fix is to tell the slot what it holds on the
  printer's own screen. Promote this if a real spool-presence field turns up in
  the telemetry (candidates: `tray_info_idx`, a per-tray load flag) and the
  chooser can tell "empty" from "unidentified". Effort: M, and only if it bites.

- **#29 (leftover) — confirm what was actually dropping the MQTT link.** The
  symptom is fixed (a reconnect no longer reads as OFFLINE) and the link is now
  instrumented, but the *cause* of the original 5-second cycle was never observed,
  because `alembic/env.py` had silently disabled all app logging at boot — the
  container log stopped at "Running database migrations" and never recorded a
  single connect/disconnect. That's fixed too, so the evidence now exists.
  **Next time it flaps, read it off rather than guessing:**
  1. **/logs** (admin, in the nav), filtered to MQTT — every drop is a WARNING with
     the reason code and how long the session lasted. Reason `7` with short uptimes
     ≈ the broker evicting us; a wall of them right after a deploy ≈ a stale
     session. The raw log file on that page has the INFO-level context around it.
  2. The card shows the reconnect count and flags a link as unstable at 3 drops in
     5 min; `GET /api/printers/{id}/status` → `link` has the same numbers.
  3. One suspect left: **printer-side load**. Its broker is documented as stalling
     under load, and the card thumbnails open an RTSP session every 5 s — set
     `CAMERA_ENABLED=false` for an hour and compare the reconnect count. (The
     other suspect, a second PrintMe instance evicting us, is gone: client ids are
     unique per process *and* the local instance is retired, so only the server
     connects now.)
  Effort: S, and only if it recurs.

- **#12 / #25 (leftover) — Entra (Microsoft) sign-in is wired and hardened but
  disabled.** The code side is finished: the `viewer` role, the per-route gate in
  `auth/permissions.py`, `/users`, and the Entra hardening (a specific tenant GUID
  is required — `common`/`organizations`/`consumers` are refused — and a first
  sign-in always provisions a fresh least-privileged `requester` rather than
  adopting a local account by matching email). The switch is off because the Azure
  side doesn't exist yet. **Blocked on you, not on code.**
  Needed: create an Azure app registration (Jason), add the redirect URI, then set
  `MS_CLIENT_ID` / `MS_CLIENT_SECRET` / `MS_TENANT_ID` / `MS_OAUTH_ENABLED=true`
  in `/etc/docker-composefiles/printme/.env` on the host (see `.env.example`),
  then restart. Until then local username/password login is the only path in.

- **#37 — Steve (H2S) has no usable storage.** Not a code bug: the printer's FTP
  root is an empty mount point, so every `STOR` 553s and no print can start. The
  app now diagnoses it instead of echoing the raw FTP code. **Blocked on the
  hardware, not on code** — insert/reseat a working microSD card, then confirm
  with a transfer.

- **Check production for a stranded active job.** A job stuck `printing` with no
  `ended_at` was seen once, but only on the retired local instance running old
  code, so it proves nothing about the server. If one exists on production, the
  JobMonitor failed to close it out and that is a bug worth its own number. Note
  the #55 migration (`d9b4e2a71c53`) only closes strandings where one printer
  holds *more than one* active job, so a lone stuck row survives it untouched.
  Effort: S — it is a look at Jobs.

---

## Numbering note (2026-08-07)

Two items were filed into `todos.md` as **#37** and **#38** against a counter
that still read 37, but **#37** was already taken by the H2S storage item above
and is referenced from shipped code (`printers/ftp_client.py`,
`tests/test_ftp_storage_errors.py`, `docs/bambu-lan-protocol.md`). Code-referenced
numbers win, as before, so the print-time fix is **#38**, the fully editable log
book is **#39**, and the counter is 40.

---

## Numbering note (merge, 2026-08-06)

Two branches independently claimed **#24–#31** while working in parallel: the
part-folders / camera / printer-speed batch (which is baked into shipped code
comments across `files/`, `camera/`, `printers/` and migrations
`b7d1e4f60a3c` / `c8f2a5b7d941`) and, on the auth branch, the host-clock item
filed as `#24`. The code-referenced numbers win, so the host-clock item is
renumbered to **#32** and the counter set to 33. The auth work itself keeps the
**#25** it was renumbered to on that branch. Same situation as the earlier
batch-4 and 2026-08-05 collisions, resolved the same way.

---

## Deferred by decision

Consciously not built. Not blockers — promote one back to `todos.md` if it starts
actually hurting.

- **No compression-ratio check on a zip member** (#58). The triage asked for one
  alongside the absolute cap; it isn't there on purpose. Python's `ZipExtFile`
  already stops decompressing at the declared `file_size`, so a header that lies
  low cannot overrun the cap that *is* checked — a ratio rule would only catch
  members already inside their cap. Meanwhile 3mf metadata is repetitive XML
  that compresses 50:1 or better, so the rule would start refusing real exports.
  The absolute cap is the check that holds.
- **A mesh over `MAX_MODEL_BYTES` (32 MB) is refused rather than streamed**
  (#58). Unlike the other caps this is a real policy limit, not pure headroom:
  `3D/3dmodel.model` stores vertices as XML and a detailed part legitimately
  runs to tens of megabytes. Measuring something larger in-process means
  streaming the vertices (`ET.iterparse`) instead of holding the document.
  Worth doing if anyone actually hits the cap; until then the approver is told
  to check the size in the slicer.
- **An explicit `quantity` is still taken as given, even with a plate named**
  (#59). The triage's server-side option was to recompute whenever a plate is
  named explicitly, which would mean ignoring a stated quantity. The count
  credited is a judgement the caller is allowed to make — one of the two off
  this plate comes off scrap — so the fix defaults from the right plate and
  leaves the field alone. The stale *default* was the bug; the field was not.

- **The support profile is reported only for a plate that has supports** (#51).
  Bambu leaves the whole support block at whatever it was last set to, so a plate
  sliced with supports *off* still carries `support_type = tree(auto)` and a
  30-degree threshold. Itemising those keys would describe supports that will never
  be laid down, so `enable_support` gates the section and the one-line summary says
  "off" — which is the useful answer in that case. Tree geometry
  (`tree_support_*`) is likewise hidden for a grid or snug plate, where a branch
  angle means nothing.
- **No 3D model viewer, and no gcode preview** (#47). The inspector shows the
  plate image Bambu Studio baked into the export, because that is what a sliced
  `.gcode.3mf` contains: `3D/3dmodel.model` in a *sliced* export is a stub, so
  there is no mesh to render, and the only other geometry in the file is the
  toolpath itself. A real viewer means either shipping a WebGL renderer and
  parsing the gcode into layers in the browser, or asking requesters to attach
  the un-sliced project too. The baked preview, the bounding box and the settings
  sheet answer "is this the right file, sliced the right way?", which was the ask.
- **Reports still show unfiled prints as one aggregated series** (#46). Stats
  names them per file because those are *tables*; a report is a chart with one
  line per part, and thirty unfiled files would be thirty lines. The Reports page
  keeps its single opt-in "Unmatched prints" series, whose key is `part_id: None`
  — splitting it would need a series key that isn't a part id, carried through the
  chart, the CSV and the part picker. Stats is where the question "what is that
  time?" gets answered.
- **Assigning a part to a *file* does not retro-credit that file's past prints**
  (#46). Those prints now show up under the file's name in Stats, so they can be
  found; moving them onto the part is still per-print, from the log-book editor,
  where the *"also file the other N of this the same way"* checkbox does the whole
  batch in one go. Doing it automatically on the Files page would silently rewrite
  history from a dropdown two pages away, and #35 already settled that filing a
  print is a judgement about that print.
- **The build-volume fit check is a reference table, not a measurement** (#48).
  `printers/hardware.py` holds published volumes per model because the LAN
  protocol has no build-volume field; a printer whose model isn't in the table
  gets no verdict rather than a wrong one. It also only rotates in the plate
  plane — laying a tall part on its side changes what supports it needs, which is
  a slicing decision, not a fit.
- **A STEP attachment's size is approximate** (#48). STEP is boundary
  representation with no mesh, so the box is taken over the file's explicit
  `CARTESIAN_POINT` coordinates; spline control points can sit outside the surface
  they define. Exact would mean a CAD kernel (OpenCascade) in the image, for a
  figure the approver only needs to the nearest few millimetres. Shown as "about".
- **Queue totals are a floor, not a promise** (#44). A queued job whose file was
  never sliced has no estimate, so a queue containing one shows `12h 40m+` rather
  than quietly under-reporting. Actual-vs-estimate tracking (learning that this
  printer runs 8% over its slice estimate) was considered and skipped.

- **An approval that can't cover the whole request isn't tracked as partly
  filled** (#42). A request may ask for 10,000 parts but one approval queues at
  most `MAX_COPIES` (500) plate runs, and the decision note says how far that
  got ("That's 500 of the 10000 requested"); the request is still `approved`,
  and the rest is queued by hand from Jobs. A remaining-count on the request
  would need re-approval, partial states and a way to know when it's satisfied —
  worth building only if big asks become routine.
- **No CSV/bulk import for back-filled prints** (#31) — decided against: the form
  covers a machine log book being caught up a few entries at a time, and a CSV
  needs a column contract, a matcher and a dry-run preview to be trustworthy.
  Promote it back if hundreds of rows ever need loading from a spreadsheet.
- **A hand-logged print is one row, however many objects it covers** (#31). "40 of
  these in June" is one log line with `quantity=40`, so parts/filament/hours are
  right but it counts as *one* successful print. Splitting it into ten plate runs
  would invent ten dates nobody has.
- **Filament grams for an unmatched external print are hand-entered** (#22). Bambu's
  LAN protocol never reports grams used, and the AMS `remain` percentage is too coarse
  (1% ≈ 10 g) and RFID-only to derive it. Revisit if hand-entry proves annoying.
- **Week/month report buckets at the edge of a range are partial** (#23) — the label is
  the bucket start but only in-range jobs are counted. Fine for "last 90 days"; matters
  only if someone compares a partial first week against full ones.
- **Reports can't filter by printer, and there are no scheduled/emailed reports** (#23).
  Out of scope for the original ask.
- **Print speed is four profiles, not a percentage** (#28). The LAN protocol only has
  `print_speed` with levels 1–4 (Silent/Standard/Sport/Ludicrous), so the card is a
  stepper over those and shows the printer's own `spd_mag`. A slider would have to
  invent values the machine can't accept.
- **Speed is a live printer control, not a job field** (#28). It is not stored on a
  job or replayed at start: it's what you reach for while watching a print go badly,
  and a queued "print this at Sport" would silently apply to whatever the printer
  was doing at the time. Revisit if per-part speed defaults are ever wanted.
- **Auto-part grouping strips `plate N` from upload names.** Bambu Studio exports as
  `<project>_plate_1.gcode.3mf`, so keeping it would name every part `<name> plate 1`.
  The trade: a multi-plate project whose plates are genuinely *different* parts files
  them all onto one and needs them split by hand from the *Part* column. Revisit if
  multi-plate projects with distinct parts per plate become normal here — the fix is
  one entry in `_TRAILING_NOISE` (`files/service.py`).
- **Folders are not backfilled and not inferred from an upload path.** Existing files
  already assigned to a part were left alone, and the tree starts empty by choice;
  folder-drop upload (directory structure → folders) was considered and skipped.
  The upload dialog (#36) files a whole upload into one chosen folder, which is the
  cheap 90% of this; mirroring an on-disk tree would still need a
  folder-per-path-segment create rule and a preview.
- **No app-side alert acknowledgement / mute** (#30). "Clear alerts" sends the printer's
  own `clean_print_error` and re-reads state; nothing is stored on our side, so an HMS
  alert whose condition is still live reappears on the next report. A dismiss-forever
  control would hide a real fault, so per-alert dismissal was deliberately not built.
- **No WebRTC live view** (#26). Would cut latency, but it needs go2rtc's signalling
  websocket and its 8555 media port reachable from the browser — and go2rtc's API is
  unauthenticated and its config carries every printer's LAN access code, which is
  exactly the exposure that got closed. Restoring WebRTC means proxying that websocket
  through the app; MJPEG over our own origin is the right trade for a chamber view.
- **`viewer` narrows what the new role can do, not what the trusted roles can do**
  (#25). Stopping `operator`/`admin` from starting a print remotely was discussed and
  rejected — driving the fleet is the job those roles exist for.
- **A first Entra sign-in never adopts an existing local account by email** (#25). An
  email claim asserts identity, it doesn't prove it, so a new sign-in provisions a
  fresh least-privileged `requester`; an admin links or promotes it from `/users`.
- **`files.html` still uses the stacked-card table treatment rather than a bespoke
  card layout** (#9/#27). The responsive work is done and usable; a purpose-built card
  for the interactive row would be nicer, not necessary.
- **The wide pages are capped at 1700px, not full-bleed** (#34). Files and Jobs opt
  out of the 1200px reading column with `body.wide`; letting them run to 100% would
  stretch a ten-column table across a 34" monitor, which is its own kind of
  unreadable. The other pages stay in the narrow column on purpose.
- **Only a *finished* print can be filed against a part** (#35). A queued job takes
  its part from the file it will print and `start_job` would overwrite any edit, so
  the log book's part picker is offered on terminal rows only.
- **An upload never moves a part that already exists** (#36). The upload dialog's
  folder applies to a part the upload *creates*; picking or matching an existing
  part leaves it where it is, because re-filing it just because the uploader was
  browsing another folder would reorganize the tree behind their back. The tree
  drag and the parts dialog are how a part gets moved.
- **The row editor won't touch what the print physically *was*** (#39) — file,
  plate, AMS use, the name the printer reported, the source and the error code
  stay read-only. Everything else on the row (part, quantity, printer, day,
  duration, outcome, material, filament, note) is editable, because those are
  judgements about a print; changing the first set would make the row a
  different print rather than a corrected one.
- **A queued or running print is still not editable** (#39). Its clock and its
  outcome belong to the JobMonitor until it finishes, and `start_job` would
  overwrite a part edit anyway — the same rule #35 set for re-filing.
- **"The other N the same way" still files only the *part*** (#39). The bulk
  checkbox sends the part/quantity half of the edit to the siblings, never this
  print's day, printer or duration — those are facts about one print.
- **A moved job lands at the end of its new queue, not at the same position**
  (#43). Position numbers only mean something inside one queue, so "third on P1"
  has no counterpart on P2 or in the backlog; the move appends and ▲▼ put it
  where it belongs. Also: moving is a per-row *Move to…* select, not drag and
  drop between queue panels — the select is the control that already works on a
  phone and for the keyboard, and it is the same one the backlog uses. Dragging
  a row now reorders it *within* its queue (#53); dropping it on another
  printer's panel is still not a move, for the same reason.
- **The ▲▼ buttons stay alongside dragging** (#53). Not as a fallback: HTML5 drag
  and drop exists on neither a touch screen nor a keyboard, and the Jobs page gets
  used on a phone standing next to a machine. Drag is the fast path for "pull the
  fifth job to the front"; ▲▼ is the only path on half the devices this runs on.
- **A queue's days figure assumes a number of printing hours a day** (#52).
  `QUEUE_PRINT_HOURS_PER_DAY` (default 24, round-the-clock) is a deployment
  setting, and the tooltip names what it used, because the alternative is either a
  constant buried in the page's JavaScript or no days figure at all — and "26h 15m
  queued" does not answer "is this done this week?". Per-printer or
  learned-from-history rates were considered and skipped: this is a planning
  figure, not a promise, and the queue total it divides is already a floor (#44).
- **A chosen AMS slot is not stored on the job** (#54). Which spool to run down is
  a judgement about the machine as it stands, so it applies to that one start;
  a queued "take it from A3" would still be pointing at A3 after three reloads. The
  consequence is that *Start next* offers no slot choice — it does not know which
  job it is about to run — and neither does a re-queued copy.
- **A tray whose material *disagrees* with the slice is refused; one that says
  nothing is allowed** (#61, overturning #54). #54 allowed the mismatch on the
  grounds that picking it in a dialog showing both materials was the
  confirmation. It wasn't: the same identity fallback is also what `force`
  produces without anyone picking anything, and an ABS-GF plate went out on a
  machine whose A1 held TPU. So the check moved onto the finished `ams_mapping`
  — where a hand-picked tray, an auto-matched one and a forced fallback all
  land — and refuses as a plain `JobError`, with no *Start anyway*. The escape
  #54 was protecting is still there and is the one #61 asked for: a conflict
  needs *both* sides to name a material and disagree, so a slot the AMS cannot
  identify never conflicts, and a spool nobody told the AMS about still prints.
  What's gone is only the case where the machine positively says the slot holds
  something else — the answer to which is to fix the slot, not the software.
- **No external-spool option in the slot chooser** (#54). `use_ams` is a property
  of the queued job (`ams_mapping:[255]`), and Bambu's LAN protocol documents no
  tray value for "the external spool" — inventing one would be guessing at the
  wire format. A job that should print off the spool is queued that way, and the
  chooser says so rather than offering a tray it cannot deliver.
- **Only a queued job can change queues** (#43). A starting or printing job is
  on the machine that is running it — the file is already on its SD card — so
  moving it is Cancel, then move, then Start. A finished one is history and
  moves via the log-book editor (#39), which is a different question ("this was
  logged against the wrong machine") from this one ("print this somewhere else").
- **Filing "the other N the same way" is a client-side loop, not a bulk endpoint**
  (#35). It PATCHes each job in turn and reports how far it got; the matching rule
  (same printer-reported name, still unfiled) is a UI convenience, and putting it in
  the API would make it a contract. Revisit if hundreds of rows ever need it.
