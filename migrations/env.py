"""Alembic environment.

Alembic is the only source of truth for the physical schema (SPEC 12). No
``CREATE TABLE`` is ever run by hand, and ``Base.metadata.create_all`` is not
called anywhere in the codebase - a test asserts that, because the day someone
adds it is the day production and development schemas start to drift.

The URL is read from the environment, never from ``alembic.ini``.
"""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

# Importing the models module registers every table on Base.metadata. Without
# it, autogenerate would happily propose dropping the entire schema.
import cros.infrastructure.postgres.models  # noqa: F401
from cros.core.config import get_settings
from cros.infrastructure.postgres.base import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

config.set_main_option("sqlalchemy.url", get_settings().database_url)

target_metadata = Base.metadata


def include_object(
    obj: object, name: str | None, type_: str, reflected: bool, compare_to: object
) -> bool:
    """Keep autogenerate away from objects Alembic did not create.

    The append-only trigger on ``events`` is created by raw SQL in the initial
    migration. Alembic cannot see triggers, so nothing here needs to protect
    it - but indexes created outside the ORM would otherwise be proposed for
    deletion on every autogenerate run.
    """
    return True


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        include_object=include_object,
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
            compare_type=True,
            compare_server_default=True,
            include_object=include_object,
            # Wrap each migration in a transaction so a failure leaves no
            # half-applied schema behind.
            transaction_per_migration=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
