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

- **#29 (leftover) — confirm what was actually dropping the MQTT link.** The
  symptom is fixed (a reconnect no longer reads as OFFLINE) and the link is now
  instrumented, but the *cause* of the original 5-second cycle was never observed,
  because `alembic/env.py` had silently disabled all app logging at boot — the
  container log stopped at "Running database migrations" and never recorded a
  single connect/disconnect. That's fixed too, so the evidence now exists.
  **Next time it flaps, read it off rather than guessing:**
  1. `docker logs printme | Select-String MQTT` — every drop is a WARNING with the
     reason code and how long the session lasted. Reason `7` with short uptimes ≈
     the broker evicting us; a wall of them right after a deploy ≈ a stale session.
  2. The card shows the reconnect count and flags a link as unstable at 3 drops in
     5 min; `GET /api/printers/{id}/status` → `link` has the same numbers.
  3. Two leading suspects, both cheap to rule out. **A second PrintMe instance**
     on the same printer — client ids are now unique per process so they no longer
     evict each other, and if the flapping stopped after this deploy that was it.
     **Printer-side load** — its broker is documented as stalling under load, and
     the card thumbnails open an RTSP session every 5 s; `CAMERA_ENABLED=false`
     for an hour and compare the reconnect count.
  Effort: S, and only if it recurs.

- **#12 (leftover) — Microsoft OAuth is wired but disabled.** The `queue_requests`
  login flow and the authlib wiring are done and shipped; the switch is off because
  the Azure side doesn't exist yet. **Blocked on you, not on code.**
  Needed: create an Azure app registration, add the redirect URI, then set
  `MS_CLIENT_ID` / `MS_CLIENT_SECRET` / `MS_TENANT_ID` / `MS_OAUTH_ENABLED=true`
  in `.env`. See `.env.example`. Until then local username/password login is the
  only path in.

---

## Deferred by decision

Consciously not built. Not blockers — promote one back to `todos.md` if it starts
actually hurting.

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
- **No app-side alert acknowledgement / mute** (#30). "Clear alerts" sends the printer's
  own `clean_print_error` and re-reads state; nothing is stored on our side, so an HMS
  alert whose condition is still live reappears on the next report. A dismiss-forever
  control would hide a real fault, so per-alert dismissal was deliberately not built.
- **No WebRTC live view** (#26). Would cut latency but needs the 8555 ports and a player
  library; MJPEG over our own origin is the right trade for a chamber view on a LAN.
- **`files.html` still uses the stacked-card table treatment rather than a bespoke
  card layout** (#9/#27). The responsive work is done and usable; a purpose-built card
  for the interactive row would be nicer, not necessary.
