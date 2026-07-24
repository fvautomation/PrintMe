"""make jobs.file_id nullable (allow deleting files)

Jobs are the durable audit log for stats, so deleting a file must keep its
terminal (success/failed/cancelled) job rows — part_id + quantity are already
denormalized onto the job, so stats survive. Those jobs' file_id is set NULL
when the file is deleted (files/service.delete_file). Previously file_id was
NOT NULL, so any file that had ever been queued could not be deleted (#17).

The FK keeps ondelete=RESTRICT as a safety net: delete_file clears all
references first, so nothing is orphaned, and a forgotten reference errors
loudly instead of silently dangling.

Revision ID: f4c6da2b8e91
Revises: d3b5c9e1f7a2
Create Date: 2026-07-24 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f4c6da2b8e91'
down_revision: Union[str, None] = 'd3b5c9e1f7a2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.alter_column('file_id', existing_type=sa.Integer(),
                              nullable=True)


def downgrade() -> None:
    # Jobs whose file was deleted can't satisfy NOT NULL; drop them.
    op.execute("DELETE FROM jobs WHERE file_id IS NULL")
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.alter_column('file_id', existing_type=sa.Integer(),
                              nullable=False)
