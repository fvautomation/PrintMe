"""Alembic environment. Uses the app's Settings for the URL and the shared
Base metadata (with all feature models imported) as the autogenerate target."""
from __future__ import annotations

import logging
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from core.config import settings
from core.database import Base

# Import all model modules so their tables register on Base.metadata.
# Add new feature model imports here as they land.
import auth.models  # noqa: F401,E402
import printers.models  # noqa: F401,E402
import files.models  # noqa: F401,E402
import jobs.models  # noqa: F401,E402
import queue_requests.models  # noqa: F401,E402

config = context.config
config.set_main_option("sqlalchemy.url", settings.db_url)

# Only let alembic.ini own logging when alembic owns the process (the CLI). Run
# in-process from `core.database.run_migrations` (step 3 of lifespan) the app has
# already called configure_logging(), and fileConfig() would tear that down: it
# replaces the root handlers with alembic.ini's WARNING-level stderr handler and,
# worse, defaults to disable_existing_loggers=True, which switches off every
# logger object created during import — main, printers.*, jobs.*, camera.*.
# The app then ran completely silently from boot onward: the container log stopped
# dead at "Running database migrations", which is why the MQTT connect/disconnect
# cycle in #29 left no trace anywhere to diagnose it from.
# An already-configured root logger is the signal that we are the embedded case.
if config.config_file_name is not None and not logging.getLogger().handlers:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=settings.db_url,
        target_metadata=target_metadata,
        literal_binds=True,
        render_as_batch=True,  # SQLite-friendly ALTERs
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
