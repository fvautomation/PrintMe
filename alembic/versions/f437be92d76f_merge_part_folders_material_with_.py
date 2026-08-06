"""merge part folders/material with printer-restrict and user roles

Two branches added migrations off a7e2c4b91d38 in parallel: part folders +
jobs.material here, and the printer_id RESTRICT / users role work there. They
touch disjoint tables, so the order between them doesn't matter — but a merge
point rather than re-parenting one chain onto the other is what makes a database
that already ran *either* chain converge on the next `upgrade head`. Re-parenting
would have made the re-parented chain's ancestors look already-applied and
silently skip them. No schema change of its own.

Revision ID: f437be92d76f
Revises: b8f3d1a05c47, c8f2a5b7d941
Create Date: 2026-08-06 09:14:52.121877
"""
from typing import Sequence, Union

revision: str = 'f437be92d76f'
down_revision: Union[str, None] = ('b8f3d1a05c47', 'c8f2a5b7d941')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
