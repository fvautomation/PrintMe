"""add part_folders table and parts.folder_id

Revision ID: b7d1e4f60a3c
Revises: a7e2c4b91d38
Create Date: 2026-08-06 09:10:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b7d1e4f60a3c'
down_revision: Union[str, None] = 'a7e2c4b91d38'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'part_folders',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=120), nullable=False),
        sa.Column('parent_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(),
                  server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['parent_id'], ['part_folders.id'],
                                ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('part_folders', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_part_folders_parent_id'),
                              ['parent_id'], unique=False)

    # Sibling-name uniqueness is enforced in files.service, not here: SQLite
    # treats NULLs as distinct, so a UNIQUE(parent_id, name) would silently not
    # apply to root folders — the half that works would be worse than neither.
    with op.batch_alter_table('parts', schema=None) as batch_op:
        batch_op.add_column(sa.Column('folder_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_parts_folder_id'),
                              ['folder_id'], unique=False)
        batch_op.create_foreign_key('fk_parts_folder_id', 'part_folders',
                                    ['folder_id'], ['id'], ondelete='SET NULL')


def downgrade() -> None:
    with op.batch_alter_table('parts', schema=None) as batch_op:
        batch_op.drop_constraint('fk_parts_folder_id', type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_parts_folder_id'))
        batch_op.drop_column('folder_id')
    with op.batch_alter_table('part_folders', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_part_folders_parent_id'))
    op.drop_table('part_folders')
