"""Staged single-attempt notification claims; no provider sends here."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.audit import AuditLog
from app.models.notification_outbox import NotificationOutboxEvent
from app.models.tenant import Tenant

_UNRESOLVED = ("pending", "processing", "uncertain", "follow_up")


class NotificationLeaseLostError(RuntimeError):
    """A claim expired, changed owner, or was already finalized."""


@dataclass(frozen=True, slots=True)
class NotificationClaim:
    id: uuid.UUID
    tenant_id: uuid.UUID
    token: uuid.UUID


async def record_provider_acceptance(
    session: AsyncSession, claim: NotificationClaim, *, provider_message_id: str
) -> None:
    """Record provider acceptance and its audit atomically, not delivery."""
    if (
        not isinstance(provider_message_id, str)
        or not provider_message_id.strip()
        or len(provider_message_id) > 255
    ):
        raise ValueError("Invalid provider message identifier")
    result = (
        await session.execute(
            update(NotificationOutboxEvent)
            .where(
                NotificationOutboxEvent.id == claim.id,
                NotificationOutboxEvent.tenant_id == claim.tenant_id,
                NotificationOutboxEvent.state == "processing",
                NotificationOutboxEvent.lease_token == claim.token,
                NotificationOutboxEvent.lease_until > func.clock_timestamp(),
            )
            .values(
                state="accepted",
                provider_message_id=provider_message_id,
                outcome_code="provider_accepted",
                lease_token=None,
                lease_until=None,
                updated_at=func.clock_timestamp(),
            )
            .returning(NotificationOutboxEvent.id)
        )
    ).scalar_one_or_none()
    if result is None:
        raise NotificationLeaseLostError("Notification lease unavailable")
    slug = await session.scalar(select(Tenant.slug).where(Tenant.id == claim.tenant_id))
    if slug is None:
        raise NotificationLeaseLostError("Institution unavailable")
    session.add(
        AuditLog(
            tenant_slug=slug,
            user_type="system",
            action="notif_accepted",
            resource_type="notification_request",
            resource_id=str(claim.id),
        )
    )
    await session.flush()


async def claim_next_notification(
    session: AsyncSession, *, lease_seconds: int = 120
) -> NotificationClaim | None:
    if not 10 <= lease_seconds <= 900:
        raise ValueError("Invalid notification lease")
    earlier = aliased(NotificationOutboxEvent)
    event = NotificationOutboxEvent
    row = (
        await session.execute(
            select(event)
            .where(
                event.state == "pending",
                event.attempts == 0,
                ~exists(
                    select(1).where(
                        earlier.tenant_id == event.tenant_id,
                        earlier.dossier_id == event.dossier_id,
                        earlier.sequence < event.sequence,
                        earlier.state.in_(_UNRESOLVED),
                    )
                ),
            )
            .order_by(event.sequence)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    token = uuid.uuid4()
    row.state, row.attempts, row.lease_token = "processing", 1, token
    row.lease_until = func.clock_timestamp() + timedelta(seconds=lease_seconds)
    row.updated_at = func.clock_timestamp()
    await session.flush()
    return NotificationClaim(row.id, row.tenant_id, token)


async def quarantine_notification(
    session: AsyncSession,
    claim: NotificationClaim,
    *,
    precondition_failed: bool = False,
    precondition_code: str | None = None,
) -> None:
    """Record an uncertain result and audit together; never schedule a retry."""
    if precondition_code not in {None, "legacy_backlog", "legacy_queue_unavailable"}:
        raise ValueError("Invalid notification precondition")
    result = (
        await session.execute(
            update(NotificationOutboxEvent)
            .where(
                NotificationOutboxEvent.id == claim.id,
                NotificationOutboxEvent.tenant_id == claim.tenant_id,
                NotificationOutboxEvent.state == "processing",
                NotificationOutboxEvent.lease_token == claim.token,
                NotificationOutboxEvent.lease_until > func.clock_timestamp(),
            )
            .values(
                state="uncertain",
                outcome_code=precondition_code
                or ("precondition_changed" if precondition_failed else "provider_unconfirmed"),
                provider_message_id=None,
                lease_token=None,
                lease_until=None,
                updated_at=func.clock_timestamp(),
            )
            .returning(NotificationOutboxEvent.id)
        )
    ).scalar_one_or_none()
    if result is None:
        raise NotificationLeaseLostError("Notification lease unavailable")
    slug = await session.scalar(select(Tenant.slug).where(Tenant.id == claim.tenant_id))
    if slug is None:
        raise NotificationLeaseLostError("Institution unavailable")
    session.add(
        AuditLog(
            tenant_slug=slug,
            user_type="system",
            action="notif_uncertain",
            resource_type="notification_request",
            resource_id=str(claim.id),
            details={"reason": precondition_code} if precondition_code else None,
        )
    )
    await session.flush()


async def quarantine_expired_notifications(session: AsyncSession, *, limit: int = 100) -> int:
    """Expired claims become uncertain; they are never requeued for sending."""
    if not 1 <= limit <= 500:
        raise ValueError("Invalid quarantine batch size")
    rows = (
        await session.execute(
            select(NotificationOutboxEvent.id, Tenant.slug)
            .join(
                Tenant,
                Tenant.id == NotificationOutboxEvent.tenant_id,
            )
            .where(
                NotificationOutboxEvent.state == "processing",
                NotificationOutboxEvent.lease_until <= func.clock_timestamp(),
            )
            .order_by(
                NotificationOutboxEvent.lease_until,
                NotificationOutboxEvent.id,
            )
            .with_for_update(of=NotificationOutboxEvent, skip_locked=True)
            .limit(limit)
        )
    ).all()
    if not rows:
        return 0
    result = await session.execute(
        update(NotificationOutboxEvent)
        .where(
            NotificationOutboxEvent.id.in_([row.id for row in rows]),
            NotificationOutboxEvent.state == "processing",
        )
        .values(
            state="uncertain",
            outcome_code="lease_expired",
            lease_token=None,
            lease_until=None,
            updated_at=func.clock_timestamp(),
        )
    )
    for row in rows:
        session.add(
            AuditLog(
                tenant_slug=row.slug,
                user_type="system",
                action="notif_lease_expired",
                resource_type="notification_request",
                resource_id=str(row.id),
            )
        )
    await session.flush()
    return result.rowcount
