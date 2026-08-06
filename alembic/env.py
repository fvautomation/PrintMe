"""Alembic environment. Uses the app's Settings for the URL and the shared
Base metadata (with all feature models imported) as the autogenerate target."""
from __future__ import annotations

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

# Only apply alembic.ini's logging config when alembic is driven from the CLI.
# Run in-process from the app's lifespan (core.database.run_migrations, which
# sets configure_logger=False), this call used to silence the whole app:
# logging.config.fileConfig defaults to disable_existing_loggers=True, so every
# logger created at import time — main, auth.service, printers.manager,
# jobs.monitor — was disabled the moment migrations ran on boot. The app kept
# working and stopped saying anything, including the one-time generated admin
# password and every subsequent warning.
if (config.config_file_name is not None
        and config.attributes.get("configure_logger", True)):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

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
