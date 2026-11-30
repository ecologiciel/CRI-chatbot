"""Single-attempt campaign leases. This module does not send messages.

The caller must commit a claim before any external request, and commit the
outcome and audit together. Expired leases are quarantined, never retried.
"""

import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.campaign_outbox import CampaignOutboxEvent as Event
from app.models.tenant import Tenant


class CampaignLeaseLostError(RuntimeError):
    """The lease expired, changed ownership, or was already finalized."""


@dataclass(frozen=True, slots=True)
class CampaignClaim:
    id: uuid.UUID
    tenant_id: uuid.UUID
    token: uuid.UUID


async def claim_next_campaign_event(
    session: AsyncSession, *, lease_seconds: int = 120
) -> CampaignClaim | None:
    if not 10 <= lease_seconds <= 900:
        raise ValueError("Invalid campaign lease duration")
    row = (
        await session.execute(
            select(Event)
            .where(Event.state == "pending", Event.attempts == 0)
            .order_by(Event.sequence)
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
    return CampaignClaim(row.id, row.tenant_id, token)


async def finish_campaign_event(
    session: AsyncSession, claim: CampaignClaim, *, provider_message_id: str | None = None
) -> None:
    """Record provider acceptance or uncertainty; acceptance is not delivery."""
    if provider_message_id is not None and (
        not isinstance(provider_message_id, str)
        or not provider_message_id.strip()
        or len(provider_message_id) > 255
    ):
        raise ValueError("Invalid provider message identifier")
    accepted = provider_message_id is not None
    event_id = (
        await session.execute(
            update(Event)
            .where(
                Event.id == claim.id,
                Event.tenant_id == claim.tenant_id,
                Event.state == "processing",
                Event.lease_token == claim.token,
                Event.lease_until > func.clock_timestamp(),
            )
            .values(
                state="accepted" if accepted else "uncertain",
                provider_message_id=provider_message_id,
                outcome_code="provider_accepted" if accepted else "provider_unconfirmed",
                lease_token=None,
                lease_until=None,
                updated_at=func.clock_timestamp(),
            )
            .returning(Event.id)
        )
    ).scalar_one_or_none()
    if event_id is None:
        raise CampaignLeaseLostError("Campaign lease unavailable")
    slug = await session.scalar(select(Tenant.slug).where(Tenant.id == claim.tenant_id))
    if slug is None:
        raise CampaignLeaseLostError("Institution unavailable")
    session.add(
        AuditLog(
            tenant_slug=slug,
            user_type="system",
            action="campaign_accepted" if accepted else "campaign_uncertain",
            resource_type="campaign_request",
            resource_id=str(event_id),
        )
    )
    await session.flush()


async def reserve_campaign_dispatch(session: AsyncSession, claim: CampaignClaim) -> None:
    """Consume the dispatch right once; commit this before any provider call."""
    event_id = (
        await session.execute(
            update(Event)
            .where(
                Event.id == claim.id,
                Event.tenant_id == claim.tenant_id,
                Event.state == "processing",
                Event.lease_token == claim.token,
                Event.lease_until > func.clock_timestamp(),
                Event.dispatch_started_at.is_(None),
            )
            .values(dispatch_started_at=func.clock_timestamp(), updated_at=func.clock_timestamp())
            .returning(Event.id)
        )
    ).scalar_one_or_none()
    if event_id is None:
        raise CampaignLeaseLostError("Campaign attempt already consumed or lease unavailable")


async def quarantine_expired_campaign_events(session: AsyncSession, *, limit: int = 100) -> int:
    if not 1 <= limit <= 500:
        raise ValueError("Invalid quarantine batch size")
    rows = (
        await session.execute(
            select(Event.id, Tenant.slug)
            .join(Tenant, Tenant.id == Event.tenant_id)
            .where(Event.state == "processing", Event.lease_until <= func.clock_timestamp())
            .order_by(Event.lease_until, Event.id)
            .with_for_update(of=Event, skip_locked=True)
            .limit(limit)
        )
    ).all()
    if not rows:
        return 0
    await session.execute(
        update(Event)
        .where(Event.id.in_([row.id for row in rows]), Event.state == "processing")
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
                action="campaign_uncertain",
                resource_type="campaign_request",
                resource_id=str(row.id),
                details={"reason": "lease_expired"},
            )
        )
    await session.flush()
    return len(rows)
