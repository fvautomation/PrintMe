<!-- next: 34 -->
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
