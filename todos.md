<!-- next: 37 -->
<!-- Intake only. New item = use the number above, then bump it. Planning/triage lives in todos_log.md. -->
<!-- remove from todos once triaged -->

- [ ] #32 Host clock instability — APP HARDENED, HOST STILL NEEDS FIXING.
      (Filed as #24 on the branch this merged from; renumbered because #24–#31
      were taken by the part-folders/camera/printer-speed batch built in parallel.)
      This WSL2 host's wall clock oscillates +/-24.85s against monotonic (~40
      steps per 100s, measured 2026-08-05). The app no longer breaks under it
      (commit b42fca4): session cookies tolerate a bounded 60s backwards step,
      and the JobMonitor's start-grace is measured with time.monotonic().
      STILL OUTSTANDING, outside this repo: repair host time sync (WSL2 /
      Windows Time service). Anything else on this machine that trusts the wall
      clock — log timestamps, scheduled tasks, TLS validity windows — is still
      affected, and stats._duration_s can still record a skewed print duration
      because it differences two stored wall-clock timestamps.
- [ ] #37 553 on transfer — APP FIXED, PRINTER STILL NEEDS A CARD.
      Diagnosed 2026-08-07 by a read-only FTPS probe of Steve (H2S, 10.0.3.90):
      login/TLS/data channel all fine, but the FTP root lists as a link-count-2
      directory holding only `.` and `..` — no cache/model/timelapse, the folders
      the firmware keeps on a mounted card. Transfers to that printer worked for
      weeks before, so the microSD card has been removed or has failed.
      The app no longer just echoes `553 Could not create file.` — it probes the
      root and names the cause. STILL OUTSTANDING, outside this repo: put a
      working microSD card in Steve. Nothing will transfer or print until then.
