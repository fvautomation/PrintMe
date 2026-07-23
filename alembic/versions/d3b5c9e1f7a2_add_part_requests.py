"""add part_requests table (queue/part requests, #12)

Revision ID: d3b5c9e1f7a2
Revises: c2a4b8d0e6f1
Create Date: 2026-07-23 00:20:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd3b5c9e1f7a2'
down_revision: Union[str, None] = 'c2a4b8d0e6f1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'part_requests',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('requester_id', sa.Integer(), nullable=True),
        sa.Column('part_id', sa.Integer(), nullable=True),
        sa.Column('part_text', sa.String(length=200), nullable=True),
        sa.Column('quantity', sa.Integer(), nullable=False),
        sa.Column('note', sa.Text(), nullable=True),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('decision_note', sa.Text(), nullable=True),
        sa.Column('decided_by_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(),
                  server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('decided_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['requester_id'], ['users.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['part_id'], ['parts.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['decided_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('part_requests', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_part_requests_requester_id'),
                              ['requester_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_part_requests_status'),
                              ['status'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('part_requests', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_part_requests_status'))
        batch_op.drop_index(batch_op.f('ix_part_requests_requester_id'))
    op.drop_table('part_requests')
