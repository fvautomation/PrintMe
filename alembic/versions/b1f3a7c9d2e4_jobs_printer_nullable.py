"""make jobs.printer_id nullable (global backlog / general queue)

A job with printer_id = NULL sits in the general backlog (unassigned) until it's
assigned to a specific printer's queue. See jobs/service.py (#13).

Revision ID: b1f3a7c9d2e4
Revises: fa258d5d5537
Create Date: 2026-07-23 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b1f3a7c9d2e4'
down_revision: Union[str, None] = 'fa258d5d5537'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.alter_column('printer_id', existing_type=sa.Integer(),
                              nullable=True)


def downgrade() -> None:
    # Unassigned (backlog) jobs can't satisfy a NOT NULL constraint; drop them.
    op.execute("DELETE FROM jobs WHERE printer_id IS NULL")
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.alter_column('printer_id', existing_type=sa.Integer(),
                              nullable=False)
