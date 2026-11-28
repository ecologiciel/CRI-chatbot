"""Stage identifiable legacy events for human review; never send notifications.

Old producers and consumers must be stopped before using this primitive.  A
database commit precedes a compare-and-pop acknowledgement, so a lost Redis
response can be retried without creating a second transition.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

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
_READ_HEAD = """
local head = redis.call('LINDEX', KEYS[1], 0)
if not head then return {0} end
if string.len(head) > 65536 then return {2} end
return {1, head}
"""


async def _read_bounded_head(redis, queue: str) -> tuple[str, bytes | str | None]:
    """Check the size inside Redis before transmitting event data to the API."""
    result = await redis.eval(_READ_HEAD, 1, queue)
    if result == [0]:
        return "empty", None
    if result == [2]:
        return "oversized", None
    if len(result) == 2 and result[0] == 1 and isinstance(result[1], bytes | str):
        return "present", result[1]
    raise RuntimeError("Legacy queue read returned an unexpected result")


@dataclass(frozen=True)
class _LegacyIdentity:
    event: DossierChangeEvent
    dossier_id: uuid.UUID
    sync_id: uuid.UUID


def _parse_head(raw: bytes | str) -> _LegacyIdentity | None:
    if len(raw) > 65536:
        return None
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
            return None
        return _LegacyIdentity(event, dossier_id, sync_id)
    except (ValidationError, ValueError, TypeError):
        return None


async def _matching_histories(session, identity: _LegacyIdentity):
    event = identity.event
    return (
        (
            await session.execute(
                select(DossierHistory.id)
                .join(Dossier, Dossier.id == DossierHistory.dossier_id)
                .join(SyncLog, SyncLog.id == DossierHistory.sync_log_id)
                .where(
                    DossierHistory.dossier_id == identity.dossier_id,
                    DossierHistory.sync_log_id == identity.sync_id,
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


def _matches_staged(existing: NotificationTransition | None, identity: _LegacyIdentity) -> bool:
    return bool(
        existing is not None
        and existing.state == "review"
        and existing.reason_code == "legacy_delivery_unknown"
        and existing.dossier_id == identity.dossier_id
        and existing.sync_log_id == identity.sync_id
        and existing.old_status == identity.event.old_statut
        and existing.new_status == identity.event.new_statut
    )


async def inspect_legacy_head(tenant: TenantContext, redis) -> str:
    """Classify the current head without returning its contents or changing state."""
    state, raw = await _read_bounded_head(redis, f"{tenant.slug}:notification:dossier_changes")
    if state == "empty":
        return "empty"
    if raw is None:
        return "invalid"
    identity = _parse_head(raw)
    if identity is None:
        return "invalid"
    async with get_session_factory()() as session:
        await lock_active_tenant(session, tenant)
        session.sync_session.info["tenant_schema"] = tenant.db_schema
        await set_tenant_search_path(session, tenant.db_schema)
        matches = await _matching_histories(session, identity)
        if not matches:
            return "missing_history"
        if len(matches) != 1:
            return "ambiguous_history"
        existing = await session.scalar(
            select(NotificationTransition).where(
                NotificationTransition.tenant_id == tenant.id,
                NotificationTransition.history_id == matches[0],
            )
        )
        if existing is not None and not _matches_staged(existing, identity):
            return "conflict"
        return "ready"


async def stage_legacy_head(tenant: TenantContext, redis) -> str:
    """Stage one exact legacy event as review, then acknowledge its exact head.

    Unknown or ambiguous entries remain in Redis; callers must not skip them.
    """
    queue = f"{tenant.slug}:notification:dossier_changes"
    state, raw = await _read_bounded_head(redis, queue)
    if state == "empty":
        return "empty"
    if raw is None:
        return "unmatched"
    identity = _parse_head(raw)
    if identity is None:
        return "unmatched"
    event, dossier_id, sync_id = identity.event, identity.dossier_id, identity.sync_id

    async with get_session_factory()() as session:
        await lock_active_tenant(session, tenant)
        session.sync_session.info["tenant_schema"] = tenant.db_schema
        await set_tenant_search_path(session, tenant.db_schema)
        matches = await _matching_histories(session, identity)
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
            if not _matches_staged(existing, identity):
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
