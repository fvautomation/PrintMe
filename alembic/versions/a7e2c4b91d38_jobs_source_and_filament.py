"""log externally-started prints: jobs.source + jobs.filament_g (#22)

Until now the jobs table only held prints PrintMe itself started. A print
launched from Bambu Studio / Handy / the printer's touchscreen was invisible to
the log book and to stats, even though the MQTT telemetry for it was already
streaming in. The JobMonitor now adopts those prints as jobs, so:

  * `source` — 'queue' (we started it from a queue) or 'external' (adopted from
    printer telemetry). NOT NULL with a 'queue' default so every existing row is
    correctly backfilled as a PrintMe-started print.
  * `filament_g` — nullable per-job filament override. NULL means "derive it
    from the linked file" (the existing behaviour, unchanged). It is set when a
    user types in the grams for an external print we couldn't match to a file,
    since Bambu's LAN MQTT never reports grams consumed.

Revision ID: a7e2c4b91d38
Revises: f4c6da2b8e91
Create Date: 2026-07-27 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a7e2c4b91d38'
down_revision: Union[str, None] = 'f4c6da2b8e91'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('source', sa.String(length=16),
                                      nullable=False, server_default='queue'))
        batch_op.add_column(sa.Column('filament_g', sa.Float(), nullable=True))
        batch_op.create_index('ix_jobs_source', ['source'], unique=False)


def downgrade() -> None:
    # Externally-adopted prints have no meaning without the source flag — they
    # would silently masquerade as queue jobs. Drop them with the column.
    op.execute("DELETE FROM jobs WHERE source = 'external'")
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.drop_index('ix_jobs_source')
        batch_op.drop_column('filament_g')
        batch_op.drop_column('source')
