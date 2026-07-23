"""add role / email / oauth_sub to users (roles + Microsoft login, #12)

Revision ID: c2a4b8d0e6f1
Revises: b1f3a7c9d2e4
Create Date: 2026-07-23 00:10:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c2a4b8d0e6f1'
down_revision: Union[str, None] = 'b1f3a7c9d2e4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.add_column(sa.Column('role', sa.String(length=20),
                            nullable=False, server_default='requester'))
        batch_op.add_column(sa.Column('email', sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column('oauth_sub', sa.String(length=128),
                            nullable=True))
        batch_op.alter_column('password_hash', existing_type=sa.String(length=255),
                              nullable=False, server_default='')
        batch_op.create_index(batch_op.f('ix_users_role'), ['role'], unique=False)
        batch_op.create_index(batch_op.f('ix_users_email'), ['email'], unique=False)
        batch_op.create_index(batch_op.f('ix_users_oauth_sub'), ['oauth_sub'],
                              unique=False)
    # Every user that existed before roles landed was effectively an admin.
    op.execute("UPDATE users SET role = 'admin' WHERE is_admin = 1")


def downgrade() -> None:
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_users_oauth_sub'))
        batch_op.drop_index(batch_op.f('ix_users_email'))
        batch_op.drop_index(batch_op.f('ix_users_role'))
        batch_op.drop_column('oauth_sub')
        batch_op.drop_column('email')
        batch_op.drop_column('role')
