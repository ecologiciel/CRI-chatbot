"""Read a consent reason only within its tenant and audit the access."""
import uuid

from sqlalchemy import select

from app.core.exceptions import CRIDecryptionError, ResourceNotFoundError
from app.core.tenant import TenantContext
from app.models.audit import AuditLog
from app.models.contact import Contact
from app.models.consent_audit_outbox import ConsentAuditOutbox
from app.services.audit.consent_outbox import REASON_PURPOSE, get_consent_reason_cipher
from app.services.crypto.versioned_envelope import VersionedEnvelope

_STATUSES = {"pending", "opted_in", "opted_out"}
_LIMIT = 50


async def list_consent_audits(tenant: TenantContext, contact_id: uuid.UUID) -> dict:
    """List recent modern records without returning ciphertext or plaintext.

    Legacy rows lack an immutable tenant ID and cannot safely be attributed
    after slug reuse. The two queries use read-committed snapshots; a delivery
    racing the list can temporarily disappear and will appear after refresh.
    """
    async with tenant.db_session() as session:
        exists = await session.scalar(select(Contact.id).where(Contact.id == contact_id))
        if exists is None:
            raise ResourceNotFoundError("Contact introuvable")
        pending = (await session.execute(select(
            ConsentAuditOutbox.id, ConsentAuditOutbox.occurred_at, ConsentAuditOutbox.reason_state,
            ConsentAuditOutbox.details["previous_status"].as_string(),
            ConsentAuditOutbox.details["new_status"].as_string(),
        ).where(ConsentAuditOutbox.tenant_id == tenant.id, ConsentAuditOutbox.contact_id == contact_id)
          .order_by(ConsentAuditOutbox.sequence.desc()).limit(_LIMIT + 1))).all()
        recorded = (await session.execute(select(
            AuditLog.id, AuditLog.created_at, AuditLog.details["reason_state"].as_string(),
            AuditLog.details["previous_status"].as_string(), AuditLog.details["new_status"].as_string(),
        ).where(
            AuditLog.tenant_slug == tenant.slug, AuditLog.resource_id == str(contact_id),
            AuditLog.action == "opt_in_change", AuditLog.resource_type == "contact",
            AuditLog.details["reason_tenant_id"].as_string() == str(tenant.id),
        ).order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(_LIMIT + 1))).all()
    items = {}
    for state, rows in (("pending", pending), ("recorded", recorded)):
        for event_id, timestamp, reason_state, previous, new in rows:
            items[event_id] = {
                "id": event_id, "timestamp": timestamp, "audit_state": state,
                "reason_state": reason_state if reason_state in {"encrypted", "key_unavailable"} else "unavailable",
                "previous_status": previous if previous in _STATUSES else None,
                "new_status": new if new in _STATUSES else None,
            }
    ordered = sorted(items.values(), key=lambda item: (item["timestamp"], str(item["id"])), reverse=True)
    return {"items": ordered[:_LIMIT], "truncated": len(ordered) > _LIMIT or len(pending) > _LIMIT or len(recorded) > _LIMIT}


async def read_consent_reason(tenant: TenantContext, contact_id: uuid.UUID,
                              audit_id: uuid.UUID, actor_id: uuid.UUID) -> str:
    """Return plaintext only after the access audit commits successfully.

    The caller must authorize the actor for the tenant. No legacy plaintext
    reasons or queued-but-undelivered intentions are exposed by this path.
    """
    async with tenant.db_session() as session:
        row = (await session.execute(select(AuditLog).where(
            AuditLog.id == audit_id, AuditLog.tenant_slug == tenant.slug,
            AuditLog.action == "opt_in_change", AuditLog.resource_type == "contact",
            AuditLog.resource_id == str(contact_id),
        ))).scalar_one_or_none()
        if row is None:
            raise ResourceNotFoundError("Motif d'audit introuvable")
        details = row.details if isinstance(row.details, dict) else {}
        if (details.get("reason_state") != "encrypted"
                or details.get("reason_tenant_id") != str(tenant.id)
                or details.get("reason_purpose") != REASON_PURPOSE
                or type(details.get("reason_key_version")) is not int
                or not isinstance(details.get("reason_ciphertext"), str)):
            raise ResourceNotFoundError("Motif chiffré indisponible")
        try:
            plaintext = await get_consent_reason_cipher().decrypt(
                VersionedEnvelope(version=details["reason_key_version"], ciphertext=details["reason_ciphertext"]),
                tenant_id=tenant.id, purpose=REASON_PURPOSE, record_id=audit_id, session=session,
            )
            reason = plaintext.decode("utf-8")
        except (CRIDecryptionError, UnicodeDecodeError, ValueError):
            raise CRIDecryptionError("Motif chiffré indisponible") from None
        session.add(AuditLog(
            tenant_slug=tenant.slug, user_id=actor_id, user_type="admin",
            action="consent_reason_read", resource_type="contact", resource_id=str(contact_id),
            details={"consent_audit_id": str(audit_id)},
        ))
        await session.flush()
    return reason
