"""Conservative status transition identification for dossier notifications."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.dossier import DossierHistory


class StatusTransitionAmbiguousError(ValueError):
    """A current status cannot be safely matched to its history."""


async def current_status_transition(
    session: AsyncSession, dossier_id: uuid.UUID, current_status: str
) -> uuid.UUID | None:
    """Return latest recorded transition; callers must hold the dossier lock.

    An unrecorded initial status has a null version. Conflicting or tied
    history is rejected rather than selecting an arbitrary transition.
    """
    rows = (
        await session.execute(
            select(DossierHistory.id, DossierHistory.new_value, DossierHistory.changed_at)
            .where(
                DossierHistory.dossier_id == dossier_id, DossierHistory.field_changed == "statut"
            )
            .order_by(DossierHistory.changed_at.desc())
            .limit(2)
        )
    ).all()
    if not rows:
        return None
    if rows[0].new_value != current_status or (
        len(rows) > 1 and rows[0].changed_at == rows[1].changed_at
    ):
        raise StatusTransitionAmbiguousError("Historique du statut incohérent")
    return rows[0].id
