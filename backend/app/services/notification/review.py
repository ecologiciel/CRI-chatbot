"""Record human declarations about uncertain notifications, without sending."""

from __future__ import annotations

import uuid
from typing import Literal

from sqlalchemy import func, select

from app.core.database import get_session_factory
from app.core.tenant import TenantContext
from app.core.tenant_lifecycle import lock_active_tenant
from app.models.admin import Admin
from app.models.audit import AuditLog
from app.models.enums import AdminRole, TenantStatus
from app.models.notification_outbox import NotificationOutboxEvent
from app.models.tenant import Tenant
from app.services.notification.outbox import NotificationRequestConflictError

ReviewDecision = Literal["confirmed_delivered", "confirmed_not_sent", "unknown_no_retry"]


async def review_notification(
    tenant: TenantContext,
    event_id: uuid.UUID,
    reviewer_id: uuid.UUID,
    *,
    action: Literal["follow_up", "resolve"],
    decision: ReviewDecision | None = None,
) -> str:
    """Audit a review declaration; this is neither proof nor permission to resend."""
    decisions = {"confirmed_delivered", "confirmed_not_sent", "unknown_no_retry"}
    if (
        action not in {"follow_up", "resolve"}
        or (action == "follow_up" and decision is not None)
        or (action == "resolve" and decision not in decisions)
    ):
        raise ValueError("Invalid review decision")
    async with get_session_factory()() as session:
        await lock_active_tenant(session, tenant)
        current = await session.scalar(
            select(Tenant.id)
            .where(
                Tenant.id == tenant.id,
                Tenant.slug == tenant.slug,
                Tenant.status == TenantStatus.active,
            )
            .with_for_update(read=True)
        )
        reviewer = (
            await session.execute(
                select(Admin).where(Admin.id == reviewer_id).with_for_update(read=True)
            )
        ).scalar_one_or_none()
        if (
            current is None
            or reviewer is None
            or not reviewer.is_active
            or reviewer.role
            not in {AdminRole.super_admin, AdminRole.admin_tenant, AdminRole.supervisor}
            or (reviewer.role != AdminRole.super_admin and reviewer.tenant_id != tenant.id)
        ):
            raise NotificationRequestConflictError("Examinateur ou institution indisponible")
        event = (
            await session.execute(
                select(NotificationOutboxEvent)
                .where(
                    NotificationOutboxEvent.id == event_id,
                    NotificationOutboxEvent.tenant_id == tenant.id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if event is None:
            raise NotificationRequestConflictError("Demande introuvable")
        allowed = {"uncertain"} if action == "follow_up" else {"uncertain", "follow_up"}
        if event.state not in allowed:
            raise NotificationRequestConflictError("État de la demande modifié")
        previous = event.state
        event.state = "follow_up" if action == "follow_up" else "resolved"
        if action == "resolve":
            event.review_decision, event.reviewed_by = decision, reviewer_id
            event.reviewed_at = func.clock_timestamp()
        event.updated_at = func.clock_timestamp()
        session.add(
            AuditLog(
                tenant_slug=tenant.slug,
                user_id=reviewer_id,
                user_type="admin",
                action="notif_review",
                resource_type="notification_request",
                resource_id=str(event.id),
                details={"previous_state": previous, "action": action, "decision": decision},
            )
        )
        await session.commit()
        return event.state
