"""Audited reconciliation of uncertain dossier imports without replaying them."""

from __future__ import annotations

import uuid
from typing import Literal

from sqlalchemy import func, select

from app.core.database import get_session_factory, set_tenant_search_path
from app.core.tenant import TenantContext
from app.core.tenant_lifecycle import lock_active_tenant
from app.models.admin import Admin
from app.models.audit import AuditLog
from app.models.dossier_import_request import DossierImportRequest
from app.models.enums import AdminRole, SyncStatus, TenantStatus
from app.models.sync import SyncLog
from app.models.tenant import Tenant


class ImportReviewConflictError(ValueError):
    """The request, evidence or reviewer's authority is no longer valid."""


async def review_import(
    tenant: TenantContext,
    event_id: uuid.UUID,
    reviewer_id: uuid.UUID,
    action: Literal["verify_completed", "close_unconfirmed"],
) -> str:
    """Verify a committed journal or close an unknown outcome; never enqueue."""
    if action not in {"verify_completed", "close_unconfirmed"}:
        raise ImportReviewConflictError("Décision invalide")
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
        reviewer = await session.scalar(
            select(Admin).where(Admin.id == reviewer_id).with_for_update(read=True)
        )
        if (
            current is None
            or reviewer is None
            or not reviewer.is_active
            or reviewer.role not in {AdminRole.super_admin, AdminRole.admin_tenant}
            or (reviewer.role != AdminRole.super_admin and reviewer.tenant_id != tenant.id)
        ):
            raise ImportReviewConflictError("Institution ou administrateur indisponible")
        event = await session.scalar(
            select(DossierImportRequest)
            .where(
                DossierImportRequest.id == event_id,
                DossierImportRequest.tenant_id == tenant.id,
            )
            .with_for_update()
        )
        if event is None or event.state != "review":
            raise ImportReviewConflictError("Demande indisponible ou déjà traitée")
        if action == "verify_completed":
            if event.sync_log_id is None or event.execution_started_at is None:
                raise ImportReviewConflictError("Journal d'import terminé introuvable")
            session.sync_session.info["tenant_schema"] = tenant.db_schema
            await set_tenant_search_path(session, tenant.db_schema)
            journal = await session.scalar(
                select(SyncLog).where(SyncLog.id == event.sync_log_id).with_for_update(read=True)
            )
            if (
                journal is None
                or journal.status != SyncStatus.completed
                or journal.file_hash != event.file_sha256
                or journal.file_name != event.object_key.rsplit("/", 1)[-1]
                or journal.triggered_by != event.actor_id
            ):
                raise ImportReviewConflictError("Journal d'import terminé non vérifié")
            event.state = "completed"
            event.outcome_code = (
                "duplicate"
                if (journal.error_details or {}).get("skipped") == "duplicate hash"
                else "imported"
            )
        else:
            event.state = "canceled"
            event.outcome_code = "closed_unconfirmed"
        event.updated_at = func.clock_timestamp()
        session.add(
            AuditLog(
                tenant_slug=tenant.slug,
                user_id=reviewer_id,
                user_type="admin",
                action="import_reviewed",
                resource_type="dossier_import",
                resource_id=str(event.id),
                details={"decision": action, "outcome": event.outcome_code},
            )
        )
        await session.commit()
        return event.state
