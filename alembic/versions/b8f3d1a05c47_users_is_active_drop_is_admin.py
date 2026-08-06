"""users: add is_active, drop the duplicated is_admin column

`is_admin` duplicated `role` and the two could disagree; it becomes a derived
read-only property on the model (auth/models.py). `is_active` lets an admin
disable an account without deleting it — AuthMiddleware treats a disabled
account as unauthenticated.

Revision ID: b8f3d1a05c47
Revises: a7e2c4f8b031
Create Date: 2026-07-24 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b8f3d1a05c47'
down_revision: Union[str, None] = 'a7e2c4f8b031'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.add_column(sa.Column('is_active', sa.Boolean(),
                                      nullable=False, server_default='1'))
    # Defensive no-op on a healthy DB (c2a4b8d0e6f1 already did this), but
    # repairs any row where the two sources of truth had drifted before the
    # column goes away for good.
    op.execute("UPDATE users SET role = 'admin' WHERE is_admin = 1 AND role != 'admin'")
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_column('is_admin')


def downgrade() -> None:
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.add_column(sa.Column('is_admin', sa.Boolean(),
                                      nullable=False, server_default='0'))
    op.execute("UPDATE users SET is_admin = 1 WHERE role = 'admin'")
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_column('is_active')
