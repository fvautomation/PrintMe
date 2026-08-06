"""in-app error log: log_entries

The deployment host has no shell available to the people who use the app, so
`docker logs printme` — where every error went and stopped — is unreachable to
them. This table is the queryable copy that the /logs page renders: WARNING and
above, plus browser-reported errors, each row tagged with the request and user
that produced it and collapsed by fingerprint so one storm cannot bury three
other problems.

Deliberately bounded (LOG_RETENTION_DAYS / LOG_MAX_ROWS, enforced by
logs.service.prune): it shares the SQLite file with the fleet's real data.

Revision ID: e1a9c7f4b820
Revises: f437be92d76f
Create Date: 2026-08-06 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e1a9c7f4b820'
down_revision: Union[str, None] = 'f437be92d76f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'log_entries',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('last_seen', sa.DateTime(), nullable=False),
        sa.Column('count', sa.Integer(), server_default='1', nullable=False),
        sa.Column('level', sa.String(length=10), nullable=False),
        sa.Column('levelno', sa.Integer(), nullable=False),
        sa.Column('source', sa.String(length=10), server_default='server',
                  nullable=False),
        sa.Column('logger', sa.String(length=120), nullable=False),
        sa.Column('location', sa.String(length=200), nullable=True),
        sa.Column('message', sa.Text(), nullable=False),
        sa.Column('traceback', sa.Text(), nullable=True),
        sa.Column('method', sa.String(length=10), nullable=True),
        sa.Column('path', sa.String(length=300), nullable=True),
        sa.Column('username', sa.String(length=150), nullable=True),
        sa.Column('user_agent', sa.String(length=300), nullable=True),
        sa.Column('fingerprint', sa.String(length=40), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_log_entries_created_at', 'log_entries', ['created_at'])
    op.create_index('ix_log_entries_last_seen', 'log_entries', ['last_seen'])
    op.create_index('ix_log_entries_level', 'log_entries', ['level'])
    op.create_index('ix_log_entries_levelno', 'log_entries', ['levelno'])
    op.create_index('ix_log_entries_source', 'log_entries', ['source'])
    # The dedupe lookup on every stored record: fingerprint + a last_seen
    # window. Without it the writer table-scans once per warning.
    op.create_index('ix_log_entries_fingerprint', 'log_entries', ['fingerprint'])


def downgrade() -> None:
    op.drop_index('ix_log_entries_fingerprint', table_name='log_entries')
    op.drop_index('ix_log_entries_source', table_name='log_entries')
    op.drop_index('ix_log_entries_levelno', table_name='log_entries')
    op.drop_index('ix_log_entries_level', table_name='log_entries')
    op.drop_index('ix_log_entries_last_seen', table_name='log_entries')
    op.drop_index('ix_log_entries_created_at', table_name='log_entries')
    op.drop_table('log_entries')
