"""Register durable import intentions before external storage operations.

This staged primitive neither uploads nor enqueues files.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import re
import uuid
from dataclasses import dataclass

import aiohttp
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.core.database import get_session_factory, set_tenant_search_path
from app.core.minio import get_minio
from app.core.tenant import TenantContext
from app.core.tenant_lifecycle import lock_active_tenant
from app.models.admin import Admin
from app.models.audit import AuditLog
from app.models.dossier_import_request import DossierImportRequest
from app.models.enums import AdminRole, TenantStatus
from app.models.sync import SyncConfig
from app.models.tenant import Tenant


class ImportIntentConflictError(ValueError):
    """The requested import cannot be safely registered."""


class ImportStorageVerificationError(RuntimeError):
    """The stored source could not be verified; no job was accepted."""


@dataclass(frozen=True, slots=True)
class RegisteredImport:
    id: uuid.UUID
    object_key: str
    state: str
    created: bool


async def register_import_intent(
    tenant: TenantContext,
    *,
    actor_id: uuid.UUID,
    request_key: uuid.UUID,
    extension: str,
    file_sha256: str,
    file_size: int,
    sync_config_id: uuid.UUID | None,
) -> RegisteredImport:
    """Bind one client reference to one actor, institution and file identity."""
    if (
        extension not in {".csv", ".xlsx", ".xls"}
        or not isinstance(file_sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", file_sha256, re.ASCII) is None
        or type(file_size) is not int
        or not 1 <= file_size <= 10 * 1024 * 1024
    ):
        raise ImportIntentConflictError("Fichier ou référence invalide")
    async with get_session_factory()() as session:
        await lock_active_tenant(session, tenant)
        current = (
            await session.execute(
                select(Tenant).where(Tenant.id == tenant.id).with_for_update(read=True)
            )
        ).scalar_one_or_none()
        actor = (
            await session.execute(
                select(Admin).where(Admin.id == actor_id).with_for_update(read=True)
            )
        ).scalar_one_or_none()
        if (
            current is None
            or current.slug != tenant.slug
            or current.status != TenantStatus.active
            or actor is None
            or not actor.is_active
            or actor.role not in {AdminRole.super_admin, AdminRole.admin_tenant}
            or (actor.role != AdminRole.super_admin and actor.tenant_id != tenant.id)
        ):
            raise ImportIntentConflictError("Institution ou administrateur indisponible")

        async def find_existing() -> RegisteredImport | None:
            event = (
                await session.execute(
                    select(DossierImportRequest)
                    .where(
                        DossierImportRequest.tenant_id == tenant.id,
                        DossierImportRequest.request_key == request_key,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if event is None:
                return None
            if (
                event.actor_id != actor_id
                or event.extension != extension
                or event.file_sha256 != file_sha256
                or event.file_size != file_size
                or event.sync_config_id != sync_config_id
            ):
                raise ImportIntentConflictError("Référence de demande incompatible")
            if event.state == "uploading":
                event.updated_at = func.clock_timestamp()
            return RegisteredImport(event.id, event.object_key, event.state, False)

        replay = await find_existing()
        if replay is not None:
            await session.commit()
            return replay
        mapping_snapshot = {}
        if sync_config_id is not None:
            session.sync_session.info["tenant_schema"] = tenant.db_schema
            await set_tenant_search_path(session, tenant.db_schema)
            config = await session.scalar(
                select(SyncConfig)
                .where(SyncConfig.id == sync_config_id, SyncConfig.is_active.is_(True))
                .with_for_update(read=True)
            )
            if config is None:
                raise ImportIntentConflictError("Configuration d'import indisponible")
            mapping_snapshot = dict(config.column_mapping or {})
        event_id = uuid.uuid4()
        object_key = f"imports/manual/{event_id.hex}{extension}"
        inserted = (
            await session.execute(
                insert(DossierImportRequest)
                .values(
                    id=event_id,
                    tenant_id=tenant.id,
                    actor_id=actor_id,
                    request_key=request_key,
                    sync_config_id=sync_config_id,
                    column_mapping_snapshot=mapping_snapshot,
                    object_key=object_key,
                    extension=extension,
                    file_sha256=file_sha256,
                    file_size=file_size,
                )
                .on_conflict_do_nothing(index_elements=["tenant_id", "request_key"])
                .returning(DossierImportRequest.id)
            )
        ).scalar_one_or_none()
        if inserted is None:
            replay = await find_existing()
            if replay is None:
                raise ImportIntentConflictError("Référence de demande indisponible")
            await session.commit()
            return replay
        session.add(
            AuditLog(
                tenant_slug=tenant.slug,
                user_id=actor_id,
                user_type="admin",
                action="import_intent",
                resource_type="dossier_import",
                resource_id=str(event_id),
            )
        )
        await session.commit()
        return RegisteredImport(event_id, object_key, "uploading", True)


async def _read_stored_import(bucket: str, object_key: str, *, limit: int) -> bytes:
    """Read at most limit bytes, including when storage reports an incorrect size."""
    chunks = bytearray()
    async with asyncio.timeout(30), aiohttp.ClientSession() as client:
        response = await get_minio().get_object(bucket, object_key, client)
        try:
            async for chunk in response.content.iter_chunked(65536):
                chunks.extend(chunk)
                if len(chunks) > limit:
                    raise ImportStorageVerificationError("Fichier stocké trop volumineux")
        finally:
            response.release()
    return bytes(chunks)


async def confirm_import_uploaded(
    tenant: TenantContext, *, actor_id: uuid.UUID, event_id: uuid.UUID
) -> RegisteredImport:
    """Read and verify stored bytes before atomically making an intent eligible."""

    async def read_record(session):
        await lock_active_tenant(session, tenant)
        actor = (
            await session.execute(
                select(Admin).where(Admin.id == actor_id).with_for_update(read=True)
            )
        ).scalar_one_or_none()
        if (
            actor is None
            or not actor.is_active
            or actor.role not in {AdminRole.super_admin, AdminRole.admin_tenant}
            or (actor.role != AdminRole.super_admin and actor.tenant_id != tenant.id)
        ):
            raise ImportIntentConflictError("Administrateur indisponible")
        row = (
            await session.execute(
                select(DossierImportRequest)
                .where(
                    DossierImportRequest.id == event_id, DossierImportRequest.tenant_id == tenant.id
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None or row.actor_id != actor_id:
            raise ImportIntentConflictError("Demande indisponible")
        return row

    factory = get_session_factory()
    async with factory() as session:
        row = await read_record(session)
        if row.state != "uploading":
            return RegisteredImport(row.id, row.object_key, row.state, False)
        object_key, size, digest = row.object_key, row.file_size, row.file_sha256
    try:
        contents = await _read_stored_import(tenant.minio_bucket, object_key, limit=size)
    except Exception as exc:
        raise ImportStorageVerificationError("Vérification du fichier indisponible") from exc
    if len(contents) != size or not hmac.compare_digest(
        hashlib.sha256(contents).hexdigest(), digest
    ):
        raise ImportStorageVerificationError("Fichier stocké incompatible")
    async with factory() as session:
        row = await read_record(session)
        if row.state != "uploading":
            return RegisteredImport(row.id, row.object_key, row.state, False)
        if (row.object_key, row.file_size, row.file_sha256) != (object_key, size, digest):
            raise ImportIntentConflictError("Demande modifiée")
        row.state = "queued"
        row.updated_at = func.clock_timestamp()
        session.add(
            AuditLog(
                tenant_slug=tenant.slug,
                user_id=actor_id,
                user_type="admin",
                action="import_queued",
                resource_type="dossier_import",
                resource_id=str(row.id),
            )
        )
        await session.commit()
        return RegisteredImport(row.id, row.object_key, "queued", True)


async def upload_durable_import(
    tenant: TenantContext,
    *,
    actor_id: uuid.UUID,
    request_key: uuid.UUID,
    extension: str,
    contents: bytes,
    sync_config_id: uuid.UUID | None,
) -> RegisteredImport:
    """Upload to a stable opaque key and verify bytes before queueing.

    Retrying after an ambiguous storage response reuses the same key and is
    accepted only for the same institution, actor and file digest.
    """
    if not isinstance(contents, bytes):
        raise ImportIntentConflictError("Fichier invalide")
    intent = await register_import_intent(
        tenant,
        actor_id=actor_id,
        request_key=request_key,
        extension=extension,
        file_sha256=hashlib.sha256(contents).hexdigest(),
        file_size=len(contents),
        sync_config_id=sync_config_id,
    )
    if intent.state != "uploading":
        return intent
    try:
        async with asyncio.timeout(30):
            await get_minio().put_object(
                bucket_name=tenant.minio_bucket,
                object_name=intent.object_key,
                data=io.BytesIO(contents),
                length=len(contents),
                content_type="application/octet-stream",
            )
    except Exception as exc:
        raise ImportStorageVerificationError(
            "Transfert non confirmé ; réessayez avec la même référence"
        ) from exc
    return await confirm_import_uploaded(tenant, actor_id=actor_id, event_id=intent.id)


async def resume_durable_upload(
    tenant: TenantContext,
    *,
    actor_id: uuid.UUID,
    event_id: uuid.UUID,
    extension: str,
    contents: bytes,
) -> RegisteredImport:
    """Recover the original actor's interrupted upload without disclosing its key."""
    async with get_session_factory()() as session:
        event = await session.scalar(
            select(DossierImportRequest).where(
                DossierImportRequest.id == event_id,
                DossierImportRequest.tenant_id == tenant.id,
                DossierImportRequest.actor_id == actor_id,
            )
        )
        if event is None or event.extension != extension:
            raise ImportIntentConflictError("Demande ou fichier incompatible")
        request_key, sync_config_id = event.request_key, event.sync_config_id
    # Registration revalidates the active actor, tenant and complete file digest.
    return await upload_durable_import(
        tenant,
        actor_id=actor_id,
        request_key=request_key,
        extension=extension,
        contents=contents,
        sync_config_id=sync_config_id,
    )
