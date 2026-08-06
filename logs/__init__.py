"""In-app error log and diagnostics (the /logs page).

The deployment this app runs on is a server nobody has a shell on: the pipeline
builds the image and `promote.py` recreates the container, so `docker logs
printme` — where every error used to go and stop — is unreachable to the people
who actually hit the bugs. A feature that fails silently there is undebuggable.

So the log comes to them instead. Three layers, deliberately independent, so a
failure in one still leaves evidence in another:

  * stdout            — unchanged, for whoever *does* have the host.
  * a rotating file   — <storage_dir>/logs/printme.log, INFO and up, full
                        detail. Survives restarts and is readable through the
                        page even when the DB is the thing that's broken.
  * the log_entries   — WARNING and up, structured, queryable, tagged with the
    table               request and user that produced it. This is what /logs
                        renders.
"""
