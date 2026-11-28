"""Single-attempt delivery of staged dossier notifications.

This module is not yet connected to a production worker or API.
"""

from __future__ import annotations

import asyncio
import hmac
from datetime import timedelta

from sqlalchemy import func, select, update

from app.core.database import get_session_factory, set_tenant_search_path
from app.core.redis import get_redis
from app.core.tenant import TenantContext, TenantResolver
from app.core.tenant_lifecycle import lock_active_tenant
from app.models.admin import Admin
from app.models.contact import Contact
from app.models.dossier import Dossier
from app.models.enums import AdminRole, DossierStatut, OptInStatus, TenantStatus
from app.models.notification_outbox import NotificationOutboxEvent
from app.models.notification_transition import NotificationTransition
from app.models.tenant import Tenant
from app.services.contact.phone_identity import phone_variants
from app.services.crypto.versioned_envelope import VersionedEnvelopeService
from app.services.notification.leases import (
    NotificationClaim,
    NotificationLeaseLostError,
    quarantine_notification,
    record_provider_acceptance,
)
from app.services.notification.service import (
    _EVENT_TEMPLATE_MAP,
    STATUT_LABELS,
    NotificationEventType,
    NotificationService,
)
from app.services.notification.status_transition import (
    StatusTransitionAmbiguousError,
    current_status_transition,
)
from app.services.whatsapp.conversation_lock import try_lock_for_claim
from app.services.whatsapp.sender import WhatsAppSenderService


async def deliver_notification(
    claim: NotificationClaim,
    *,
    cipher: VersionedEnvelopeService,
    sender: WhatsAppSenderService,
    timeout_seconds: float = 40,
) -> str:
    """Attempt once after locking and rechecking all authoritative data.

    The claim must already be committed. A timeout, exception, missing provider
    ID or lost lease is never automatically retried. The caller must quarantine
    an expired lease if this transaction cannot record the outcome.
    """
    if not 1 <= timeout_seconds <= 60:
        raise ValueError("Invalid provider timeout")
    # This committed CAS consumes the sole send attempt before any provider
    # call. Even if a process loses the outcome transaction, replaying the
    # same claim cannot send again; the expiry reaper handles ambiguity.
    async with get_session_factory()() as reservation:
        reserved = (
            await reservation.execute(
                update(NotificationOutboxEvent)
                .where(
                    NotificationOutboxEvent.id == claim.id,
                    NotificationOutboxEvent.tenant_id == claim.tenant_id,
                    NotificationOutboxEvent.state == "processing",
                    NotificationOutboxEvent.lease_token == claim.token,
                    NotificationOutboxEvent.lease_until > func.clock_timestamp(),
                    NotificationOutboxEvent.dispatch_started_at.is_(None),
                )
                .values(dispatch_started_at=func.clock_timestamp())
                .returning(NotificationOutboxEvent.id)
            )
        ).scalar_one_or_none()
        if reserved is None:
            raise NotificationLeaseLostError("Notification attempt already consumed")
        await reservation.commit()
    async with get_session_factory()() as session:
        snapshot = (
            await session.execute(
                select(NotificationOutboxEvent, Tenant)
                .join(Tenant, Tenant.id == NotificationOutboxEvent.tenant_id)
                .where(
                    NotificationOutboxEvent.id == claim.id,
                    NotificationOutboxEvent.tenant_id == claim.tenant_id,
                )
            )
        ).one_or_none()
        if snapshot is None:
            raise NotificationLeaseLostError("Notification unavailable")
        event, tenant_row = snapshot
        identity = TenantContext(
            id=tenant_row.id,
            slug=tenant_row.slug,
            name=tenant_row.name,
            status=tenant_row.status.value,
            whatsapp_config=None,
        )
        await lock_active_tenant(session, identity)
        tenant_row = (
            await session.execute(
                select(Tenant)
                .where(Tenant.id == claim.tenant_id)
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        actor = None
        if event.actor_id is not None:
            actor = (
                await session.execute(
                    select(Admin).where(Admin.id == event.actor_id).with_for_update(read=True)
                )
            ).scalar_one_or_none()
        # STOP acceptance takes this same lock before changing consent. Never
        # wait while holding a contact lock: that would create a lock cycle.
        if not await try_lock_for_claim(session, claim.tenant_id, event.recipient_fingerprint):
            # Another delivery might already hold the same claim; it alone may
            # finalize it. An abandoned claim is quarantined by the reaper.
            raise NotificationLeaseLostError("Conversation stream busy")
        session.sync_session.info["tenant_schema"] = identity.db_schema
        await set_tenant_search_path(session, identity.db_schema)
        contact = (
            await session.execute(
                select(Contact).where(Contact.id == event.contact_id).with_for_update()
            )
        ).scalar_one_or_none()
        dossier = (
            await session.execute(
                select(Dossier).where(Dossier.id == event.dossier_id).with_for_update()
            )
        ).scalar_one_or_none()
        event = (
            await session.execute(
                select(NotificationOutboxEvent)
                .where(
                    NotificationOutboxEvent.id == claim.id,
                    NotificationOutboxEvent.tenant_id == claim.tenant_id,
                    NotificationOutboxEvent.state == "processing",
                    NotificationOutboxEvent.lease_token == claim.token,
                    NotificationOutboxEvent.lease_until > func.clock_timestamp(),
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if event is None:
            raise NotificationLeaseLostError("Notification lease unavailable")

        async def reject() -> str:
            await quarantine_notification(session, claim, precondition_failed=True)
            await session.commit()
            return "uncertain"

        # Old Redis events have no reliable association with the new outbox.
        # Stop before provider dispatch until this tenant's backlog is reconciled.
        # An empty snapshot is not a cutover lock: old producers must be stopped.
        try:
            legacy_count = await get_redis().llen(f"{identity.slug}:notification:dossier_changes")
            legacy_reason = "legacy_backlog" if legacy_count else None
        except Exception:
            legacy_reason = "legacy_queue_unavailable"
        if legacy_reason:
            await quarantine_notification(session, claim, precondition_code=legacy_reason)
            await session.commit()
            return "uncertain"

        actor_allowed = (
            event.origin == "manual"
            and actor is not None
            and actor.is_active
            and actor.role in {AdminRole.super_admin, AdminRole.admin_tenant}
            and (actor.role == AdminRole.super_admin or actor.tenant_id == claim.tenant_id)
        )
        if event.origin == "transition" and event.actor_id is None:
            actor_allowed = bool(
                await session.scalar(
                    select(NotificationTransition.id)
                    .where(
                        NotificationTransition.id == event.source_transition_id,
                        NotificationTransition.tenant_id == claim.tenant_id,
                        NotificationTransition.dossier_id == event.dossier_id,
                        NotificationTransition.history_id == event.status_transition_id,
                        NotificationTransition.new_status == event.expected_status,
                        NotificationTransition.state == "completed",
                    )
                    .with_for_update(read=True)
                )
            )
        if (
            tenant_row.status != TenantStatus.active
            or not actor_allowed
            or contact is None
            or dossier is None
            or dossier.contact_id != event.contact_id
            or contact.opt_in_status != OptInStatus.opted_in
        ):
            return await reject()
        status = (
            dossier.statut.value if isinstance(dossier.statut, DossierStatut) else dossier.statut
        )
        variants = phone_variants(contact.phone)
        if status != event.expected_status or len(variants) != 2:
            return await reject()
        try:
            transition_id = await current_status_transition(session, event.dossier_id, status)
        except StatusTransitionAmbiguousError:
            return await reject()
        if transition_id != event.status_transition_id:
            return await reject()
        context = await TenantResolver._build_context(tenant_row, session=session)
        config = context.whatsapp_config or {}
        event_type = NotificationEventType(event.event_type)
        overrides = config.get("notification_templates") or {}
        template = (
            overrides.get(event.event_type, _EVENT_TEMPLATE_MAP[event_type])
            if isinstance(overrides, dict)
            else None
        )
        if (
            config.get("phone_number_id") != event.phone_number_id
            or not config.get("access_token")
            or template != event.template_name
        ):
            return await reject()
        fingerprint = await cipher.whatsapp_sender_fingerprint(
            tenant_id=claim.tenant_id,
            channel_id=event.phone_number_id,
            sender_id=variants[0],
            session=session,
        )
        if not hmac.compare_digest(fingerprint, event.recipient_fingerprint):
            return await reject()
        language = contact.language.value if contact.language else "fr"
        components = NotificationService(sender=sender, audit=None).build_template_components(
            contact_name=contact.name or "Investisseur",
            dossier_numero=dossier.numero,
            event_type=event_type,
            language_code=language,
        )
        components[0]["parameters"][2]["text"] = STATUT_LABELS[status][
            language if language in ("fr", "ar", "en") else "fr"
        ]
        lease_has_time = await session.scalar(
            select(NotificationOutboxEvent.id).where(
                NotificationOutboxEvent.id == claim.id,
                NotificationOutboxEvent.lease_token == claim.token,
                NotificationOutboxEvent.lease_until
                > func.clock_timestamp() + timedelta(seconds=timeout_seconds + 1),
            )
        )
        if lease_has_time is None:
            return await reject()
        try:
            async with asyncio.timeout(timeout_seconds):
                message_id = await sender.send_template(
                    tenant=context,
                    to=contact.phone,
                    template_name=event.template_name,
                    language_code=language,
                    components=components,
                )
        except Exception:
            await quarantine_notification(session, claim)
            await session.commit()
            return "uncertain"
        if not isinstance(message_id, str) or not message_id.strip() or len(message_id) > 255:
            await quarantine_notification(session, claim)
            await session.commit()
            return "uncertain"
        await record_provider_acceptance(session, claim, provider_message_id=message_id)
        await session.commit()
        return "accepted"
