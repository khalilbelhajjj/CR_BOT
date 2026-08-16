"""Declarative base and shared column conventions.

Conventions applied to every table:

* **UUIDv7 primary keys** - time-ordered, so inserts append to the right edge
  of the index instead of scattering through it (see ``cros.core.ids``).
* **``timestamptz`` everywhere** - a naive timestamp in a system that decides
  whether a submission met a deadline is a bug with a price tag.
* **States as ``VARCHAR`` + ``CHECK``**, never a native Postgres ``ENUM``.
  Altering a native enum cannot run inside a transaction, which turns adding
  one state into a migration that can leave the schema half-applied.
* **Explicit constraint naming** - Alembic autogenerate cannot drop a
  constraint it cannot name, so unnamed constraints become permanent.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import ClassVar

from sqlalchemy import CheckConstraint, DateTime, MetaData, func, text
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from cros.core.ids import uuid7

#: Naming convention so that every constraint and index has a deterministic,
#: migration-stable name.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_N_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

metadata_obj = MetaData(naming_convention=NAMING_CONVENTION)


class Base(DeclarativeBase):
    """Declarative base for every CROS table.

    JSONB columns declare their type explicitly at the ``mapped_column`` rather
    than through ``type_annotation_map``: a payload column that silently became
    ``JSON`` instead of ``JSONB`` would lose indexing and containment operators
    without any visible error.

    ``datetime`` *is* mapped here, and deliberately so. SQLAlchemy's default
    maps it to ``TIMESTAMP WITHOUT TIME ZONE``; a single column that quietly
    lost its offset would put deadline and payout-window comparisons off by
    whatever the server's local zone happens to be. Mapping it once centrally
    means no column can opt out by omission.
    """

    metadata = metadata_obj

    type_annotation_map: ClassVar[dict[object, object]] = {datetime: DateTime(timezone=True)}


def pk_column() -> Mapped[uuid.UUID]:
    """UUIDv7 primary key, generated application-side.

    Generated in Python rather than by the database so that a caller holds the
    id before the INSERT and can reference it in logs and audit events even if
    the transaction later rolls back.
    """
    return mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        default=uuid7,
    )


def created_at_column() -> Mapped[datetime]:
    return mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
    )


def updated_at_column() -> Mapped[datetime]:
    return mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


def timestamp_column(*, nullable: bool = True, index: bool = False) -> Mapped[datetime | None]:
    return mapped_column(DateTime(timezone=True), nullable=nullable, index=index)


def enum_check(column: str, enum_cls: type[StrEnum], *, name: str | None = None) -> CheckConstraint:
    """Build a ``CHECK col IN (...)`` constraint from a StrEnum.

    Keeps the database's notion of valid states derived from the same source of
    truth the domain uses, so the two cannot drift apart unnoticed.
    """
    values = ", ".join(f"'{member.value}'" for member in enum_cls)
    return CheckConstraint(
        text(f"{column} IN ({values})"),
        name=name or f"{column}_valid",
    )
