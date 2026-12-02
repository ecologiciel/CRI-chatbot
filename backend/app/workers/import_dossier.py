"""ARQ worker for dossier import from MinIO (Excel/CSV).

Runs as a separate process: arq app.workers.import_dossier.WorkerSettings

Tasks:
    task_import_dossier       — import a single file (download, validate, parse, import)
    task_watch_import_folder  — scan tenant's MinIO pending folder, enqueue new files
    task_scheduled_import_all — cron: iterate active tenants, enqueue watch tasks

Notifications:
    Status changes (field_changed="statut") are published to Redis list
    ``{slug}:notification:dossier_changes`` for the downstream notification worker.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
import time
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import PurePosixPath

import structlog
from arq.connections import RedisSettings
from arq.cron import cron
from miniopy_async.commonconfig import CopySource
from sqlalchemy import select, text

from app.core.arq import DOSSIER_IMPORT_HEARTBEAT, DOSSIER_IMPORT_QUEUE
from app.core.config import get_settings
from app.models.enums import SyncSourceType, SyncStatus, TenantStatus
from app.scripts.worker_heartbeat import heartbeat_key

logger = structlog.get_logger()


async def _heartbeat_loop(redis) -> None:
    while True:
        try:
            await redis.set(DOSSIER_IMPORT_HEARTBEAT, "1", ex=45)
        except Exception as exc:
            logger.warning("import_worker_heartbeat_failed", error_type=type(exc).__name__)
        await asyncio.sleep(15)


async def assert_durable_queue_ready(redis) -> None:
    """Refuse cutover while legacy or unknown jobs remain in the queue.

    Call only after stopping old producers and workers; a queue snapshot alone
    cannot prevent a concurrently running legacy producer from adding work.
    """
    allowed = {
        "cron:task_scheduled_import_all",
        "cron:process_one_durable_import",
        "cron:recover_expired_durable_imports",
    }
    if await redis.zcard(DOSSIER_IMPORT_QUEUE) > 1000:
        raise RuntimeError("Dossier import queue requires reconciliation before cutover")
    jobs = await redis.queued_jobs(queue_name=DOSSIER_IMPORT_QUEUE)
    if len(jobs) > 1000 or any(job is None or job.function not in allowed for job in jobs):
        raise RuntimeError("Dossier import queue requires reconciliation before cutover")


async def assert_no_active_legacy_schedules() -> None:
    """Do not silently stop configured scheduled imports at durable cutover."""
    from app.core.database import get_session_factory
    from app.core.tenant import TenantContext
    from app.models.sync import SyncConfig
    from app.models.tenant import Tenant

    async with get_session_factory()() as session:
        rows = (
            await session.execute(
                select(Tenant.id, Tenant.slug, Tenant.name).where(
                    Tenant.status == TenantStatus.active
                )
            )
        ).all()
    for tenant_id, slug, name in rows:
        tenant = TenantContext(tenant_id, slug, name, "active", None)
        async with tenant.db_session() as session:
            scheduled = await session.scalar(
                select(SyncConfig.id)
                .where(SyncConfig.is_active.is_(True), SyncConfig.schedule_cron.is_not(None))
                .limit(1)
            )
            if scheduled is not None:
                raise RuntimeError(
                    "Active scheduled dossier import requires migration before cutover"
                )


# ---------------------------------------------------------------------------
# Lifecycle hooks (called by ARQ)
# ---------------------------------------------------------------------------


async def startup(ctx: dict) -> None:
    """Initialize infrastructure for the import worker process."""
    from app.core.database import get_engine
    from app.core.logging import setup_logging
    from app.core.minio import init_minio
    from app.core.redis import init_redis
    from app.services.crypto.startup_guard import verify_kms_on_startup

    settings = get_settings()
    if settings.is_production and settings.runtime_role != "dossier_import":
        raise RuntimeError("Dossier import worker requires its dedicated runtime role")
    if settings.dossier_durable_import_enabled:
        if not settings.notification_outbox_enabled:
            raise RuntimeError("Durable dossier imports require durable notifications")
        await assert_durable_queue_ready(ctx["redis"])
        await assert_no_active_legacy_schedules()
    setup_logging()
    get_engine()
    await verify_kms_on_startup()
    await init_redis()
    init_minio()
    ctx["dossier_import_heartbeat"] = asyncio.create_task(_heartbeat_loop(ctx["redis"]))
    logger.info("import_dossier_worker_started")


async def shutdown(ctx: dict) -> None:
    """Clean up connections on worker stop."""
    from app.core.database import close_engine
    from app.core.redis import close_redis

    task = ctx.pop("dossier_import_heartbeat", None)
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    await close_redis()
    await close_engine()
    logger.info("import_dossier_worker_stopped")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_IMPORT_EXTENSIONS: set[str] = {".xlsx", ".xls", ".csv"}


def _source_type_from_ext(ext: str) -> SyncSourceType:
    """Map file extension to SyncSourceType."""
    return SyncSourceType.csv if ext == ".csv" else SyncSourceType.excel


# ---------------------------------------------------------------------------
# Task 1 — Import a single file
# ---------------------------------------------------------------------------


async def task_import_dossier(
    ctx: dict,
    file_path: str,
    sync_config_id: str | None,
    tenant_slug: str,
    triggered_by: str | None = None,
    expected_file_hash: str | None = None,
) -> dict:
    """Serialize imports per institution before reading or validating files."""
    from app.core.tenant import TenantResolver

    tenant = await TenantResolver.from_slug(tenant_slug)
    async with serialized_tenant_import(tenant):
        return await _task_import_dossier(
            ctx, file_path, sync_config_id, tenant_slug, triggered_by, expected_file_hash
        )


@asynccontextmanager
async def serialized_tenant_import(tenant):
    """Hold lifecycle and per-institution transaction locks throughout a job."""
    from app.core.database import get_session_factory
    from app.core.tenant_lifecycle import lock_active_tenant

    async with get_session_factory()() as session:
        await lock_active_tenant(session, tenant)
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"dossier-import:{tenant.id}"},
        )
        yield


async def process_one_durable_import(ctx: dict) -> str:
    """Run one committed claim and never replay an uncertain execution."""
    from app.core.database import get_session_factory
    from app.services.dossier.import_leases import (
        ImportClaimLostError,
        claim_next_import,
        finalize_import_from_journal,
        quarantine_import_claim,
        reserve_import_execution,
    )

    settings = get_settings()
    if not settings.dossier_durable_import_enabled or not settings.notification_outbox_enabled:
        return "disabled"
    factory = get_session_factory()
    async with factory() as session:
        claim = await claim_next_import(session, lease_seconds=900)
        await session.commit()
    if claim is None:
        return "empty"
    try:
        async with factory() as session:
            execution = await reserve_import_execution(session, claim, minimum_seconds=660)
            await session.commit()
    except Exception as exc:
        logger.warning("durable_import_reservation_failed", error_type=type(exc).__name__)
        return "await_reaper"
    try:
        async with asyncio.timeout(600), serialized_tenant_import(execution.tenant):
            if execution.column_mapping_snapshot is None:
                raise ValueError("Import mapping snapshot unavailable")
            await _task_import_dossier(
                ctx,
                execution.object_key,
                str(execution.sync_config_id) if execution.sync_config_id else None,
                execution.tenant.slug,
                str(execution.actor_id),
                expected_file_hash=execution.file_sha256,
                expected_file_size=execution.file_size,
                import_claim=claim,
                column_mapping_snapshot=execution.column_mapping_snapshot,
            )
        async with factory() as session:
            await finalize_import_from_journal(session, claim)
            await session.commit()
        return "completed"
    except Exception as exc:
        logger.warning("durable_import_execution_failed", error_type=type(exc).__name__)
        try:
            async with factory() as session:
                await quarantine_import_claim(session, claim)
                await session.commit()
            return "review"
        except ImportClaimLostError:
            return "await_reaper"
        except Exception as mark_exc:
            logger.error("durable_import_quarantine_failed", error_type=type(mark_exc).__name__)
            return "await_reaper"


async def recover_expired_durable_imports(ctx: dict) -> int:
    """Quarantine expired claims even when intake has been disabled."""
    from app.core.database import get_session_factory
    from app.services.dossier.import_leases import (
        quarantine_expired_imports,
        quarantine_stale_uploads,
    )

    async with get_session_factory()() as session:
        count = await quarantine_expired_imports(session)
        count += await quarantine_stale_uploads(session)
        await session.commit()
    return count


async def _task_import_dossier(
    ctx: dict,
    file_path: str,
    sync_config_id: str | None,
    tenant_slug: str,
    triggered_by: str | None = None,
    expected_file_hash: str | None = None,
    expected_file_size: int | None = None,
    import_claim=None,
    column_mapping_snapshot: dict | None = None,
) -> dict:
    """Download file from MinIO, validate, parse, and import dossiers.

    Args:
        ctx: ARQ context (contains redis pool).
        file_path: Relative path inside the tenant's MinIO bucket
            (e.g. ``imports/pending/dossiers_2024.xlsx``).
        sync_config_id: UUID string of the SyncConfig to use, or None
            for auto-detection (first active config).
        tenant_slug: Tenant slug for resolution.
        triggered_by: UUID string of the admin who triggered the import,
            or None for automated/cron imports.

    Returns:
        Dict with status, sync_log_id, row counts, and notifications_published.
    """
    from app.core.minio import get_object_bytes
    from app.core.tenant import TenantResolver
    from app.models.sync import SyncConfig, SyncLog
    from app.services.dossier.import_service import get_dossier_import_service

    start = time.monotonic()
    ext = PurePosixPath(file_path).suffix.lower()
    log = logger.bind(
        task="import_dossier",
        tenant=tenant_slug,
        file_path=file_path,
    )
    log.info("task_start")

    # 1. Resolve tenant
    tenant = await TenantResolver.from_slug(tenant_slug)
    if import_claim is not None and (
        tenant.id != import_claim.tenant_id
        or expected_file_hash is None
        or expected_file_size is None
    ):
        raise RuntimeError("Durable import identity unavailable")

    # 2. Create SyncLog (status=pending)
    source_type = _source_type_from_ext(ext)
    file_name = file_path.rsplit("/", 1)[-1] if "/" in file_path else file_path

    async with tenant.db_session() as session:
        if (
            import_claim is not None
            and await session.get(SyncLog, import_claim.sync_log_id) is not None
        ):
            raise RuntimeError("Durable import journal already exists")
        sync_log = SyncLog(
            id=import_claim.sync_log_id if import_claim is not None else uuid.uuid4(),
            source_type=source_type,
            file_name=file_name,
            status=SyncStatus.pending,
            triggered_by=uuid.UUID(triggered_by) if triggered_by else None,
        )
        session.add(sync_log)
        await session.flush()
        sync_log_id = sync_log.id

    log = log.bind(sync_log_id=str(sync_log_id))

    # 3. Download file from MinIO to a temp file
    try:
        if import_claim is None:
            file_bytes = await get_object_bytes(tenant.minio_bucket, file_path)
        else:
            from app.services.dossier.import_intent import _read_stored_import

            file_bytes = await _read_stored_import(
                tenant.minio_bucket, file_path, limit=expected_file_size
            )
    except Exception:
        async with tenant.db_session() as session:
            sl = await session.get(SyncLog, sync_log_id)
            if sl:
                sl.status = SyncStatus.failed
                sl.completed_at = datetime.now(UTC)
                sl.error_details = {"error": "source_download_failed"}
        raise
    if (expected_file_size is not None and len(file_bytes) != expected_file_size) or (
        expected_file_hash is not None
        and hashlib.sha256(file_bytes).hexdigest() != expected_file_hash
    ):
        async with tenant.db_session() as session:
            sl = await session.get(SyncLog, sync_log_id)
            if sl:
                sl.status = SyncStatus.failed
                sl.completed_at = datetime.now(UTC)
                sl.error_details = {"error": "source_changed_after_enqueue"}
        log.warning("import_source_changed_after_enqueue")
        return {
            "status": "failed",
            "reason": "source_changed_after_enqueue",
            "sync_log_id": str(sync_log_id),
        }

    with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
        tmp_path = tmp.name
        tmp.write(file_bytes)
    try:
        import_service = get_dossier_import_service()

        # 4. Validate file (extension, size, hash, duplicate check)
        validation = await import_service.validate_file(tmp_path, tenant)

        if validation.is_duplicate:
            async with tenant.db_session() as session:
                sl = await session.get(SyncLog, sync_log_id)
                if sl:
                    sl.status = SyncStatus.completed
                    sl.file_hash = validation.file_hash
                    sl.completed_at = datetime.now(UTC)
                    sl.error_details = {"skipped": "duplicate hash"}
            log.info("import_skipped_duplicate", file_hash=validation.file_hash)
            return {
                "status": "skipped",
                "reason": "duplicate_hash",
                "sync_log_id": str(sync_log_id),
            }

        if not validation.is_valid:
            async with tenant.db_session() as session:
                sl = await session.get(SyncLog, sync_log_id)
                if sl:
                    sl.status = SyncStatus.failed
                    sl.completed_at = datetime.now(UTC)
                    sl.error_details = {"error": validation.error}
            log.warning("import_validation_failed", error=validation.error)
            return {"status": "failed", "reason": validation.error, "sync_log_id": str(sync_log_id)}

        # Update SyncLog with file hash
        async with tenant.db_session() as session:
            sl = await session.get(SyncLog, sync_log_id)
            if sl:
                sl.file_hash = validation.file_hash

        # 5. Load SyncConfig for column mapping
        column_mapping: dict | None = None
        if import_claim is not None:
            column_mapping = column_mapping_snapshot
        else:
            async with tenant.db_session() as session:
                if sync_config_id:
                    result = await session.execute(
                        select(SyncConfig).where(SyncConfig.id == uuid.UUID(sync_config_id)),
                    )
                else:
                    result = await session.execute(
                        select(SyncConfig).where(SyncConfig.is_active.is_(True)).limit(1),
                    )
                config = result.scalar_one_or_none()
                if config and config.column_mapping:
                    column_mapping = config.column_mapping

        # 6. Parse file
        if ext == ".csv":
            rows = import_service.parse_csv(tmp_path, column_mapping)
        else:
            rows = import_service.parse_excel(tmp_path, column_mapping)

        # 7. Sanitize
        rows = [import_service.sanitize_row(row) for row in rows]

        # 8. Import dossiers (handles SyncLog running → completed internally)
        if import_claim is None:
            report = await import_service.import_dossiers(rows, sync_log_id, tenant)
        else:
            report = await import_service.import_dossiers(
                rows, sync_log_id, tenant, import_claim=import_claim
            )

        # The service publishes after commit. A second publication here used
        # to duplicate events and omit the contact ID.
        notifications_published = report.notifications_published

        duration = round(time.monotonic() - start, 1)
        log.info(
            "import_complete",
            rows_total=report.rows_total,
            rows_imported=report.rows_imported,
            rows_updated=report.rows_updated,
            rows_errored=report.rows_errored,
            notifications=notifications_published,
            duration_s=duration,
        )
        return {
            "status": "completed",
            "sync_log_id": str(report.sync_log_id),
            "rows_total": report.rows_total,
            "rows_imported": report.rows_imported,
            "rows_updated": report.rows_updated,
            "rows_errored": report.rows_errored,
            "notifications_published": notifications_published,
            "duration_seconds": report.duration_seconds,
        }

    except Exception as exc:
        duration = round(time.monotonic() - start, 1)
        log.error("import_dossier_failed", error_type=type(exc).__name__, duration_s=duration)

        # Best-effort: mark SyncLog as failed
        try:
            from app.core.tenant import TenantResolver

            t = await TenantResolver.from_slug(tenant_slug)
            async with t.db_session() as session:
                sl = await session.get(SyncLog, sync_log_id)
                if sl and sl.status not in {SyncStatus.failed, SyncStatus.completed}:
                    sl.status = SyncStatus.failed
                    sl.completed_at = datetime.now(UTC)
                    sl.error_details = {"error_type": type(exc).__name__}
        except Exception:
            log.warning("failed_to_set_error_status")

        raise

    finally:
        # Always clean up the temp file
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


# ---------------------------------------------------------------------------
# Task 2 — Watch MinIO folder for new files
# ---------------------------------------------------------------------------


async def task_watch_import_folder(
    ctx: dict,
    tenant_slug: str,
) -> dict:
    """Scan tenant's MinIO pending folder, enqueue new files for import.

    Args:
        ctx: ARQ context (contains ArqRedis for job enqueueing).
        tenant_slug: Tenant slug for resolution.

    Returns:
        Dict with files_found, files_enqueued, files_skipped counts.
    """
    if get_settings().dossier_durable_import_enabled:
        # Legacy watched-folder jobs do not have a durable request or an actor.
        # Leave their source objects untouched until a safe migration is available.
        logger.warning("legacy_watched_import_paused", tenant=tenant_slug)
        return {"status": "paused_durable_mode"}
    from app.core.minio import get_minio, get_object_bytes
    from app.core.tenant import TenantResolver
    from app.models.sync import SyncConfig, SyncLog

    log = logger.bind(task="watch_import_folder", tenant=tenant_slug)
    log.info("task_start")

    # 1. Resolve tenant
    tenant = await TenantResolver.from_slug(tenant_slug)

    # 2. Load active SyncConfig → watched_folder
    sync_config_id: str | None = None
    async with tenant.db_session() as session:
        result = await session.execute(
            select(SyncConfig).where(SyncConfig.is_active.is_(True)).limit(1),
        )
        config = result.scalar_one_or_none()

    watched_folder = "imports/pending/"
    if config:
        sync_config_id = str(config.id)
        if config.watched_folder:
            watched_folder = config.watched_folder

    # 3. List objects in MinIO
    minio = get_minio()
    bucket = tenant.minio_bucket

    # miniopy_async.list_objects returns an async iterator (not a coroutine)
    objects = minio.list_objects(bucket, prefix=watched_folder, recursive=False)
    files_to_process = []
    async for obj in objects:
        ext = PurePosixPath(obj.object_name).suffix.lower()
        if ext in _IMPORT_EXTENSIONS:
            files_to_process.append(obj)

    files_found = len(files_to_process)
    files_enqueued = 0
    files_skipped = 0

    # 4. Process each file
    for obj in files_to_process:
        try:
            # Download and compute SHA-256
            file_bytes = await get_object_bytes(bucket, obj.object_name)
            file_hash = hashlib.sha256(file_bytes).hexdigest()

            # Check if hash already imported
            async with tenant.db_session() as session:
                existing = await session.execute(
                    select(SyncLog.id).where(
                        SyncLog.file_hash == file_hash,
                        SyncLog.status == SyncStatus.completed,
                    ),
                )
                if existing.scalar_one_or_none() is not None:
                    log.debug("file_already_imported", file=obj.object_name, hash=file_hash)
                    files_skipped += 1
                    # Still move to processed
                    await _move_to_processed(minio, bucket, obj.object_name)
                    continue

            # Enqueue import task
            job = await ctx["redis"].enqueue_job(
                "task_import_dossier",
                obj.object_name,
                sync_config_id,
                tenant_slug,
                None,  # triggered_by (automated)
                expected_file_hash=file_hash,
                _queue_name=DOSSIER_IMPORT_QUEUE,
                _job_id=f"dossier-watch:{tenant.id}:{hashlib.sha256(obj.object_name.encode('utf-8')).hexdigest()}:{file_hash}",
            )
            if job is None:
                files_skipped += 1
            else:
                files_enqueued += 1

        except Exception as exc:
            log.error(
                "watch_file_error",
                file=obj.object_name,
                error=str(exc),
            )
            # Continue with next file — one error shouldn't block others

    log.info(
        "watch_complete",
        files_found=files_found,
        files_enqueued=files_enqueued,
        files_skipped=files_skipped,
    )
    return {
        "status": "ok",
        "tenant": tenant_slug,
        "files_found": files_found,
        "files_enqueued": files_enqueued,
        "files_skipped": files_skipped,
    }


async def _move_to_processed(minio, bucket: str, object_name: str) -> None:  # noqa: ANN001
    """Move a MinIO object from pending to processed folder."""
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    filename = PurePosixPath(object_name).name
    dest_path = f"imports/processed/{today}/{filename}"
    await minio.copy_object(bucket, dest_path, CopySource(bucket, object_name))
    await minio.remove_object(bucket, object_name)


# ---------------------------------------------------------------------------
# Task 3 — Scheduled import (cron: daily 06:00 UTC)
# ---------------------------------------------------------------------------


async def task_scheduled_import_all(ctx: dict) -> dict:
    """Iterate active tenants with cron-enabled SyncConfigs, enqueue watch tasks.

    Called by ARQ cron daily at 06:00 UTC.

    Args:
        ctx: ARQ context (contains ArqRedis for job enqueueing).

    Returns:
        Dict with tenants_checked and tenants_enqueued counts.
    """
    if get_settings().dossier_durable_import_enabled:
        logger.warning("legacy_scheduled_import_paused")
        return {"status": "paused_durable_mode"}
    from app.core.database import get_session_factory
    from app.core.tenant import TenantResolver
    from app.models.sync import SyncConfig
    from app.models.tenant import Tenant

    log = logger.bind(task="scheduled_import_all")
    log.info("task_start")

    # 1. Query all active tenants from public schema
    factory = get_session_factory()
    async with factory() as session:
        result = await session.execute(
            select(Tenant).where(Tenant.status == TenantStatus.active),
        )
        tenants = result.scalars().all()

    tenants_checked = len(tenants)
    tenants_enqueued = 0

    # 2. For each tenant, check if they have a scheduled SyncConfig
    for t in tenants:
        try:
            tenant = await TenantResolver.from_slug(t.slug)
            async with tenant.db_session() as session:
                result = await session.execute(
                    select(SyncConfig)
                    .where(
                        SyncConfig.is_active.is_(True),
                        SyncConfig.schedule_cron.isnot(None),
                    )
                    .limit(1),
                )
                config = result.scalar_one_or_none()

            if config:
                await ctx["redis"].enqueue_job(
                    "task_watch_import_folder",
                    t.slug,
                    _queue_name=DOSSIER_IMPORT_QUEUE,
                )
                tenants_enqueued += 1
                log.debug("tenant_enqueued", tenant=t.slug)

        except Exception as exc:
            log.warning(
                "tenant_scheduled_import_failed",
                tenant=t.slug,
                error=str(exc),
            )
            # Continue with next tenant

    log.info(
        "scheduled_import_complete",
        tenants_checked=tenants_checked,
        tenants_enqueued=tenants_enqueued,
    )
    return {
        "status": "ok",
        "tenants_checked": tenants_checked,
        "tenants_enqueued": tenants_enqueued,
    }


# ---------------------------------------------------------------------------
# ARQ WorkerSettings — entry point for `arq app.workers.import_dossier.WorkerSettings`
# ---------------------------------------------------------------------------


def _get_redis_settings() -> RedisSettings:
    """Build ARQ RedisSettings from app config."""
    settings = get_settings()
    return RedisSettings(
        host=settings.redis_host,
        port=settings.redis_port,
        password=settings.redis_password,
    )


class WorkerSettings:
    """ARQ worker configuration for dossier import."""
    health_check_interval = 30
    health_check_key = heartbeat_key("dossier-import")

    functions = [task_import_dossier, task_watch_import_folder]
    queue_name = DOSSIER_IMPORT_QUEUE
    cron_jobs = [
        cron(task_scheduled_import_all, hour=6, minute=0),  # Daily 06:00 UTC
        cron(process_one_durable_import, second={0, 10, 20, 30, 40, 50}),
        cron(recover_expired_durable_imports, minute=set(range(0, 60, 5))),
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = _get_redis_settings()
    max_jobs = 3  # Conservative: imports are I/O heavy
    job_timeout = 600  # 10 minutes
    max_tries = 3
