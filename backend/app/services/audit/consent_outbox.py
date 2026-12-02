"""Prototype durable consent audit delivery. Not scheduled in production."""
from sqlalchemy import select

from app.core.database import get_session_factory
from app.models.audit import AuditLog
from app.models.consent_audit_outbox import ConsentAuditOutbox


async def deliver_consent_audits(batch_size: int = 50) -> int:
    """Insert audit and remove each queue row in one database transaction.

    A failure or crash before commit leaves both untouched. A transaction may
    be retried; no external side effects happen between insert and delete.
    """
    if not 1 <= batch_size <= 100:
        raise ValueError("batch_size must be between 1 and 100")
    async with get_session_factory()() as session:
        async with session.begin():
            events = (await session.execute(
                select(ConsentAuditOutbox).order_by(ConsentAuditOutbox.sequence)
                .limit(batch_size).with_for_update(skip_locked=True)
            )).scalars().all()
            for event in events:
                session.add(AuditLog(
                    id=event.id, tenant_slug=event.tenant_slug, user_id=event.actor_id,
                    user_type=event.user_type, action="opt_in_change", resource_type="contact",
                    resource_id=str(event.contact_id),
                    details={**event.details, "occurred_at": event.occurred_at.isoformat(),
                             "outbox_sequence": event.sequence},
                ))
                await session.delete(event)
            await session.flush()
        return len(events)
