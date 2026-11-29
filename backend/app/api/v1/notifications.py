"""Notification management API — history, stats, manual send, templates.

All notification history lives in ``public.audit_logs`` with
``resource_type='notification'``.  Templates are stored in the
``_EVENT_TEMPLATE_MAP`` constant with per-tenant overrides in
``tenants.whatsapp_config['notification_templates']``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, model_validator
from sqlalchemy import func, select, text, tuple_

from app.core.config import get_settings
from app.core.database import get_session_factory
from app.core.exceptions import ResourceNotFoundError, ValidationError
from app.core.rbac import require_role
from app.core.redis import get_redis
from app.core.tenant import TenantContext, TenantResolver, get_current_tenant
from app.models.audit import AuditLog
from app.models.contact import Contact
from app.models.dossier import Dossier
from app.models.enums import AdminRole, OptInStatus
from app.models.notification_outbox import NotificationOutboxEvent
from app.models.notification_transition import NotificationTransition
from app.models.tenant import Tenant
from app.schemas.audit import AuditLogCreate
from app.schemas.auth import AdminTokenPayload
from app.schemas.notification import (
    ManualNotificationRequest,
    ManualNotificationResponse,
    NotificationHistoryItem,
    NotificationHistoryList,
    NotificationStats,
    NotificationTemplateRead,
    NotificationTemplateUpdate,
    audit_action_to_status,
)
from app.services.audit.service import get_audit_service
from app.services.crypto.versioned_envelope import VersionedEnvelopeService
from app.services.notification.legacy_migration import inspect_legacy_head
from app.services.notification.outbox import (
    NotificationRequestConflictError,
    register_manual_notification,
)
from app.services.notification.presence import HEARTBEAT_KEY
from app.services.notification.review import review_notification
from app.services.notification.service import (
    _EVENT_TEMPLATE_MAP,
    NotificationEventType,
    NotificationPriority,
    get_notification_service,
)
from app.services.notification.transition_review import review_transition
from app.services.whatsapp.config_envelope import (
    is_sealed_or_malformed,
    load_channel_config,
    prepare_channel_config_write,
)
from app.services.whatsapp.sender import WhatsAppSenderService

logger = structlog.get_logger()

router = APIRouter(prefix="/notifications", tags=["notifications"])

# ── RBAC role sets ──────────────────────────────────────────────────

_READ_ROLES = (AdminRole.supervisor, AdminRole.admin_tenant, AdminRole.super_admin)
_WRITE_ROLES = (AdminRole.admin_tenant, AdminRole.super_admin)


class DurableNotificationRequest(ManualNotificationRequest):
    request_key: uuid.UUID


class NotificationReviewRequest(BaseModel):
    action: Literal["follow_up", "resolve"]
    decision: Literal["confirmed_delivered", "confirmed_not_sent", "unknown_no_retry"] | None = None

    @model_validator(mode="after")
    def validate_decision(self):
        if (self.action == "resolve") != (self.decision is not None):
            raise ValueError("Une décision est requise uniquement pour une résolution")
        return self


class TransitionReviewRequest(BaseModel):
    action: Literal["retry", "dismiss"]


def _require_durable_notifications() -> None:
    if not get_settings().notification_outbox_enabled:
        raise HTTPException(status_code=503, detail="Notifications durables indisponibles")


@router.get("/availability")
async def notification_availability(
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(*_READ_ROLES)),
) -> dict:
    """Report tenant-scoped backlog and a worker signal, never delivery proof."""
    result = {
        "enabled": get_settings().notification_outbox_enabled,
        "worker_seen": None,
        "pending_requests": None,
        "processing_requests": None,
        "review_requests": None,
        "oldest_pending_seconds": None,
        "pending_transitions": None,
        "review_transitions": None,
        "legacy_pending": None,
    }
    try:
        # Read only this tenant's queue; Redis errors must not appear as zero.
        result["legacy_pending"] = await get_redis().llen(
            f"{tenant.slug}:notification:dossier_changes"
        )
    except Exception:
        result["legacy_pending"] = None
    if not result["enabled"]:
        return result
    try:
        result["worker_seen"] = bool(await get_redis().exists(HEARTBEAT_KEY))
    except Exception:
        result["worker_seen"] = None
    async with get_session_factory()() as session:
        requests = (
            await session.execute(
                select(
                    func.count().filter(NotificationOutboxEvent.state == "pending"),
                    func.count().filter(NotificationOutboxEvent.state == "processing"),
                    func.count().filter(
                        NotificationOutboxEvent.state.in_(["uncertain", "follow_up"])
                    ),
                    func.extract(
                        "epoch",
                        func.clock_timestamp()
                        - func.min(NotificationOutboxEvent.created_at).filter(
                            NotificationOutboxEvent.state == "pending"
                        ),
                    ),
                ).where(NotificationOutboxEvent.tenant_id == tenant.id)
            )
        ).one()
        transitions = (
            await session.execute(
                select(
                    func.count().filter(NotificationTransition.state == "pending"),
                    func.count().filter(NotificationTransition.state == "review"),
                ).where(NotificationTransition.tenant_id == tenant.id)
            )
        ).one()
    result.update(
        pending_requests=requests[0],
        processing_requests=requests[1],
        review_requests=requests[2],
        oldest_pending_seconds=max(0, int(requests[3])) if requests[3] is not None else None,
        pending_transitions=transitions[0],
        review_transitions=transitions[1],
    )
    return result


@router.get("/legacy-head")
async def inspect_legacy_notification_head(
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(AdminRole.super_admin, AdminRole.admin_tenant)),
) -> dict:
    """Return a read-only diagnostic, never the event's content or identity."""
    try:
        status = await inspect_legacy_head(tenant, get_redis())
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Diagnostic indisponible") from exc
    return {"status": status}


@router.get("/transitions")
async def list_notification_transitions(
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(*_READ_ROLES)),
    before: uuid.UUID | None = None,
) -> dict:
    """Return institution-scoped imported changes that need human review."""
    _require_durable_notifications()
    async with get_session_factory()() as session:
        query = select(NotificationTransition).where(
            NotificationTransition.tenant_id == tenant.id,
            NotificationTransition.state == "review",
        )
        if before is not None:
            cursor = (
                await session.execute(
                    select(NotificationTransition.created_at, NotificationTransition.id).where(
                        NotificationTransition.id == before,
                        NotificationTransition.tenant_id == tenant.id,
                    )
                )
            ).one_or_none()
            if cursor is None:
                raise HTTPException(status_code=404, detail="Page indisponible")
            query = query.where(
                tuple_(NotificationTransition.created_at, NotificationTransition.id)
                < tuple_(cursor.created_at, cursor.id)
            )
        events = (
            (
                await session.execute(
                    query.order_by(
                        NotificationTransition.created_at.desc(), NotificationTransition.id.desc()
                    ).limit(51)
                )
            )
            .scalars()
            .all()
        )
        return {
            "events": [
                {
                    "id": str(e.id),
                    "dossier_id": str(e.dossier_id),
                    "reason_code": e.reason_code,
                    "created_at": e.created_at,
                }
                for e in events[:50]
            ],
            "next_before": str(events[49].id) if len(events) > 50 else None,
        }


@router.post("/transitions/{event_id}/review")
async def review_notification_transition(
    event_id: uuid.UUID,
    body: TransitionReviewRequest,
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(*_READ_ROLES)),
) -> dict[str, str]:
    _require_durable_notifications()
    try:
        state = await review_transition(tenant, event_id, uuid.UUID(admin.sub), action=body.action)
    except NotificationRequestConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"id": str(event_id), "state": state}


@router.post("/requests", status_code=202)
async def create_notification_request(
    data: DurableNotificationRequest,
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(*_WRITE_ROLES)),
) -> dict:
    """Queue a request using the caller's stable idempotency reference."""
    _require_durable_notifications()
    settings = get_settings()
    if not settings.kms_master_key:
        raise HTTPException(status_code=503, detail="Notifications durables indisponibles")
    try:
        result = await register_manual_notification(
            tenant,
            actor_id=uuid.UUID(admin.sub),
            request_key=data.request_key,
            contact_id=data.contact_id,
            dossier_id=data.dossier_id,
            event_type=NotificationEventType(data.event_type),
            cipher=VersionedEnvelopeService(get_session_factory(), settings.kms_master_key),
        )
    except NotificationRequestConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"id": str(result.id), "state": result.state, "created": result.created}


@router.get("/requests")
async def list_notification_requests(
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(*_READ_ROLES)),
    before: int | None = Query(default=None, gt=0, le=9223372036854775807),
) -> dict:
    """Show bounded, institution-scoped metadata without phone or credentials."""
    _require_durable_notifications()
    actor_id = uuid.UUID(admin.sub)
    async with get_session_factory()() as session:
        query = select(NotificationOutboxEvent).where(
            NotificationOutboxEvent.tenant_id == tenant.id
        )
        if before is not None:
            query = query.where(NotificationOutboxEvent.sequence < before)
        events = (
            (
                await session.execute(
                    query.order_by(NotificationOutboxEvent.sequence.desc()).limit(51)
                )
            )
            .scalars()
            .all()
        )
        return {
            "has_more": len(events) > 50,
            "next_before": str(events[49].sequence) if len(events) > 50 else None,
            "events": [
                {
                    "id": str(e.id),
                    "dossier_id": str(e.dossier_id),
                    "event_type": e.event_type,
                    "state": e.state,
                    "outcome_code": e.outcome_code,
                    "created_at": e.created_at,
                    "mine": e.actor_id == actor_id,
                    "request_key": str(e.request_key) if e.actor_id == actor_id else None,
                }
                for e in events[:50]
            ],
        }


@router.post("/requests/{event_id}/review")
async def review_notification_request(
    event_id: uuid.UUID,
    body: NotificationReviewRequest,
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(*_READ_ROLES)),
) -> dict[str, str]:
    """Record a declaration; it neither proves delivery nor triggers a retry."""
    _require_durable_notifications()
    try:
        state = await review_notification(
            tenant, event_id, uuid.UUID(admin.sub), action=body.action, decision=body.decision
        )
    except NotificationRequestConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"id": str(event_id), "state": state}


# ── Status mapping ──────────────────────────────────────────────────

_STATUS_TO_ACTION: dict[str, str] = {
    "sent": "notification_sent",
    "skipped": "notification_skipped",
    "failed": "notification_failed",
    "unconfirmed": "notif_unconfirmed",
}

# ── Template descriptions ───────────────────────────────────────────

_EVENT_DESCRIPTIONS: dict[str, str] = {
    "decision_finale": "Decision finale (validation/rejet) d'un dossier",
    "complement_request": "Demande de complement de dossier",
    "status_update": "Mise a jour du statut du dossier",
    "dossier_incomplet": "Notification de dossier incomplet",
}

_EVENT_DEFAULT_PRIORITIES: dict[str, str] = {
    "decision_finale": NotificationPriority.high.value,
    "complement_request": NotificationPriority.high.value,
    "status_update": NotificationPriority.medium.value,
    "dossier_incomplet": NotificationPriority.low.value,
}


# ── Helpers ─────────────────────────────────────────────────────────


def _audit_log_to_history_item(log: AuditLog) -> NotificationHistoryItem:
    """Convert an AuditLog ORM row to a NotificationHistoryItem."""
    details = log.details or {}
    return NotificationHistoryItem(
        id=log.id,
        event_type=details.get("event_type"),
        status=audit_action_to_status(log.action),
        contact_id=details.get("contact_id"),
        dossier_id=log.resource_id,
        dossier_numero=details.get("numero"),
        template_name=details.get("template"),
        wamid=details.get("wamid"),
        reason=details.get("reason"),
        created_at=log.created_at,
    )


def _build_template_list(
    tenant: TenantContext,
) -> list[NotificationTemplateRead]:
    """Build the list of notification templates with tenant overrides."""
    overrides: dict[str, str] = {}
    if tenant.whatsapp_config:
        overrides = tenant.whatsapp_config.get("notification_templates", {})

    templates: list[NotificationTemplateRead] = []
    for event_type, default_name in _EVENT_TEMPLATE_MAP.items():
        templates.append(
            NotificationTemplateRead(
                event_type=event_type.value,
                template_name=overrides.get(event_type.value, default_name),
                description=_EVENT_DESCRIPTIONS.get(event_type.value, ""),
                priority=_EVENT_DEFAULT_PRIORITIES.get(
                    event_type.value, NotificationPriority.medium.value
                ),
            )
        )
    return templates


# ── Endpoint 1: GET /notifications — Paginated history ─────────────


@router.get("", response_model=NotificationHistoryList)
async def list_notifications(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status: str | None = Query(default=None, pattern=r"^(sent|skipped|failed|unconfirmed)$"),
    event_type: str | None = Query(default=None),
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(*_READ_ROLES)),
) -> NotificationHistoryList:
    """Return paginated notification history for the current tenant."""
    factory = get_session_factory()
    async with factory() as session:
        await session.execute(text("SET LOCAL search_path TO public"))

        base = select(AuditLog).where(
            AuditLog.tenant_slug == tenant.slug,
            AuditLog.resource_type == "notification",
        )

        if status:
            base = base.where(AuditLog.action == _STATUS_TO_ACTION[status])
        if event_type:
            base = base.where(
                AuditLog.details["event_type"].as_string() == event_type,
            )
        if date_from:
            base = base.where(AuditLog.created_at >= date_from)
        if date_to:
            base = base.where(AuditLog.created_at <= date_to)

        # Count
        count_result = await session.execute(
            select(func.count()).select_from(base.subquery()),
        )
        total = count_result.scalar_one()

        # Paginated data
        offset = (page - 1) * page_size
        data_result = await session.execute(
            base.order_by(AuditLog.created_at.desc()).offset(offset).limit(page_size),
        )
        logs = list(data_result.scalars().all())

    return NotificationHistoryList(
        items=[_audit_log_to_history_item(log) for log in logs],
        total=total,
        page=page,
        page_size=page_size,
    )


# ── Endpoint 2: GET /notifications/stats — Aggregated stats ────────


@router.get("/stats", response_model=NotificationStats)
async def get_notification_stats(
    days: int = Query(default=30, ge=1, le=365),
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(*_READ_ROLES)),
) -> NotificationStats:
    """Return aggregated notification statistics for the current tenant."""
    since = datetime.now(UTC) - timedelta(days=days)

    factory = get_session_factory()
    async with factory() as session:
        await session.execute(text("SET LOCAL search_path TO public"))

        base_where = [
            AuditLog.tenant_slug == tenant.slug,
            AuditLog.resource_type == "notification",
            AuditLog.created_at >= since,
        ]

        # Counts by action
        action_rows = await session.execute(
            select(AuditLog.action, func.count()).where(*base_where).group_by(AuditLog.action),
        )
        action_counts: dict[str, int] = {}
        for action, cnt in action_rows:
            action_counts[action] = cnt

        # Counts by event_type (from JSONB)
        event_rows = await session.execute(
            select(
                AuditLog.details["event_type"].as_string(),
                func.count(),
            )
            .where(*base_where)
            .group_by(AuditLog.details["event_type"].as_string()),
        )
        by_event_type: dict[str, int] = {}
        for evt, cnt in event_rows:
            if evt:
                by_event_type[evt] = cnt

    return NotificationStats(
        total_sent=action_counts.get("notification_sent", 0)
        + action_counts.get("notif_manual_sent", 0),
        total_skipped=action_counts.get("notification_skipped", 0),
        total_failed=action_counts.get("notification_failed", 0),
        total_unconfirmed=action_counts.get("notif_unconfirmed", 0),
        by_event_type=by_event_type,
        period_days=days,
    )


# ── Endpoint 3: POST /notifications/send — Manual send ─────────────


@router.post("/send", response_model=ManualNotificationResponse)
async def send_manual_notification(
    data: ManualNotificationRequest,
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(*_WRITE_ROLES)),
) -> ManualNotificationResponse:
    """Manually send a notification to a contact."""
    settings = get_settings()
    if settings.notification_outbox_enabled:
        raise HTTPException(
            status_code=410,
            detail="Utilisez les demandes de notification durables",
        )
    if settings.is_production:
        # A provider timeout can mean the message was accepted. The legacy
        # direct send has no durable idempotency or review record, so allowing
        # a retry risks duplicate or untraceable citizen communications.
        raise HTTPException(
            status_code=503,
            detail="Envoi indisponible : activez les notifications durables",
        )
    log = logger.bind(
        tenant=tenant.slug,
        admin_id=admin.sub,
        contact_id=str(data.contact_id),
    )

    # 1. Load contact
    async with tenant.db_session() as session:
        result = await session.execute(
            select(Contact).where(Contact.id == data.contact_id),
        )
        contact = result.scalar_one_or_none()

    if not contact:
        raise ResourceNotFoundError(
            f"Contact not found: {data.contact_id}",
            details={"contact_id": str(data.contact_id)},
        )

    # 2. Load dossier
    async with tenant.db_session() as session:
        result = await session.execute(
            select(Dossier).where(Dossier.id == data.dossier_id),
        )
        dossier = result.scalar_one_or_none()

    if not dossier:
        raise ResourceNotFoundError(
            f"Dossier not found: {data.dossier_id}",
            details={"dossier_id": str(data.dossier_id)},
        )

    # 3. Opt-in check (CNDP compliance)
    if contact.opt_in_status == OptInStatus.opted_out:
        log.info("manual_send_skipped_optout", contact_id=str(data.contact_id))
        return ManualNotificationResponse(status="skipped", reason="opted_out")

    # 4. Phone check
    if not contact.phone:
        log.info("manual_send_skipped_no_phone", contact_id=str(data.contact_id))
        return ManualNotificationResponse(status="skipped", reason="no_phone")

    # 5. Resolve template
    event_type = NotificationEventType(data.event_type)
    service = get_notification_service()
    template_name = service.get_template_name(event_type)

    # Check tenant override
    if tenant.whatsapp_config:
        overrides = tenant.whatsapp_config.get("notification_templates", {})
        template_name = overrides.get(data.event_type, template_name)

    # 6. Re-read and lock both records, build the actual status under the lock,
    # and send only if the dossier still belongs to this contact.
    sender = WhatsAppSenderService()
    try:
        skip_reason, wamid = await service._send_manual_with_current_data(
            tenant,
            data.contact_id,
            data.dossier_id,
            event_type=event_type,
            template_name=template_name,
            sender=sender,
        )
        if skip_reason:
            await get_audit_service().log_action(
                AuditLogCreate(
                    tenant_slug=tenant.slug,
                    user_id=uuid.UUID(admin.sub),
                    user_type="admin",
                    action="notification_skipped",
                    resource_type="notification",
                    resource_id=str(data.dossier_id),
                    details={
                        "reason": skip_reason,
                        "contact_id": str(data.contact_id),
                        "manual": True,
                    },
                )
            )
            return ManualNotificationResponse(status="skipped", reason=skip_reason)
    except Exception as exc:
        log.warning("manual_send_unconfirmed", error_type=type(exc).__name__)
        await get_audit_service().log_action(
            AuditLogCreate(
                tenant_slug=tenant.slug,
                user_id=uuid.UUID(admin.sub),
                user_type="admin",
                action="notif_unconfirmed",
                resource_type="notification",
                resource_id=str(data.dossier_id),
                details={
                    "event_type": data.event_type,
                    "contact_id": str(data.contact_id),
                    "error_type": type(exc).__name__,
                    "manual": True,
                },
            ),
        )
        return ManualNotificationResponse(status="unconfirmed", reason="provider_result_unknown")

    if not wamid:
        log.warning("manual_send_unconfirmed", error_type="MissingProviderId")
        await get_audit_service().log_action(
            AuditLogCreate(
                tenant_slug=tenant.slug,
                user_id=uuid.UUID(admin.sub),
                user_type="admin",
                action="notif_unconfirmed",
                resource_type="notification",
                resource_id=str(data.dossier_id),
                details={
                    "event_type": data.event_type,
                    "contact_id": str(data.contact_id),
                    "error_type": "MissingProviderId",
                    "manual": True,
                },
            )
        )
        return ManualNotificationResponse(status="unconfirmed", reason="provider_result_unknown")

    # 8. Audit trail
    log.info("manual_send_success", wamid=wamid)
    await get_audit_service().log_action(
        AuditLogCreate(
            tenant_slug=tenant.slug,
            user_id=uuid.UUID(admin.sub),
            user_type="admin",
            action="notif_manual_sent",
            resource_type="notification",
            resource_id=str(data.dossier_id),
            details={
                "event_type": data.event_type,
                "contact_id": str(data.contact_id),
                "template": template_name,
                "wamid": wamid,
                "numero": dossier.numero,
            },
        ),
    )

    return ManualNotificationResponse(status="sent", wamid=wamid)


# ── Endpoint 4: GET /notifications/templates — List templates ───────


@router.get("/templates", response_model=list[NotificationTemplateRead])
async def list_templates(
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(*_READ_ROLES)),
) -> list[NotificationTemplateRead]:
    """Return the notification template mappings for the current tenant."""
    return _build_template_list(tenant)


# ── Endpoint 5: PUT /notifications/templates/{event_type} ──────────


@router.put(
    "/templates/{event_type}",
    response_model=NotificationTemplateRead,
)
async def update_template(
    event_type: str,
    data: NotificationTemplateUpdate,
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(*_WRITE_ROLES)),
) -> NotificationTemplateRead:
    """Update the Meta template name for a notification event type."""
    # Validate event_type
    try:
        NotificationEventType(event_type)
    except ValueError as err:
        valid = sorted(e.value for e in NotificationEventType)
        raise ValidationError(
            f"Invalid event_type '{event_type}'. Must be one of: {valid}",
            details={"event_type": event_type, "valid": valid},
        ) from err

    # Update whatsapp_config in public.tenants
    factory = get_session_factory()
    async with factory() as session:
        await session.execute(text("SET LOCAL search_path TO public"))
        result = await session.execute(
            select(Tenant).where(Tenant.id == tenant.id).with_for_update()
        )
        tenant_row = result.scalar_one()

        previous = tenant_row.whatsapp_config
        settings = get_settings()
        needs_cipher = settings.whatsapp_config_require_encryption is True or (
            isinstance(previous, dict) and is_sealed_or_malformed(previous)
        )
        cipher = (
            VersionedEnvelopeService(factory, settings.kms_master_key)
            if needs_cipher and settings.kms_master_key
            else None
        )
        config = dict(
            await load_channel_config(
                tenant.id,
                previous,
                cipher,
                require_encryption=settings.whatsapp_config_require_encryption is True,
                session=session,
            )
            or {}
        )
        notif_templates = dict(config.get("notification_templates", {}))
        notif_templates[event_type] = data.template_name
        config["notification_templates"] = notif_templates
        tenant_row.whatsapp_config = await prepare_channel_config_write(
            tenant.id,
            config,
            previous,
            cipher,
            require_encryption=settings.whatsapp_config_require_encryption is True,
            session=session,
        )
        await session.commit()

    # Invalidate Redis tenant cache
    redis = get_redis()
    cache_key = f"{TenantResolver.REDIS_TENANT_CACHE_PREFIX}:{tenant.id}"
    await redis.delete(cache_key)

    # Audit trail
    await get_audit_service().log_action(
        AuditLogCreate(
            tenant_slug=tenant.slug,
            user_id=uuid.UUID(admin.sub),
            user_type="admin",
            action="template_updated",
            resource_type="notification_template",
            resource_id=event_type,
            details={
                "template_name": data.template_name,
            },
        ),
    )

    # Return the updated single template
    return NotificationTemplateRead(
        event_type=event_type,
        template_name=data.template_name,
        description=_EVENT_DESCRIPTIONS.get(event_type, ""),
        priority=_EVENT_DEFAULT_PRIORITIES.get(event_type, NotificationPriority.medium.value),
    )
