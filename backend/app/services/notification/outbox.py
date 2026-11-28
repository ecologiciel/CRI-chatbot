"""Stage an idempotent dossier-notification intention without sending it."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert

from app.core.database import get_session_factory, set_tenant_search_path
from app.core.tenant import TenantContext, TenantResolver
from app.core.tenant_lifecycle import lock_active_tenant
from app.models.admin import Admin
from app.models.audit import AuditLog
from app.models.contact import Contact
from app.models.dossier import Dossier
from app.models.enums import AdminRole, DossierStatut, OptInStatus, TenantStatus
from app.models.notification_outbox import NotificationOutboxEvent
from app.models.tenant import Tenant
from app.services.contact.phone_identity import phone_variants
from app.services.crypto.versioned_envelope import VersionedEnvelopeService
from app.services.notification.service import (
    _EVENT_TEMPLATE_MAP,
    MANUAL_ALLOWED_STATUSES,
    NotificationEventType,
)
from app.services.notification.status_transition import (
    StatusTransitionAmbiguousError,
    current_status_transition,
)


class NotificationRequestConflictError(ValueError):
    """The requested notification cannot be registered safely."""


@dataclass(frozen=True, slots=True)
class RegisteredNotification:
    id: uuid.UUID
    state: str
    created: bool


async def register_manual_notification(
    tenant: TenantContext,
    *,
    actor_id: uuid.UUID,
    request_key: uuid.UUID,
    contact_id: uuid.UUID,
    dossier_id: uuid.UUID,
    event_type: NotificationEventType,
    cipher: VersionedEnvelopeService,
) -> RegisteredNotification:
    """Record a request and audit atomically; no provider I/O occurs here.

    A caller must authenticate first. The database rechecks the actor and
    institution. Reusing a key with different inputs is rejected.
    """
    if not isinstance(event_type, NotificationEventType):
        raise NotificationRequestConflictError("Type de notification invalide")
    async with get_session_factory()() as session:
        await lock_active_tenant(session, tenant)
        current = (
            await session.execute(
                select(Tenant).where(Tenant.id == tenant.id).with_for_update(read=True)
            )
        ).scalar_one_or_none()
        actor = (
            await session.execute(
                select(Admin).where(Admin.id == actor_id).with_for_update(read=True)
            )
        ).scalar_one_or_none()
        if current is None or current.slug != tenant.slug or current.status != TenantStatus.active:
            raise NotificationRequestConflictError("Institution indisponible")
        if (
            actor is None
            or not actor.is_active
            or actor.role not in {AdminRole.super_admin, AdminRole.admin_tenant}
            or (actor.role != AdminRole.super_admin and actor.tenant_id != tenant.id)
        ):
            raise NotificationRequestConflictError("Administrateur non autorisé")

        async def existing_request():
            event = (
                await session.execute(
                    select(NotificationOutboxEvent)
                    .where(
                        NotificationOutboxEvent.tenant_id == tenant.id,
                        NotificationOutboxEvent.request_key == request_key,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if event is None:
                return None
            if (
                event.actor_id != actor_id
                or event.contact_id != contact_id
                or event.dossier_id != dossier_id
                or event.event_type != event_type.value
            ):
                raise NotificationRequestConflictError("Référence de demande incompatible")
            return RegisteredNotification(event.id, event.state, False)

        replay = await existing_request()
        if replay is not None:
            return replay
        session.sync_session.info["tenant_schema"] = tenant.db_schema
        await set_tenant_search_path(session, tenant.db_schema)
        contact = (
            await session.execute(select(Contact).where(Contact.id == contact_id).with_for_update())
        ).scalar_one_or_none()
        dossier = (
            await session.execute(select(Dossier).where(Dossier.id == dossier_id).with_for_update())
        ).scalar_one_or_none()
        replay = await existing_request()
        if replay is not None:
            return replay
        if contact is None or dossier is None or dossier.contact_id != contact_id:
            raise NotificationRequestConflictError("Contact ou dossier incompatible")
        status = (
            dossier.statut.value if isinstance(dossier.statut, DossierStatut) else dossier.statut
        )
        if status not in MANUAL_ALLOWED_STATUSES[event_type]:
            raise NotificationRequestConflictError("Statut du dossier incompatible")
        try:
            transition_id = await current_status_transition(session, dossier_id, status)
        except StatusTransitionAmbiguousError as exc:
            raise NotificationRequestConflictError("Historique du dossier incohérent") from exc
        # A pending or unknown status is not evidence of consent for proactive
        # institutional messages.
        if contact.opt_in_status != OptInStatus.opted_in:
            raise NotificationRequestConflictError("Consentement indisponible")
        variants = phone_variants(contact.phone)
        if len(variants) != 2:
            raise NotificationRequestConflictError("Destinataire indisponible")
        outstanding = await session.scalar(
            select(NotificationOutboxEvent.id)
            .where(
                NotificationOutboxEvent.tenant_id == tenant.id,
                NotificationOutboxEvent.dossier_id == dossier_id,
                or_(
                    NotificationOutboxEvent.state.in_(
                        ["pending", "processing", "uncertain", "follow_up"]
                    ),
                    and_(
                        NotificationOutboxEvent.event_type == event_type.value,
                        NotificationOutboxEvent.expected_status == status,
                        NotificationOutboxEvent.status_transition_id.is_not_distinct_from(
                            transition_id
                        ),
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
            raise NotificationRequestConflictError(
                "Une notification similaire est en attente ou à examiner"
            )
        context = await TenantResolver._build_context(current, session=session)
        config = context.whatsapp_config or {}
        channel = config.get("phone_number_id", "")
        overrides = config.get("notification_templates") or {}
        template = (
            overrides.get(event_type.value, _EVENT_TEMPLATE_MAP[event_type])
            if isinstance(overrides, dict)
            else ""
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
            raise NotificationRequestConflictError("Canal ou modèle indisponible")
        fingerprint = await cipher.whatsapp_sender_fingerprint(
            tenant_id=tenant.id,
            channel_id=channel,
            sender_id=variants[0],
            session=session,
        )
        event_id = uuid.uuid4()
        result = (
            await session.execute(
                insert(NotificationOutboxEvent)
                .values(
                    id=event_id,
                    tenant_id=tenant.id,
                    request_key=request_key,
                    actor_id=actor_id,
                    contact_id=contact_id,
                    dossier_id=dossier_id,
                    status_transition_id=transition_id,
                    event_type=event_type.value,
                    expected_status=status,
                    phone_number_id=channel,
                    recipient_fingerprint=fingerprint,
                    template_name=template,
                )
                .on_conflict_do_nothing(index_elements=["tenant_id", "request_key"])
                .returning(NotificationOutboxEvent.id)
            )
        ).scalar_one_or_none()
        if result is None:
            replay = await existing_request()
            if replay is None:
                raise NotificationRequestConflictError("Référence de demande indisponible")
            return replay
        session.add(
            AuditLog(
                tenant_slug=tenant.slug,
                user_id=actor_id,
                user_type="admin",
                action="notif_queued",
                resource_type="notification_request",
                resource_id=str(event_id),
                details={"event_type": event_type.value},
            )
        )
        await session.commit()
        return RegisteredNotification(event_id, "pending", True)
