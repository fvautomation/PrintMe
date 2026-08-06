"""hand-logged historical prints: jobs.material (#31)

Past prints — the ones run before PrintMe existed, or on a machine it wasn't
watching — are now typed into the log book as ordinary job rows with
`source='manual'`. `source` already exists (a7e2c4b91d38) and takes the new
value with no schema change; what was missing is the filament *type*.

For a queue print the material is read out of the linked .gcode.3mf. A
back-filled print usually has no file to read (the part's 3mf was never
uploaded, or the revision that ran is long gone), so `material` carries the
type the user entered. NULL keeps the existing behaviour: derive it from the
part's files.

Revision ID: c8f2a5b7d941
Revises: b7d1e4f60a3c
Create Date: 2026-08-06 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c8f2a5b7d941'
down_revision: Union[str, None] = 'b7d1e4f60a3c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('material', sa.String(length=40),
                                      nullable=True))


def downgrade() -> None:
    # A hand-logged print keeps its parts/time/filament without the material —
    # unlike source='external' rows, there's nothing here that stops making
    # sense, so the history survives the downgrade.
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.drop_column('material')
