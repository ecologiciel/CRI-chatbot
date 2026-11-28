"""Conservative, institution-serialized claims for staged import requests."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.database import set_tenant_search_path
from app.core.tenant import TenantContext
from app.core.tenant_lifecycle import lock_active_tenant
from app.models.admin import Admin
from app.models.audit import AuditLog
from app.models.dossier_import_request import DossierImportRequest
from app.models.enums import AdminRole, SyncStatus, TenantStatus
from app.models.sync import SyncLog
from app.models.tenant import Tenant


@dataclass(frozen=True, slots=True)
class ImportClaim:
    id: uuid.UUID
    tenant_id: uuid.UUID
    token: uuid.UUID
    sync_log_id: uuid.UUID


class ImportClaimLostError(RuntimeError):
    """The claim was consumed, expired or is no longer authorized."""


@dataclass(frozen=True, slots=True)
class ImportExecution:
    tenant: TenantContext
    actor_id: uuid.UUID
    object_key: str
    file_sha256: str
    file_size: int
    sync_config_id: uuid.UUID | None
    column_mapping_snapshot: dict | None


async def reserve_import_execution(
    session: AsyncSession, claim: ImportClaim, *, minimum_seconds: int = 660
) -> ImportExecution:
    """Atomically consume a claim before executing; never permit a replay."""
    if not 1 <= minimum_seconds <= 3600:
        raise ValueError("Invalid execution margin")
    snapshot = (
        await session.execute(
            select(DossierImportRequest, Tenant)
            .join(Tenant, Tenant.id == DossierImportRequest.tenant_id)
            .where(
                DossierImportRequest.id == claim.id,
                DossierImportRequest.tenant_id == claim.tenant_id,
            )
        )
    ).one_or_none()
    if snapshot is None:
        raise ImportClaimLostError("Import unavailable")
    request, tenant_row = snapshot
    tenant = TenantContext(
        tenant_row.id, tenant_row.slug, tenant_row.name, tenant_row.status.value, None
    )
    await lock_active_tenant(session, tenant)
    tenant_row = (
        await session.execute(
            select(Tenant)
            .where(Tenant.id == claim.tenant_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    actor = (
        await session.execute(
            select(Admin).where(Admin.id == request.actor_id).with_for_update(read=True)
        )
    ).scalar_one_or_none()
    if (
        tenant_row is None
        or tenant_row.status != TenantStatus.active
        or actor is None
        or not actor.is_active
        or actor.role not in {AdminRole.super_admin, AdminRole.admin_tenant}
        or (actor.role != AdminRole.super_admin and actor.tenant_id != claim.tenant_id)
    ):
        raise ImportClaimLostError("Import authorization changed")
    reserved = (
        await session.execute(
            update(DossierImportRequest)
            .where(
                DossierImportRequest.id == claim.id,
                DossierImportRequest.tenant_id == claim.tenant_id,
                DossierImportRequest.state == "processing",
                DossierImportRequest.lease_token == claim.token,
                DossierImportRequest.sync_log_id == claim.sync_log_id,
                DossierImportRequest.execution_started_at.is_(None),
                DossierImportRequest.lease_until
                > func.clock_timestamp() + timedelta(seconds=minimum_seconds),
            )
            .values(execution_started_at=func.clock_timestamp(), updated_at=func.clock_timestamp())
            .returning(
                DossierImportRequest.actor_id,
                DossierImportRequest.object_key,
                DossierImportRequest.file_sha256,
                DossierImportRequest.file_size,
                DossierImportRequest.sync_config_id,
                DossierImportRequest.column_mapping_snapshot,
            )
        )
    ).one_or_none()
    if reserved is None:
        raise ImportClaimLostError("Import attempt unavailable")
    session.add(
        AuditLog(
            tenant_slug=tenant.slug,
            user_type="system",
            action="import_started",
            resource_type="dossier_import",
            resource_id=str(claim.id),
        )
    )
    await session.flush()
    return ImportExecution(
        tenant,
        reserved.actor_id,
        reserved.object_key,
        reserved.file_sha256,
        reserved.file_size,
        reserved.sync_config_id,
        reserved.column_mapping_snapshot,
    )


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


async def quarantine_stale_uploads(session: AsyncSession, *, limit: int = 100) -> int:
    """Stop abandoned uploads without assuming whether their object exists."""
    if not 1 <= limit <= 500:
        raise ValueError("Invalid upload quarantine batch")
    rows = (
        await session.execute(
            select(DossierImportRequest, Tenant.slug)
            .join(Tenant, Tenant.id == DossierImportRequest.tenant_id)
            .where(
                DossierImportRequest.state == "uploading",
                DossierImportRequest.updated_at < func.clock_timestamp() - timedelta(minutes=30),
            )
            .order_by(DossierImportRequest.updated_at, DossierImportRequest.id)
            .with_for_update(of=DossierImportRequest, skip_locked=True)
            .limit(limit)
        )
    ).all()
    for event, slug in rows:
        event.state = "review"
        event.outcome_code = "upload_unconfirmed"
        event.updated_at = func.clock_timestamp()
        session.add(
            AuditLog(
                tenant_slug=slug,
                user_type="system",
                action="import_upload_stale",
                resource_type="dossier_import",
                resource_id=str(event.id),
            )
        )
    await session.flush()
    return len(rows)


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


async def quarantine_import_claim(session: AsyncSession, claim: ImportClaim) -> None:
    """Place a failed or uncertain claimed execution in review, with audit."""
    result = (
        await session.execute(
            update(DossierImportRequest)
            .where(
                DossierImportRequest.id == claim.id,
                DossierImportRequest.tenant_id == claim.tenant_id,
                DossierImportRequest.state == "processing",
                DossierImportRequest.lease_token == claim.token,
                DossierImportRequest.sync_log_id == claim.sync_log_id,
                DossierImportRequest.lease_until > func.clock_timestamp(),
            )
            .values(
                state="review",
                outcome_code="execution_unconfirmed",
                lease_token=None,
                lease_until=None,
                updated_at=func.clock_timestamp(),
            )
            .returning(DossierImportRequest.id)
        )
    ).scalar_one_or_none()
    if result is None:
        raise ImportClaimLostError("Import claim unavailable")
    slug = await session.scalar(select(Tenant.slug).where(Tenant.id == claim.tenant_id))
    if slug is None:
        raise ImportClaimLostError("Institution unavailable")
    session.add(
        AuditLog(
            tenant_slug=slug,
            user_type="system",
            action="import_review",
            resource_type="dossier_import",
            resource_id=str(claim.id),
        )
    )
    await session.flush()


async def finalize_import_from_journal(session: AsyncSession, claim: ImportClaim) -> str:
    """Finalize only from the matching, completed tenant journal entry."""
    tenant_row = (
        await session.execute(select(Tenant).where(Tenant.id == claim.tenant_id))
    ).scalar_one_or_none()
    if tenant_row is None:
        raise ImportClaimLostError("Institution unavailable")
    tenant = TenantContext(
        tenant_row.id, tenant_row.slug, tenant_row.name, tenant_row.status.value, None
    )
    await lock_active_tenant(session, tenant)
    event = (
        await session.execute(
            select(DossierImportRequest)
            .where(
                DossierImportRequest.id == claim.id,
                DossierImportRequest.tenant_id == claim.tenant_id,
                DossierImportRequest.state == "processing",
                DossierImportRequest.lease_token == claim.token,
                DossierImportRequest.sync_log_id == claim.sync_log_id,
                DossierImportRequest.execution_started_at.is_not(None),
                DossierImportRequest.lease_until > func.clock_timestamp(),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if event is None:
        raise ImportClaimLostError("Import claim unavailable")
    session.sync_session.info["tenant_schema"] = tenant.db_schema
    await set_tenant_search_path(session, tenant.db_schema)
    log = (
        await session.execute(
            select(SyncLog).where(SyncLog.id == claim.sync_log_id).with_for_update(read=True)
        )
    ).scalar_one_or_none()
    if (
        log is None
        or log.status != SyncStatus.completed
        or log.file_hash != event.file_sha256
        or log.file_name != event.object_key.rsplit("/", 1)[-1]
        or log.triggered_by != event.actor_id
    ):
        raise ImportClaimLostError("Completed import journal not verified")
    event.state = "completed"
    event.outcome_code = (
        "duplicate" if (log.error_details or {}).get("skipped") == "duplicate hash" else "imported"
    )
    event.lease_token = None
    event.lease_until = None
    event.updated_at = func.clock_timestamp()
    session.add(
        AuditLog(
            tenant_slug=tenant.slug,
            user_type="system",
            action="import_completed",
            resource_type="dossier_import",
            resource_id=str(event.id),
            details={"outcome": event.outcome_code},
        )
    )
    await session.flush()
    return event.state
