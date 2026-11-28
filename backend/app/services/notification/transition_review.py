"""Audited human decisions for status changes that require attention."""

from __future__ import annotations

import uuid
from typing import Literal

from sqlalchemy import select

from app.core.database import get_session_factory
from app.core.tenant import TenantContext
from app.core.tenant_lifecycle import lock_active_tenant
from app.models.admin import Admin
from app.models.audit import AuditLog
from app.models.enums import AdminRole
from app.models.notification_transition import NotificationTransition
from app.services.notification.outbox import NotificationRequestConflictError


async def review_transition(
    tenant: TenantContext,
    event_id: uuid.UUID,
    reviewer_id: uuid.UUID,
    *,
    action: Literal["retry", "dismiss"],
) -> str:
    """Retry rechecks all conditions later; dismiss never sends a message."""
    if action not in {"retry", "dismiss"}:
        raise ValueError("Invalid transition review decision")
    async with get_session_factory()() as session:
        await lock_active_tenant(session, tenant)
        reviewer = (
            await session.execute(
                select(Admin).where(Admin.id == reviewer_id).with_for_update(read=True)
            )
        ).scalar_one_or_none()
        if (
            reviewer is None
            or not reviewer.is_active
            or reviewer.role
            not in {AdminRole.super_admin, AdminRole.admin_tenant, AdminRole.supervisor}
            or (reviewer.role != AdminRole.super_admin and reviewer.tenant_id != tenant.id)
        ):
            raise NotificationRequestConflictError("Examinateur non autorisé")
        event = (
            await session.execute(
                select(NotificationTransition)
                .where(
                    NotificationTransition.id == event_id,
                    NotificationTransition.tenant_id == tenant.id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if event is None or event.state != "review":
            raise NotificationRequestConflictError("État de l'événement modifié")
        previous_reason = event.reason_code
        event.state = "pending" if action == "retry" else "skipped"
        event.reason_code = "review_retry" if action == "retry" else "review_dismissed"
        event.failure_count = 0
        event.retry_after = None
        session.add(
            AuditLog(
                tenant_slug=tenant.slug,
                user_id=reviewer_id,
                user_type="admin",
                action="notif_trans_review",
                resource_type="notification_transition",
                resource_id=str(event.id),
                details={"action": action, "previous_reason": previous_reason},
            )
        )
        await session.commit()
        return event.state
