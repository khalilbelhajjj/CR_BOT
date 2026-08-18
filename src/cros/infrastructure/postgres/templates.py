"""Storage for render templates (SPEC 24).

A template is versioned and never edited. ``uq_templates_name_version`` makes
that structural: changing a template means adding version N+1 beside version N,
and the old one stays because clips point at it. A published clip whose template
could be edited afterwards would be a clip nobody can reproduce - the same rule
that makes moments append-only and campaign scores append-only.

**The spec is validated on the way in and on the way out.** ``templates.spec``
is JSONB, so anything at all can end up in the column - a hand-edited row, a
value written by an older version of this code. :meth:`TemplateStore.spec_of`
parses it through :class:`~cros.core.render.models.TemplateSpec` every time
rather than trusting what was stored, because the failure it prevents is a
watermark the brief required silently not being in the output.

Nothing here commits. The caller's ``session_scope`` owns the transaction.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cros.core.domain.enums import ContentType
from cros.core.errors import ConfigurationError, CrosError
from cros.core.render.models import TemplateSpec
from cros.infrastructure.postgres.models import Template


class TemplateStore:
    def create(
        self,
        session: Session,
        *,
        name: str,
        spec: TemplateSpec,
        version: int | None = None,
    ) -> Template:
        """Add a template, or a new version of one. Does not commit.

        ``version`` defaults to one past the highest that exists under this
        name, which is what "edit the template" actually means here.
        """
        resolved = version if version is not None else self.next_version(session, name)
        row = Template(
            name=name,
            version=resolved,
            content_type=spec.content_type.value,
            # ``mode="json"`` so the Decimals become strings rather than floats:
            # a font ratio that round-trips through binary is a different
            # template from the one that was written down.
            spec=spec.model_dump(mode="json"),
            is_active=True,
        )
        session.add(row)
        session.flush()
        return row

    def next_version(self, session: Session, name: str) -> int:
        highest = session.execute(
            select(func.max(Template.version)).where(Template.name == name)
        ).scalar_one_or_none()
        return 1 if highest is None else int(highest) + 1

    def get(self, session: Session, template_id: uuid.UUID) -> Template:
        row = session.get(Template, template_id)
        if row is None:
            raise CrosError(
                "template not found", entity_type="template", entity_id=str(template_id)
            )
        return row

    def by_name(self, session: Session, name: str, *, version: int | None = None) -> Template:
        """One template by name, latest active version unless one is named.

        Refuses rather than returning ``None``: every caller is about to render
        with it, and "no template" is not a clip anybody can make.
        """
        statement = select(Template).where(Template.name == name)
        if version is not None:
            statement = statement.where(Template.version == version)
        else:
            statement = statement.where(Template.is_active.is_(True))
        row = (
            session.execute(statement.order_by(Template.version.desc()).limit(1))
            .scalars()
            .first()
        )
        if row is None:
            raise CrosError(
                "no such template",
                name=name,
                version=version,
                remediation="python -m cros.cli.clips --templates lists what exists",
            )
        return row

    def for_content_type(
        self, session: Session, content_type: ContentType, *, active_only: bool = True
    ) -> list[Template]:
        statement = select(Template).where(Template.content_type == content_type.value)
        if active_only:
            statement = statement.where(Template.is_active.is_(True))
        return list(
            session.execute(statement.order_by(Template.name, Template.version.desc()))
            .scalars()
            .all()
        )

    def all(self, session: Session, *, active_only: bool = False) -> list[Template]:
        statement = select(Template)
        if active_only:
            statement = statement.where(Template.is_active.is_(True))
        return list(
            session.execute(statement.order_by(Template.name, Template.version.desc()))
            .scalars()
            .all()
        )

    def deactivate(self, session: Session, row: Template) -> Template:
        """Stop offering a template without deleting it.

        Deleting would orphan every clip made from it. ``is_active`` is the only
        mutable field on this table for that reason.
        """
        row.is_active = False
        return row

    @staticmethod
    def spec_of(row: Template) -> TemplateSpec:
        """The stored JSON as a validated spec, or a refusal.

        Validated on read, not only on write: the column is JSONB and the row
        may have been written by hand or by an older schema. A template that no
        longer validates is a configuration error rather than a render that
        quietly omits whatever the unreadable part described.
        """
        document: dict[str, Any] = dict(row.spec or {})
        try:
            return TemplateSpec(**document)
        except (ValueError, TypeError) as exc:
            raise ConfigurationError(
                "The stored template no longer validates",
                template=f"{row.name} v{row.version}",
                template_id=str(row.id),
                detail=str(exc),
            ) from exc


template_store = TemplateStore()
