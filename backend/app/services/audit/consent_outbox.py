"""Prototype durable consent audit delivery. Not scheduled in production."""
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update

from app.core.config import get_settings
from app.core.database import get_session_factory
from app.models.audit import AuditLog
from app.models.consent_audit_outbox import ConsentAuditOutbox
from app.services.crypto.versioned_envelope import VersionedEnvelopeService

REASON_PURPOSE = "consent_audit_reason"


def get_consent_reason_cipher() -> VersionedEnvelopeService:
    return VersionedEnvelopeService(get_session_factory(), get_settings().kms_master_key)


def _audit_entry(event: ConsentAuditOutbox) -> AuditLog:
    return AuditLog(
        id=event.id, tenant_slug=event.tenant_slug, user_id=event.actor_id,
        user_type=event.user_type, action="opt_in_change", resource_type="contact",
        resource_id=str(event.contact_id),
        details={**event.details, "occurred_at": event.occurred_at.isoformat(),
                 "outbox_sequence": event.sequence, "reason_state": event.reason_state,
                 "reason_ciphertext": event.reason_ciphertext, "reason_key_version": event.reason_key_version,
                 "reason_purpose": REASON_PURPOSE, "reason_tenant_id": str(event.tenant_id)},
    )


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
                session.add(_audit_entry(event))
                await session.delete(event)
            await session.flush()
        return len(events)


async def deliver_next_consent_audit() -> str:
    """Deliver one due audit or defer a failed one without blocking the queue.

    Savepoint failure defers only that event; a lost DB connection aborts the
    transaction and the durable row remains. No exception text is persisted.
    """
    async with get_session_factory()() as session:
        async with session.begin():
            event = (await session.execute(
                select(ConsentAuditOutbox)
                .where(ConsentAuditOutbox.next_attempt_at <= func.now())
                .order_by(ConsentAuditOutbox.sequence).limit(1)
                .with_for_update(skip_locked=True)
            )).scalar_one_or_none()
            if event is None:
                return "idle"
            event_id, failures = event.id, event.failure_count
            try:
                async with session.begin_nested():
                    session.add(_audit_entry(event))
                    await session.delete(event)
                    await session.flush()
            except Exception as exc:
                # Back off one minute initially, capped at one hour. Avoid
                # computing huge exponentials for persistently failing rows.
                delay = min(3600, 60 * (2 ** min(failures, 6)))
                await session.execute(
                    update(ConsentAuditOutbox).where(ConsentAuditOutbox.id == event_id).values(
                        failure_count=failures + 1,
                        next_attempt_at=datetime.now(UTC) + timedelta(seconds=delay),
                        last_error_type=type(exc).__name__[:100],
                    )
                )
                return "deferred"
            return "delivered"
