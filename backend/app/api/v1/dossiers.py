"""Dossier management API — list, detail, import, sync logs, sync configs.

All endpoints are tenant-scoped (resolved via X-Tenant-ID header by TenantMiddleware).
Static routes (/stats, /import, /sync-logs, /sync-configs) are defined BEFORE
/{dossier_id} to avoid FastAPI treating those paths as UUID parameters.

Wave 25A — Phase 3.
"""

from __future__ import annotations

import io
import uuid
from datetime import UTC, date, datetime
from pathlib import PurePosixPath
from typing import Literal

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.core.arq import DOSSIER_IMPORT_HEARTBEAT, DOSSIER_IMPORT_QUEUE, get_arq_pool
from app.core.config import get_settings
from app.core.database import get_session_factory
from app.core.exceptions import ResourceNotFoundError, ValidationError
from app.core.minio import get_minio
from app.core.rbac import require_role
from app.core.redis import get_redis
from app.core.tenant import TenantContext, get_current_tenant
from app.core.uploads import validate_upload_filename
from app.models.dossier import Dossier
from app.models.dossier_import_request import DossierImportRequest
from app.models.enums import AdminRole, DossierStatut, SyncStatus
from app.models.sync import SyncConfig, SyncLog
from app.schemas.auth import AdminTokenPayload
from app.schemas.dossier import (
    DossierDetail,
    DossierFilters,
    DossierList,
    DossierStats,
)
from app.schemas.sync import (
    SyncConfigCreate,
    SyncConfigRead,
    SyncConfigUpdate,
    SyncLogList,
    SyncLogRead,
)
from app.services.dossier.import_intent import (
    ImportIntentConflictError,
    ImportStorageVerificationError,
    resume_durable_upload,
    upload_durable_import,
)
from app.services.dossier.import_review import ImportReviewConflictError, review_import
from app.services.dossier.service import get_dossier_service

logger = structlog.get_logger()

router = APIRouter(prefix="/dossiers", tags=["Dossiers"])

ALLOWED_EXTENSIONS = {".xlsx", ".xls", ".csv"}
MAX_IMPORT_SIZE = 10 * 1024 * 1024  # 10 MB

CONTENT_TYPE_MAP: dict[str, str] = {
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".csv": "text/csv",
}


# ---------------------------------------------------------------------------
# Endpoint 1 — List dossiers (paginated + filters)
# ---------------------------------------------------------------------------


@router.get("", response_model=DossierList)
async def list_dossiers(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    statut: DossierStatut | None = Query(default=None),
    type_projet: str | None = Query(default=None),
    date_depot_from: date | None = Query(default=None),
    date_depot_to: date | None = Query(default=None),
    search: str | None = Query(default=None),
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(
        require_role(AdminRole.super_admin, AdminRole.admin_tenant, AdminRole.supervisor)
    ),
) -> DossierList:
    """List dossiers with pagination and optional filters."""
    filters = DossierFilters(
        statut=statut,
        type_projet=type_projet,
        date_depot_from=date_depot_from,
        date_depot_to=date_depot_to,
        search=search,
    )
    service = get_dossier_service()
    return await service.list_dossiers(tenant, filters=filters, page=page, page_size=page_size)


# ---------------------------------------------------------------------------
# Endpoint 2 — Dossier stats (KPI aggregates)
# ---------------------------------------------------------------------------


@router.get("/stats", response_model=DossierStats)
async def get_dossier_stats(
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(
        require_role(AdminRole.super_admin, AdminRole.admin_tenant, AdminRole.supervisor)
    ),
) -> DossierStats:
    """Get aggregated dossier KPIs for the current tenant."""
    service = get_dossier_service()
    return await service.get_dossier_stats(tenant)


# ---------------------------------------------------------------------------
# Endpoint 3 — Import dossiers (upload file → MinIO → ARQ)
# ---------------------------------------------------------------------------


@router.post("/import", status_code=202)
async def import_dossiers(
    file: UploadFile,
    sync_config_id: uuid.UUID | None = Query(default=None),
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(AdminRole.super_admin, AdminRole.admin_tenant)),
) -> dict:
    """Upload a dossier file and enqueue an import task.

    Stores the file in MinIO and enqueues an ARQ worker task
    for background processing. Returns 202 Accepted.
    """
    if get_settings().dossier_durable_import_enabled:
        raise HTTPException(status_code=409, detail="Utilisez le parcours d'import sécurisé")
    log = logger.bind(tenant=tenant.slug, admin_id=admin.sub, filename=file.filename)

    # 1. Validate extension
    filename = validate_upload_filename(file.filename)
    ext = PurePosixPath(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValidationError(
            f"Format non supporté: {ext}. Utilisez .xlsx, .xls ou .csv",
            details={"extension": ext, "allowed": sorted(ALLOWED_EXTENSIONS)},
        )

    # 2. Read and validate size
    file_bytes = await file.read(MAX_IMPORT_SIZE + 1)
    if len(file_bytes) > MAX_IMPORT_SIZE:
        raise ValidationError(
            "Fichier trop volumineux (max 10 MB)",
            details={"file_size_at_least": len(file_bytes), "max_size": MAX_IMPORT_SIZE},
        )

    try:
        worker_present = await get_redis().exists(DOSSIER_IMPORT_HEARTBEAT)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Service d'import indisponible") from exc
    if not worker_present:
        raise HTTPException(status_code=503, detail="Service d'import indisponible")

    # 3. Upload to MinIO
    timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    safe_name = filename
    # Two administrators can upload the same filename in the same second.
    # A unique object key prevents one request from replacing the other's file.
    object_path = f"imports/pending/{timestamp}_{uuid.uuid4().hex}_{safe_name}"
    content_type = CONTENT_TYPE_MAP.get(ext, "application/octet-stream")

    minio = get_minio()
    await minio.put_object(
        bucket_name=tenant.minio_bucket,
        object_name=object_path,
        data=io.BytesIO(file_bytes),
        length=len(file_bytes),
        content_type=content_type,
    )

    # 4. Enqueue ARQ task
    pool = get_arq_pool()
    await pool.enqueue_job(
        "task_import_dossier",
        object_path,
        str(sync_config_id) if sync_config_id else None,
        tenant.slug,
        admin.sub,
        _queue_name=DOSSIER_IMPORT_QUEUE,
    )

    log.info(
        "import_enqueued",
        file_path=object_path,
        file_size=len(file_bytes),
        sync_config_id=str(sync_config_id) if sync_config_id else None,
    )

    return {"message": "Import accepté", "file_path": object_path}


def _require_durable_import() -> None:
    settings = get_settings()
    if not settings.dossier_durable_import_enabled or not settings.notification_outbox_enabled:
        raise HTTPException(status_code=503, detail="Service d'import sécurisé indisponible")


@router.get("/import-capabilities")
async def import_capabilities(
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(AdminRole.super_admin, AdminRole.admin_tenant)),
) -> dict:
    """Expose configuration, not worker health or delivery guarantees."""
    settings = get_settings()
    return {
        "durable_mode": settings.dossier_durable_import_enabled,
        "intake_configured": (
            settings.dossier_durable_import_enabled and settings.notification_outbox_enabled
        ),
    }


@router.post("/import-requests", status_code=202)
async def create_import_request(
    file: UploadFile,
    request_key: uuid.UUID = Header(alias="Idempotency-Key"),
    sync_config_id: uuid.UUID | None = Query(default=None),
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(AdminRole.super_admin, AdminRole.admin_tenant)),
) -> dict:
    """Accept one stable request; repeat with the same key and file on uncertainty."""
    _require_durable_import()
    filename = validate_upload_filename(file.filename)
    ext = PurePosixPath(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=422, detail="Format de fichier non pris en charge")
    contents = await file.read(MAX_IMPORT_SIZE + 1)
    if not contents or len(contents) > MAX_IMPORT_SIZE:
        raise HTTPException(status_code=422, detail="Fichier vide ou supérieur à 10 Mo")
    try:
        result = await upload_durable_import(
            tenant,
            actor_id=uuid.UUID(admin.sub),
            request_key=request_key,
            extension=ext,
            contents=contents,
            sync_config_id=sync_config_id,
        )
    except ImportIntentConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ImportStorageVerificationError as exc:
        raise HTTPException(
            status_code=503,
            detail="Transfert non confirmé ; réessayez avec la même référence et le même fichier",
        ) from exc
    return {"id": str(result.id), "state": result.state}


@router.get("/import-requests/{request_id}")
async def get_import_request(
    request_id: uuid.UUID,
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(AdminRole.super_admin, AdminRole.admin_tenant)),
) -> dict:
    """Return operational state without exposing storage keys or file contents."""
    async with get_session_factory()() as session:
        request = await session.scalar(
            select(DossierImportRequest).where(
                DossierImportRequest.id == request_id,
                DossierImportRequest.tenant_id == tenant.id,
            )
        )
        if request is None:
            raise HTTPException(status_code=404, detail="Demande introuvable")
        return {
            "id": str(request.id),
            "state": request.state,
            "outcome_code": request.outcome_code,
            "sync_log_id": str(request.sync_log_id) if request.sync_log_id else None,
            "created_at": request.created_at,
            "updated_at": request.updated_at,
        }


class ImportReviewDecision(BaseModel):
    action: Literal["verify_completed", "close_unconfirmed"]


@router.post("/import-requests/{request_id}/resume", status_code=202)
async def resume_import_request(
    request_id: uuid.UUID,
    file: UploadFile,
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(AdminRole.super_admin, AdminRole.admin_tenant)),
) -> dict:
    """Resume with the same bytes and original administrator after a lost session."""
    _require_durable_import()
    filename = validate_upload_filename(file.filename)
    ext = PurePosixPath(filename).suffix.lower()
    contents = await file.read(MAX_IMPORT_SIZE + 1)
    if ext not in ALLOWED_EXTENSIONS or not contents or len(contents) > MAX_IMPORT_SIZE:
        raise HTTPException(
            status_code=422, detail="Fichier vide, trop volumineux ou non pris en charge"
        )
    try:
        result = await resume_durable_upload(
            tenant,
            actor_id=uuid.UUID(admin.sub),
            event_id=request_id,
            extension=ext,
            contents=contents,
        )
    except ImportIntentConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ImportStorageVerificationError as exc:
        raise HTTPException(
            status_code=503, detail="Transfert non confirmé ; réessayez avec le même fichier"
        ) from exc
    return {"id": str(result.id), "state": result.state}


@router.get("/import-requests")
async def list_import_reviews(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    scope: Literal["review", "all"] = "review",
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(AdminRole.super_admin, AdminRole.admin_tenant)),
) -> dict:
    """List this institution's review queue or its complete import history."""
    async with get_session_factory()() as session:
        predicate = [DossierImportRequest.tenant_id == tenant.id]
        if scope == "review":
            predicate.append(DossierImportRequest.state == "review")
        total = await session.scalar(
            select(func.count()).select_from(DossierImportRequest).where(*predicate)
        )
        rows = (
            await session.scalars(
                select(DossierImportRequest)
                .where(*predicate)
                .order_by(DossierImportRequest.updated_at.desc(), DossierImportRequest.id)
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()
        return {
            "total": total,
            "page": page,
            "page_size": page_size,
            "items": [
                {
                    "id": str(row.id),
                    "state": row.state,
                    "outcome_code": row.outcome_code,
                    "sync_log_id": str(row.sync_log_id) if row.sync_log_id else None,
                    "created_at": row.created_at,
                    "updated_at": row.updated_at,
                }
                for row in rows
            ],
        }


@router.post("/import-requests/{request_id}/review")
async def review_import_request(
    request_id: uuid.UUID,
    decision: ImportReviewDecision,
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(AdminRole.super_admin, AdminRole.admin_tenant)),
) -> dict:
    try:
        state = await review_import(tenant, request_id, uuid.UUID(admin.sub), decision.action)
    except ImportReviewConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"id": str(request_id), "state": state}


# ---------------------------------------------------------------------------
# Endpoint 4 — List sync logs (paginated)
# ---------------------------------------------------------------------------


@router.get("/sync-logs", response_model=SyncLogList)
async def list_sync_logs(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status: SyncStatus | None = Query(default=None),
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(AdminRole.super_admin, AdminRole.admin_tenant)),
) -> SyncLogList:
    """List sync logs with pagination and optional status filter."""
    async with tenant.db_session() as session:
        # Count query
        count_stmt = select(func.count(SyncLog.id))
        if status is not None:
            count_stmt = count_stmt.where(SyncLog.status == status)
        total = (await session.execute(count_stmt)).scalar_one()

        # Data query
        data_stmt = (
            select(SyncLog)
            .order_by(SyncLog.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        if status is not None:
            data_stmt = data_stmt.where(SyncLog.status == status)

        rows = (await session.execute(data_stmt)).scalars().all()

    return SyncLogList(
        items=[SyncLogRead.model_validate(r) for r in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


# ---------------------------------------------------------------------------
# Endpoint 5 — Sync log detail
# ---------------------------------------------------------------------------


@router.get("/sync-logs/{sync_log_id}", response_model=SyncLogRead)
async def get_sync_log(
    sync_log_id: uuid.UUID,
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(AdminRole.super_admin, AdminRole.admin_tenant)),
) -> SyncLogRead:
    """Get a single sync log entry by ID."""
    async with tenant.db_session() as session:
        row = await session.get(SyncLog, sync_log_id)

    if row is None:
        raise ResourceNotFoundError(
            f"Sync log introuvable: {sync_log_id}",
            details={"sync_log_id": str(sync_log_id)},
        )
    return SyncLogRead.model_validate(row)


# ---------------------------------------------------------------------------
# Endpoint 6 — List sync configs
# ---------------------------------------------------------------------------


@router.get("/sync-configs", response_model=list[SyncConfigRead])
async def list_sync_configs(
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(AdminRole.super_admin, AdminRole.admin_tenant)),
) -> list[SyncConfigRead]:
    """List all sync configurations for the current tenant."""
    async with tenant.db_session() as session:
        rows = (
            (await session.execute(select(SyncConfig).order_by(SyncConfig.created_at.desc())))
            .scalars()
            .all()
        )

    return [SyncConfigRead.model_validate(r) for r in rows]


# ---------------------------------------------------------------------------
# Endpoint 7 — Create sync config
# ---------------------------------------------------------------------------


@router.post("/sync-configs", status_code=201, response_model=SyncConfigRead)
async def create_sync_config(
    data: SyncConfigCreate,
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(AdminRole.super_admin, AdminRole.admin_tenant)),
) -> SyncConfigRead:
    """Create a new sync configuration."""
    if (
        get_settings().dossier_durable_import_enabled
        and data.is_active
        and data.schedule_cron is not None
    ):
        raise HTTPException(
            status_code=409, detail="Les imports programmés ne sont pas disponibles dans ce mode"
        )
    log = logger.bind(tenant=tenant.slug, admin_id=admin.sub)

    async with tenant.db_session() as session:
        config = SyncConfig(
            provider_type=data.provider_type,
            config_json=data.config_json,
            column_mapping=data.column_mapping,
            schedule_cron=data.schedule_cron,
            watched_folder=data.watched_folder,
            is_active=data.is_active,
        )
        session.add(config)
        await session.flush()
        await session.refresh(config)
        result = SyncConfigRead.model_validate(config)

    log.info("sync_config_created", config_id=str(result.id))
    return result


# ---------------------------------------------------------------------------
# Endpoint 8 — Update sync config (partial)
# ---------------------------------------------------------------------------


@router.put("/sync-configs/{config_id}", response_model=SyncConfigRead)
async def update_sync_config(
    config_id: uuid.UUID,
    data: SyncConfigUpdate,
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(require_role(AdminRole.super_admin, AdminRole.admin_tenant)),
) -> SyncConfigRead:
    """Update an existing sync configuration (partial update)."""
    async with tenant.db_session() as session:
        config = await session.get(SyncConfig, config_id)
        if config is None:
            raise ResourceNotFoundError(
                f"Sync config introuvable: {config_id}",
                details={"config_id": str(config_id)},
            )

        updates = data.model_dump(exclude_unset=True)
        active = updates.get("is_active", config.is_active)
        schedule = updates.get("schedule_cron", config.schedule_cron)
        if get_settings().dossier_durable_import_enabled and active and schedule is not None:
            raise HTTPException(
                status_code=409,
                detail="Les imports programmés ne sont pas disponibles dans ce mode",
            )
        for field, value in updates.items():
            setattr(config, field, value)

        await session.flush()
        await session.refresh(config)
        result = SyncConfigRead.model_validate(config)

    logger.bind(tenant=tenant.slug).info(
        "sync_config_updated", config_id=str(config_id), fields=list(updates.keys())
    )
    return result


# ---------------------------------------------------------------------------
# Endpoint 9 — Dossier detail (LAST — dynamic catch-all)
# ---------------------------------------------------------------------------


@router.get("/{dossier_id}", response_model=DossierDetail)
async def get_dossier(
    dossier_id: uuid.UUID,
    tenant: TenantContext = Depends(get_current_tenant),
    admin: AdminTokenPayload = Depends(
        require_role(AdminRole.super_admin, AdminRole.admin_tenant, AdminRole.supervisor)
    ),
) -> DossierDetail:
    """Get dossier detail including full change history."""
    async with tenant.db_session() as session:
        result = await session.execute(
            select(Dossier).where(Dossier.id == dossier_id).options(selectinload(Dossier.history))
        )
        dossier = result.scalar_one_or_none()

    if dossier is None:
        raise ResourceNotFoundError(
            f"Dossier introuvable: {dossier_id}",
            details={"dossier_id": str(dossier_id)},
        )
    return DossierDetail.model_validate(dossier)
