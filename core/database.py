"""SQLAlchemy engine, session factory, Base, and migration runner.

Per architecture.md:
- SQLite file, WAL journal mode enabled per-connection via a `connect` listener.
- foreign_keys=ON per connection.
- check_same_thread=False (many threads share the engine) with a busy timeout.
- Schema is managed ONLY through Alembic; never create_all() in production.
"""
from __future__ import annotations

import logging

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from core.config import settings

logger = logging.getLogger(__name__)

engine = create_engine(
    settings.db_url,
    connect_args={"check_same_thread": False, "timeout": 30},
    future=True,
)


@event.listens_for(engine, "connect")
def _set_sqlite_pragmas(dbapi_conn, _record):
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


class Base(DeclarativeBase):
    """Shared declarative base. All feature models inherit from this."""


def get_db():
    """FastAPI dependency: yields a session, rolls back on error, always closes."""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def run_migrations() -> None:
    """Run `alembic upgrade head` in-process (called from lifespan on boot)."""
    from alembic import command
    from alembic.config import Config

    settings.storage_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", settings.db_url)
    # Leave the app's logging alone — see the note in alembic/env.py. Without
    # this, alembic's fileConfig() disabled every logger that already existed,
    # and the app ran silently from boot onwards.
    cfg.attributes["configure_logger"] = False
    logger.info("Running database migrations (alembic upgrade head)...")
    command.upgrade(cfg, "head")
