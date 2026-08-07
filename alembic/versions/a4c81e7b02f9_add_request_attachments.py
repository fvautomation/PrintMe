"""add request_attachments table (STEP/STL/3mf uploads on a part request)

Revision ID: a4c81e7b02f9
Revises: e1a9c7f4b820
Create Date: 2026-08-07 13:30:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a4c81e7b02f9'
down_revision: Union[str, None] = 'e1a9c7f4b820'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Separate from print_files on purpose: these are un-sliced design files a
    # requester attached, not printable revisions. See queue_requests/models.py.
    op.create_table(
        'request_attachments',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('request_id', sa.Integer(), nullable=False),
        sa.Column('original_filename', sa.String(length=255), nullable=False),
        sa.Column('stored_name', sa.String(length=255), nullable=False),
        sa.Column('sha256', sa.String(length=64), nullable=False),
        sa.Column('size_bytes', sa.Integer(), nullable=False),
        sa.Column('uploaded_at', sa.DateTime(),
                  server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        # CASCADE: an attachment has no meaning without its request, and the
        # ORM relationship deletes the rows anyway — this keeps a direct SQL
        # delete from leaving them behind.
        sa.ForeignKeyConstraint(['request_id'], ['part_requests.id'],
                                ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('stored_name'),
    )
    with op.batch_alter_table('request_attachments', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_request_attachments_request_id'),
                              ['request_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_request_attachments_sha256'),
                              ['sha256'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('request_attachments', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_request_attachments_sha256'))
        batch_op.drop_index(batch_op.f('ix_request_attachments_request_id'))
    op.drop_table('request_attachments')
