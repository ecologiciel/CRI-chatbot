"""Read a consent reason only within its tenant and audit the access."""
import uuid

from sqlalchemy import select

from app.core.exceptions import CRIDecryptionError, ResourceNotFoundError
from app.core.tenant import TenantContext
from app.models.audit import AuditLog
from app.services.audit.consent_outbox import REASON_PURPOSE, get_consent_reason_cipher
from app.services.crypto.versioned_envelope import VersionedEnvelope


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
