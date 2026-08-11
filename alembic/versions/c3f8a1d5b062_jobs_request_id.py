"""jobs.request_id — which request a queued print was approved for (#F29)

Approving recorded the decision only as prose on the request row, so nothing
tied the resulting queue items back to it. You could not tell which prints came
from which request, and deleting an approved request dropped the decision note
while its jobs stayed in the queue.

SET NULL rather than CASCADE: the print still happened, and its production still
counts, even once the paperwork behind it is gone. Same reasoning as
jobs.part_id.

Revision ID: c3f8a1d5b062
Revises: a4c81e7b02f9
Create Date: 2026-08-10 15:20:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c3f8a1d5b062'
down_revision: Union[str, None] = 'a4c81e7b02f9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('request_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_jobs_request_id'), ['request_id'],
                              unique=False)
        batch_op.create_foreign_key('fk_jobs_request_id', 'part_requests',
                                    ['request_id'], ['id'], ondelete='SET NULL')


def downgrade() -> None:
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.drop_constraint('fk_jobs_request_id', type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_jobs_request_id'))
        batch_op.drop_column('request_id')
