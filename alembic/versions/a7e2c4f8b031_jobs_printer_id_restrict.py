"""jobs.printer_id: ON DELETE CASCADE -> RESTRICT (stop losing print history)

Deleting a printer used to cascade-delete every job row that referenced it,
silently wiping that printer's production history — and with it the
parts-produced totals, which `stats/service.py` derives live from the jobs
table precisely so they can't drift.

Jobs are the durable audit log, so printers now follow the same contract files
already had (#17): `printers.service.delete` blocks on an ACTIVE job, drops
still-QUEUED jobs (pending intent), and clears printer_id on terminal jobs to
keep the history row. With every reference cleared up front, RESTRICT never
fires in normal operation; it's the safety net that makes a forgotten
reference error loudly instead of silently destroying data.

SQLite can't ALTER a foreign key, so the table is rebuilt via batch_alter_table
with an explicit `copy_from` schema.

Revision ID: a7e2c4f8b031
Revises: a7e2c4b91d38
Create Date: 2026-07-24 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a7e2c4f8b031'
down_revision: Union[str, None] = 'a7e2c4b91d38'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _jobs_table_without_printer_fk() -> sa.Table:
    """The jobs schema at this revision, minus the printer_id foreign key.

    batch_alter_table rebuilds the table from `copy_from` rather than by
    reflection, so whatever is omitted here is dropped. The existing
    printer_id FK is unnamed and therefore can't be targeted by
    drop_constraint — leaving it out is how it gets replaced. Each of
    upgrade/downgrade then adds the FK back with the ondelete it wants.

    Columns added on the *sibling* branch (part folders / jobs.material) are
    appended by introspection rather than hardcoded, because whether they exist
    yet depends on which order the two branches linearize in — and that differs
    between a fresh database and one already at b8f3d1a05c47:

      fresh:      … -> c8f2a5b7d941 (adds material) -> HERE -> b8f3d1a05c47
      deployed:   … -> HERE -> b8f3d1a05c47 -> c8f2a5b7d941 (adds material)

    On the fresh path a hardcoded list silently dropped `material` again, three
    revisions after it was added, and the only symptom was a column missing at
    runtime — the test suite builds its schema with create_all() and never saw
    it. Ask the database what is actually there.
    """
    extra = []
    bind = op.get_bind()
    present = {c["name"] for c in sa.inspect(bind).get_columns("jobs")}
    if "material" in present:            # c8f2a5b7d941, #31
        extra.append(sa.Column("material", sa.String(length=40), nullable=True))

    return sa.Table(
        'jobs',
        sa.MetaData(),
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('printer_id', sa.Integer(), nullable=True),
        sa.Column('file_id', sa.Integer(), nullable=True),
        sa.Column('part_id', sa.Integer(), nullable=True),
        sa.Column('plate', sa.Integer(), nullable=False),
        sa.Column('quantity', sa.Integer(), nullable=False),
        sa.Column('use_ams', sa.Boolean(), nullable=False),
        sa.Column('remote_name', sa.String(length=255), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('seen_running', sa.Boolean(), nullable=False),
        sa.Column('error_code', sa.String(length=40), nullable=True),
        sa.Column('note', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(),
                  server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('started_at', sa.DateTime(), nullable=True),
        sa.Column('ended_at', sa.DateTime(), nullable=True),
        # Added by a7e2c4b91d38, which now runs before this revision. They MUST
        # be declared here: batch_alter_table rebuilds the table from this
        # definition, so any column omitted is silently dropped.
        sa.Column('source', sa.String(length=16), nullable=False,
                  server_default='queue'),
        sa.Column('filament_g', sa.Float(), nullable=True),
        *extra,
        sa.ForeignKeyConstraint(['file_id'], ['print_files.id'],
                                ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['part_id'], ['parts.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        # Indexes are dropped by the rebuild too unless declared. Omitting them
        # left the append-only audit table with zero indexes and made
        # `alembic downgrade base` fail on a missing index.
        sa.Index('ix_jobs_part_id', 'part_id'),
        sa.Index('ix_jobs_printer_id', 'printer_id'),
        sa.Index('ix_jobs_status', 'status'),
        sa.Index('ix_jobs_source', 'source'),
    )


def _set_printer_fk(ondelete: str) -> None:
    with op.batch_alter_table(
        'jobs', schema=None, copy_from=_jobs_table_without_printer_fk()
    ) as batch_op:
        batch_op.create_foreign_key('fk_jobs_printer_id', 'printers',
                                    ['printer_id'], ['id'], ondelete=ondelete)


def upgrade() -> None:
    _set_printer_fk('RESTRICT')


def downgrade() -> None:
    # Restoring CASCADE re-arms the silent-history-deletion behaviour; the
    # detached rows this migration preserved keep printer_id NULL either way.
    _set_printer_fk('CASCADE')
