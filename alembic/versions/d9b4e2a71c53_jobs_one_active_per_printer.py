"""jobs: at most one active job per printer (#55)

A printer prints one thing at a time. Nothing enforced that: `start_job` read
`active_job_for_printer` and only wrote STARTING several steps later, so two
starts issued at once — a double-clicked button, a retried POST, two people on
two tabs — both read a free printer, both uploaded, and both sent start_print.
The machine ended up with two non-terminal rows against it; the JobMonitor
closed out whichever one it associated with the telemetry and the other sat in
PRINTING forever, or was credited with production that belonged to the first.

The compare-and-set in jobs.service._transition fixes one *job* being started
twice. Only a constraint over the *printer* fixes two different jobs being
started on one machine, because there both starters were legitimately told the
printer was free by a read that was true when it ran.

Partial, so the thousands of terminal history rows a printer accumulates are
exempt — SQLite has supported partial indexes since 3.8. printer_id NULL is
exempt too, by SQLite's rule that NULLs are distinct in a unique index: NULL
here means the general backlog (never active) or a history row whose printer was
deleted (always terminal).

Pre-existing duplicates
-----------------------
The index cannot be created while the rows the bug produced are still there, and
a migration that fails at boot means the app does not start. So any printer
holding more than one active row is resolved first: the newest survives (it is
the one the monitor is tracking) and the older ones are closed out FAILED with
error_code 'superseded'.

FAILED, not SUCCESS: a stranded duplicate is by construction the loser of a race
that nothing observed, so there is no evidence its objects were produced, and
FAILED credits no parts. Its ended_at is set to its own start, not to now, so it
records as a zero-length print rather than one that apparently ran for however
many days it sat there. Any row this gets wrong is fixable from the log-book
editor (#39), which is the point of that editor existing.

Revision ID: d9b4e2a71c53
Revises: c3f8a1d5b062
Create Date: 2026-08-11 10:40:00.000000
"""
import logging
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd9b4e2a71c53'
down_revision: Union[str, None] = 'c3f8a1d5b062'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger("alembic.runtime.migration")

INDEX_NAME = 'uq_jobs_one_active_per_printer'
# Mirrors jobs.models.ACTIVE_STATES. Spelled out rather than imported: a
# migration has to keep describing the schema as it was on the day it ran, even
# if the constant is renamed or extended later.
ACTIVE_WHERE = "status IN ('starting', 'printing')"


def upgrade() -> None:
    conn = op.get_bind()

    # Keep the highest id per printer. Rows are created in start order, so the
    # newest is the last start command the machine was given and therefore the
    # one whose telemetry it is reporting now. Between two rows for the same
    # physical print the choice is close to arbitrary, which is why the ones
    # this closes are marked with a reason rather than quietly deleted.
    stranded = conn.execute(sa.text(f"""
        SELECT id FROM jobs
         WHERE {ACTIVE_WHERE}
           AND printer_id IS NOT NULL
           AND id NOT IN (SELECT MAX(id) FROM jobs
                           WHERE {ACTIVE_WHERE} AND printer_id IS NOT NULL
                           GROUP BY printer_id)
    """)).scalars().all()
    if stranded:
        conn.execute(
            sa.text("""
                UPDATE jobs
                   SET status = 'failed',
                       error_code = 'superseded',
                       quantity = 0,
                       ended_at = COALESCE(started_at, created_at)
                 WHERE id IN :ids
            """).bindparams(sa.bindparam("ids", expanding=True)),
            {"ids": stranded},
        )
        logger.warning(
            "one-active-per-printer: closed %s stranded job row(s) as failed "
            "(error 'superseded'): %s", len(stranded),
            ", ".join(str(i) for i in stranded))

    op.create_index(INDEX_NAME, 'jobs', ['printer_id'], unique=True,
                    sqlite_where=sa.text(ACTIVE_WHERE))


def downgrade() -> None:
    # Only the index comes back off. The rows closed out above are not
    # resurrected: nothing recorded what they were before, and re-opening a
    # print that ended days ago would put a job back on a printer that is not
    # running it.
    op.drop_index(INDEX_NAME, table_name='jobs')
