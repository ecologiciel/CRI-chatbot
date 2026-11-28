"""Conservative, institution-serialized claims for staged import requests."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.admin import Admin
from app.models.audit import AuditLog
from app.models.dossier_import_request import DossierImportRequest
from app.models.enums import AdminRole, TenantStatus
from app.models.tenant import Tenant


@dataclass(frozen=True, slots=True)
class ImportClaim:
    id: uuid.UUID
    tenant_id: uuid.UUID
    token: uuid.UUID
    sync_log_id: uuid.UUID


async def claim_next_import(
    session: AsyncSession, *, lease_seconds: int = 900
) -> ImportClaim | None:
    """Claim one queued request; unresolved work blocks its institution."""
    if not 60 <= lease_seconds <= 3600:
        raise ValueError("Invalid import lease")
    other = aliased(DossierImportRequest)
    row = (
        await session.execute(
            select(DossierImportRequest.id, Tenant.id, Tenant.slug)
            .join(Tenant, Tenant.id == DossierImportRequest.tenant_id)
            .where(
                Tenant.status == TenantStatus.active,
                DossierImportRequest.state == "queued",
                DossierImportRequest.attempts < 3,
                ~exists(
                    select(1).where(
                        other.tenant_id == Tenant.id, other.state.in_(["processing", "review"])
                    )
                ),
            )
            .order_by(DossierImportRequest.created_at, DossierImportRequest.id)
            .with_for_update(of=Tenant, skip_locked=True)
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    request_id, tenant_id, slug = row
    # The tenant lock may have been acquired after the selection snapshot.
    # Recheck in a fresh READ COMMITTED statement before locking the request.
    blocked = await session.scalar(
        select(
            exists().where(
                DossierImportRequest.tenant_id == tenant_id,
                DossierImportRequest.state.in_(["processing", "review"]),
            )
        )
    )
    if blocked:
        return None
    event = (
        await session.execute(
            select(DossierImportRequest)
            .where(
                DossierImportRequest.id == request_id,
                DossierImportRequest.tenant_id == tenant_id,
                DossierImportRequest.state == "queued",
                DossierImportRequest.attempts < 3,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if event is None:
        return None
    actor = (
        await session.execute(
            select(Admin).where(Admin.id == event.actor_id).with_for_update(read=True)
        )
    ).scalar_one_or_none()
    if (
        actor is None
        or not actor.is_active
        or actor.role not in {AdminRole.super_admin, AdminRole.admin_tenant}
        or (actor.role != AdminRole.super_admin and actor.tenant_id != tenant_id)
    ):
        event.state = "review"
        event.outcome_code = "actor_unavailable"
        event.updated_at = func.clock_timestamp()
        session.add(
            AuditLog(
                tenant_slug=slug,
                user_type="system",
                action="import_review",
                resource_type="dossier_import",
                resource_id=str(event.id),
            )
        )
        await session.flush()
        return None
    token, sync_id = uuid.uuid4(), uuid.uuid4()
    event.state, event.lease_token, event.sync_log_id = "processing", token, sync_id
    event.lease_until = func.clock_timestamp() + timedelta(seconds=lease_seconds)
    event.attempts += 1
    event.updated_at = func.clock_timestamp()
    session.add(
        AuditLog(
            tenant_slug=slug,
            user_type="system",
            action="import_claim",
            resource_type="dossier_import",
            resource_id=str(event.id),
        )
    )
    await session.flush()
    return ImportClaim(event.id, tenant_id, token, sync_id)


async def quarantine_expired_imports(session: AsyncSession, *, limit: int = 100) -> int:
    """An expired job has an unknown outcome and is never retried blindly."""
    if not 1 <= limit <= 500:
        raise ValueError("Invalid import quarantine batch")
    rows = (
        await session.execute(
            select(DossierImportRequest.id, Tenant.slug)
            .join(Tenant, Tenant.id == DossierImportRequest.tenant_id)
            .where(
                DossierImportRequest.state == "processing",
                DossierImportRequest.lease_until <= func.clock_timestamp(),
            )
            .order_by(DossierImportRequest.lease_until, DossierImportRequest.id)
            .with_for_update(of=DossierImportRequest, skip_locked=True)
            .limit(limit)
        )
    ).all()
    if not rows:
        return 0
    await session.execute(
        update(DossierImportRequest)
        .where(
            DossierImportRequest.id.in_([row.id for row in rows]),
            DossierImportRequest.state == "processing",
        )
        .values(
            state="review",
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
                action="import_expired",
                resource_type="dossier_import",
                resource_id=str(row.id),
            )
        )
    await session.flush()
    return len(rows)
