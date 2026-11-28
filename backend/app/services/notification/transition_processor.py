"""Convert imported status changes into audited notification intentions.

This stage only writes database records; it never calls a provider.
"""

from __future__ import annotations

import re
import uuid
from datetime import timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import set_tenant_search_path
from app.core.tenant import TenantContext, TenantResolver
from app.core.tenant_lifecycle import lock_active_tenant
from app.models.audit import AuditLog
from app.models.contact import Contact
from app.models.dossier import Dossier
from app.models.enums import DossierStatut, OptInStatus, TenantStatus
from app.models.notification_outbox import NotificationOutboxEvent
from app.models.notification_transition import NotificationTransition
from app.models.tenant import Tenant
from app.services.contact.phone_identity import phone_variants
from app.services.crypto.versioned_envelope import VersionedEnvelopeService
from app.services.notification.service import _EVENT_TEMPLATE_MAP, NotificationService
from app.services.notification.status_transition import (
    StatusTransitionAmbiguousError,
    current_status_transition,
)


async def process_next_transition(
    session: AsyncSession, *, cipher: VersionedEnvelopeService
) -> str:
    """Stage at most one transition in the caller's transaction, with audit."""
    row = (
        await session.execute(
            select(NotificationTransition, Tenant)
            .join(Tenant, Tenant.id == NotificationTransition.tenant_id)
            .where(
                NotificationTransition.state == "pending",
                Tenant.status == TenantStatus.active,
                or_(
                    NotificationTransition.retry_after.is_(None),
                    NotificationTransition.retry_after <= func.clock_timestamp(),
                ),
            )
            .order_by(NotificationTransition.created_at, NotificationTransition.id)
            .with_for_update(of=NotificationTransition, skip_locked=True)
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return "empty"
    event, tenant_row = row
    session.sync_session.info["notification_transition_id"] = event.id
    tenant = TenantContext(
        tenant_row.id, tenant_row.slug, tenant_row.name, tenant_row.status.value, None
    )
    await lock_active_tenant(session, tenant)
    tenant_row = (
        await session.execute(
            select(Tenant)
            .where(Tenant.id == tenant.id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()

    async def finish(state: str, reason: str) -> str:
        event.state = state
        event.reason_code = reason
        session.add(
            AuditLog(
                tenant_slug=tenant.slug,
                user_type="system",
                action="notif_trans_result",
                resource_type="notification_transition",
                resource_id=str(event.id),
                details={"state": state, "reason": reason},
            )
        )
        await session.flush()
        return state

    valid_statuses = {item.value for item in DossierStatut}
    if event.old_status not in valid_statuses or event.new_status not in valid_statuses:
        return await finish("review", "invalid_status")
    decision = NotificationService(sender=None, audit=None).should_notify(
        event.old_status, event.new_status
    )
    if not decision.should_send or decision.event_type is None:
        return await finish("skipped", "no_matching_rule")
    session.sync_session.info["tenant_schema"] = tenant.db_schema
    await set_tenant_search_path(session, tenant.db_schema)
    contact_id = await session.scalar(
        select(Dossier.contact_id).where(Dossier.id == event.dossier_id)
    )
    if contact_id is None:
        return await finish("review", "recipient_unavailable")
    contact = (
        await session.execute(select(Contact).where(Contact.id == contact_id).with_for_update())
    ).scalar_one_or_none()
    dossier = (
        await session.execute(
            select(Dossier).where(Dossier.id == event.dossier_id).with_for_update()
        )
    ).scalar_one_or_none()
    if contact is None or dossier is None or dossier.contact_id != contact_id:
        return await finish("review", "recipient_changed")
    status = dossier.statut.value if isinstance(dossier.statut, DossierStatut) else dossier.statut
    if status != event.new_status:
        return await finish("skipped", "status_superseded")
    try:
        transition_id = await current_status_transition(session, event.dossier_id, status)
    except StatusTransitionAmbiguousError:
        return await finish("review", "status_history_ambiguous")
    if transition_id != event.history_id:
        return await finish("skipped", "transition_superseded")
    if contact.opt_in_status == OptInStatus.opted_out:
        return await finish("skipped", "consent_withdrawn")
    if contact.opt_in_status != OptInStatus.opted_in:
        return await finish("review", "consent_missing")
    variants = phone_variants(contact.phone)
    if len(variants) != 2:
        return await finish("review", "recipient_unavailable")
    outstanding = await session.scalar(
        select(NotificationOutboxEvent.id)
        .where(
            NotificationOutboxEvent.tenant_id == tenant.id,
            NotificationOutboxEvent.dossier_id == event.dossier_id,
            or_(
                NotificationOutboxEvent.state.in_(
                    ["pending", "processing", "uncertain", "follow_up"]
                ),
                and_(
                    NotificationOutboxEvent.event_type == decision.event_type.value,
                    NotificationOutboxEvent.expected_status == status,
                    NotificationOutboxEvent.status_transition_id == event.history_id,
                    or_(
                        NotificationOutboxEvent.state == "accepted",
                        and_(
                            NotificationOutboxEvent.state == "resolved",
                            NotificationOutboxEvent.review_decision.in_(
                                ["confirmed_delivered", "unknown_no_retry"]
                            ),
                        ),
                    ),
                ),
            ),
        )
        .limit(1)
    )
    if outstanding is not None:
        return await finish("review", "existing_notification")
    context = await TenantResolver._build_context(tenant_row, session=session)
    config = context.whatsapp_config or {}
    channel = config.get("phone_number_id", "")
    overrides = config.get("notification_templates") or {}
    template = (
        overrides.get(decision.event_type.value, _EVENT_TEMPLATE_MAP[decision.event_type])
        if isinstance(overrides, dict)
        else None
    )
    if (
        not isinstance(channel, str)
        or not channel.isascii()
        or not channel.isdecimal()
        or len(channel) > 32
        or not config.get("access_token")
        or not isinstance(template, str)
        or re.fullmatch(r"[a-z0-9_]{1,200}", template, re.ASCII) is None
    ):
        return await finish("review", "channel_unavailable")
    fingerprint = await cipher.whatsapp_sender_fingerprint(
        tenant_id=tenant.id, channel_id=channel, sender_id=variants[0], session=session
    )
    notification_id = uuid.uuid4()
    session.add(
        NotificationOutboxEvent(
            id=notification_id,
            tenant_id=tenant.id,
            request_key=event.id,
            actor_id=None,
            origin="transition",
            source_transition_id=event.id,
            dossier_id=event.dossier_id,
            status_transition_id=event.history_id,
            contact_id=contact_id,
            event_type=decision.event_type.value,
            expected_status=status,
            phone_number_id=channel,
            recipient_fingerprint=fingerprint,
            template_name=template,
        )
    )
    session.add(
        AuditLog(
            tenant_slug=tenant.slug,
            user_type="system",
            action="notif_queued",
            resource_type="notification_request",
            resource_id=str(notification_id),
            details={"event_type": decision.event_type.value, "source": "transition"},
        )
    )
    return await finish("completed", "notification_queued")


async def record_transition_failure(
    session: AsyncSession, event_id: uuid.UUID, *, error_type: str
) -> str:
    """Back off failed work and send repeatedly failing transitions to review."""
    row = (
        await session.execute(
            select(NotificationTransition, Tenant.slug)
            .join(Tenant, Tenant.id == NotificationTransition.tenant_id)
            .where(NotificationTransition.id == event_id, NotificationTransition.state == "pending")
            .with_for_update(of=NotificationTransition, skip_locked=True)
        )
    ).one_or_none()
    if row is None:
        return "unavailable"
    event, slug = row
    event.failure_count += 1
    event.reason_code = "processing_failed"
    if event.failure_count >= 3:
        event.state = "review"
        event.retry_after = None
    else:
        event.retry_after = func.clock_timestamp() + timedelta(
            seconds=60 * (2 ** (event.failure_count - 1))
        )
    session.add(
        AuditLog(
            tenant_slug=slug,
            user_type="system",
            action="notif_trans_error",
            resource_type="notification_transition",
            resource_id=str(event.id),
            details={
                "failures": event.failure_count,
                "error_type": error_type[:64],
                "state": event.state,
            },
        )
    )
    await session.flush()
    return event.state
