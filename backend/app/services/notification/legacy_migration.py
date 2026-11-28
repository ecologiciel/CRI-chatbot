"""Stage identifiable legacy events for human review; never send notifications.

Old producers and consumers must be stopped before using this primitive.  A
database commit precedes a compare-and-pop acknowledgement, so a lost Redis
response can be retried without creating a second transition.
"""

from __future__ import annotations

import uuid

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.database import get_session_factory, set_tenant_search_path
from app.core.tenant import TenantContext
from app.core.tenant_lifecycle import lock_active_tenant
from app.models.audit import AuditLog
from app.models.dossier import Dossier, DossierHistory
from app.models.enums import DossierStatut, SyncStatus
from app.models.notification_transition import NotificationTransition
from app.models.sync import SyncLog
from app.services.notification.service import DossierChangeEvent

_ACK_HEAD = """
local head = redis.call('LINDEX', KEYS[1], 0)
if head and head == ARGV[1] then
  redis.call('LPOP', KEYS[1])
  return 1
end
return 0
"""


async def stage_legacy_head(tenant: TenantContext, redis) -> str:
    """Stage one exact legacy event as review, then acknowledge its exact head.

    Unknown or ambiguous entries remain in Redis; callers must not skip them.
    """
    queue = f"{tenant.slug}:notification:dossier_changes"
    raw = await redis.lindex(queue, 0)
    if raw is None:
        return "empty"
    if len(raw) > 65536:
        return "unmatched"
    try:
        event = DossierChangeEvent.model_validate_json(raw)
        dossier_id = uuid.UUID(event.dossier_id)
        sync_id = uuid.UUID(event.sync_log_id or "")
        statuses = {status.value for status in DossierStatut}
        if (
            event.old_statut not in statuses
            or event.new_statut not in statuses
            or event.old_statut == event.new_statut
        ):
            return "unmatched"
    except (ValidationError, ValueError, TypeError):
        return "unmatched"

    async with get_session_factory()() as session:
        await lock_active_tenant(session, tenant)
        session.sync_session.info["tenant_schema"] = tenant.db_schema
        await set_tenant_search_path(session, tenant.db_schema)
        matches = (
            (
                await session.execute(
                    select(DossierHistory.id)
                    .join(Dossier, Dossier.id == DossierHistory.dossier_id)
                    .join(SyncLog, SyncLog.id == DossierHistory.sync_log_id)
                    .where(
                        DossierHistory.dossier_id == dossier_id,
                        DossierHistory.sync_log_id == sync_id,
                        DossierHistory.field_changed == "statut",
                        DossierHistory.old_value == event.old_statut,
                        DossierHistory.new_value == event.new_statut,
                        Dossier.numero == event.numero,
                        SyncLog.status == SyncStatus.completed,
                    )
                    .limit(2)
                )
            )
            .scalars()
            .all()
        )
        if len(matches) != 1:
            return "unmatched"
        history_id = matches[0]
        ident = uuid.uuid4()
        inserted = await session.scalar(
            insert(NotificationTransition)
            .values(
                id=ident,
                tenant_id=tenant.id,
                history_id=history_id,
                dossier_id=dossier_id,
                sync_log_id=sync_id,
                old_status=event.old_statut,
                new_status=event.new_statut,
                state="review",
                reason_code="legacy_delivery_unknown",
            )
            .on_conflict_do_nothing(index_elements=["tenant_id", "history_id"])
            .returning(NotificationTransition.id)
        )
        if inserted is None:
            existing = await session.scalar(
                select(NotificationTransition)
                .where(
                    NotificationTransition.tenant_id == tenant.id,
                    NotificationTransition.history_id == history_id,
                )
                .with_for_update()
            )
            if (
                existing is None
                or existing.state != "review"
                or existing.reason_code != "legacy_delivery_unknown"
                or existing.dossier_id != dossier_id
                or existing.sync_log_id != sync_id
                or existing.old_status != event.old_statut
                or existing.new_status != event.new_statut
            ):
                return "conflict"
        else:
            session.add(
                AuditLog(
                    tenant_slug=tenant.slug,
                    user_type="system",
                    action="legacy_notif_stage",
                    resource_type="notification_transition",
                    resource_id=str(ident),
                    details={"reason": "legacy_delivery_unknown"},
                )
            )
        await session.commit()
    acknowledged = await redis.eval(_ACK_HEAD, 1, queue, raw)
    return "staged" if acknowledged == 1 else "head_changed"
