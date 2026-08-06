<!-- next: 34 -->
<!-- Intake only. New item = use the number above, then bump it. Planning/triage lives in todos_log.md. -->
<!-- remove from todos once triaged -->

- [ ] #33 Uploads and "Log past print" reported broken on the production
      instance (reported 2026-08-06) — CAUSE STILL UNKNOWN. The /logs page
      shipped to make this diagnosable without host access; the diagnosis
      itself is still to do. First thing to read on that page is *Health
      checks*: if the schema revision is BEHIND, or `jobs.material` /
      `part_folders` show under missing columns, that is the answer — those
      two features are exactly the ones the b7d1e4f60a3c/c8f2a5b7d941 →
      f437be92d76f migrations added, and an un-migrated database breaks both
      while leaving every older page working. If the schema is up to date,
      the stored errors and the browser reports say what actually failed.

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
