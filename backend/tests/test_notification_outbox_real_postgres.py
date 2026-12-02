"""Registration invariants on a disposable migrated PostgreSQL database."""

import asyncio
import hashlib
import io
import json
import os
import subprocess
import sys
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from fastapi import HTTPException, UploadFile
from httpx import ASGITransport, AsyncClient
from miniopy_async import Minio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.dossiers import create_import_request, get_import_request, list_import_reviews
from app.api.v1.notifications import (
    DurableNotificationRequest,
    NotificationReviewRequest,
    TransitionReviewRequest,
    create_notification_request,
    list_notification_requests,
    list_notification_transitions,
    notification_availability,
    review_notification_request,
    review_notification_transition,
)
from app.core.config import get_settings
from app.core.exceptions import TenantRetentionConflictError
from app.core.rbac import get_current_admin
from app.core.tenant import TenantContext
from app.schemas.auth import AdminTokenPayload
from app.services.crypto.kms import KMSService
from app.services.crypto.versioned_envelope import VersionedEnvelopeService
from app.services.dossier.import_intent import (
    ImportIntentConflictError,
    ImportStorageVerificationError,
    confirm_import_uploaded,
    register_import_intent,
    resume_durable_upload,
    upload_durable_import,
)
from app.services.dossier.import_leases import (
    ImportClaimLostError,
    claim_next_import,
    finalize_import_from_journal,
    quarantine_expired_imports,
    reserve_import_execution,
)
from app.services.dossier.import_review import ImportReviewConflictError, review_import
from app.services.dossier.import_service import DossierImportRow, DossierImportService
from app.services.notification.delivery import deliver_notification
from app.services.notification.leases import (
    NotificationClaim,
    NotificationLeaseLostError,
    claim_next_notification,
    quarantine_expired_notifications,
    quarantine_notification,
    record_provider_acceptance,
)
from app.services.notification.legacy_migration import inspect_legacy_head, stage_legacy_head
from app.services.notification.outbox import (
    NotificationRequestConflictError,
    register_manual_notification,
)
from app.services.notification.presence import HEARTBEAT_KEY, publish_presence
from app.services.notification.review import review_notification
from app.services.notification.service import NotificationEventType
from app.services.notification.transition_processor import process_next_transition
from app.services.tenant.provisioning import TenantProvisioningService
from app.services.whatsapp.conversation_lock import lock_for_acceptance
from app.workers.import_dossier import process_one_durable_import
from app.workers.notification_outbox import (
    convert_one_transition,
    drain_notifications,
    process_one_notification,
)

URL = os.getenv("TEST_NOTIFICATION_OUTBOX_DB_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires disposable migrated PostgreSQL")


def _fixture_redis_address():
    """Only connect to the matching disposable Redis fixture."""
    db = make_url(URL)
    endpoint = os.getenv("TEST_IMPORT_S3_ENDPOINT")
    if not db.database or not db.database.startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture database")
    if (db.host, db.port, endpoint) == ("fixture-postgres", 5432, "fixture-minio:9000"):
        return "fixture-redis", 6379
    if (db.host, db.port, endpoint) == ("127.0.0.1", 55493, "127.0.0.1:19091"):
        return "127.0.0.1", 16389
    raise RuntimeError("Refusing non-fixture Redis target")


async def _queue_durable_import(
    environment, monkeypatch, payload=b"numero,statut\nfixture,valide\n"
):
    _, _, tenant, _, actor, _, _, _, _ = environment
    intent = await register_import_intent(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        extension=".csv",
        file_sha256=hashlib.sha256(payload).hexdigest(),
        file_size=len(payload),
        sync_config_id=None,
    )
    monkeypatch.setattr(
        "app.services.dossier.import_intent._read_stored_import", AsyncMock(return_value=payload)
    )
    await confirm_import_uploaded(tenant, actor_id=actor, event_id=intent.id)
    settings = get_settings().model_copy(
        update={"notification_outbox_enabled": True, "dossier_durable_import_enabled": True}
    )
    monkeypatch.setattr("app.workers.import_dossier.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.dossier.import_service.get_settings", lambda: settings)
    return intent


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_IMPORT_ARQ") != "1", reason="requires isolated Redis fixture")
async def test_legacy_stage_is_idempotent_when_acknowledgement_fails(environment, monkeypatch):
    from redis.asyncio import Redis

    sessions, engine, tenant, _, _, _, _, _, dossier = environment
    host, port = _fixture_redis_address()
    redis = Redis(host=host, port=port, password="fixture-redis-2026")
    queue = f"{tenant.slug}:notification:dossier_changes"
    sync_id, history_id = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(
        "app.services.notification.legacy_migration.get_session_factory", lambda: sessions
    )
    async with engine.begin() as conn:
        await conn.execute(
            text(
                f"INSERT INTO {tenant.db_schema}.sync_logs (id,source_type,status) VALUES (:id,'csv','completed')"
            ),
            {"id": sync_id},
        )
        await conn.execute(
            text(
                f"INSERT INTO {tenant.db_schema}.dossier_history (id,dossier_id,sync_log_id,field_changed,old_value,new_value) VALUES (:id,:dossier,:sync,'statut','rejete','valide')"
            ),
            {"id": history_id, "dossier": dossier, "sync": sync_id},
        )
    raw = json.dumps(
        {
            "dossier_id": str(dossier),
            "numero": "fixture",
            "old_statut": "rejete",
            "new_statut": "valide",
            "sync_log_id": str(sync_id),
        }
    )

    class FailedAck:
        async def eval(self, script, *args):
            from app.services.notification.legacy_migration import _ACK_HEAD

            if script == _ACK_HEAD:
                raise ConnectionError("fixture")
            return await redis.eval(script, *args)

    try:
        await redis.rpush(queue, raw)
        assert await inspect_legacy_head(tenant, redis) == "ready"
        redis_text = Redis(
            host=host, port=port, password="fixture-redis-2026", decode_responses=True
        )
        try:
            assert await inspect_legacy_head(tenant, redis_text) == "ready"
        finally:
            await redis_text.aclose()
        assert await redis.llen(queue) == 1
        duplicate_history = uuid.uuid4()
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"INSERT INTO {tenant.db_schema}.dossier_history (id,dossier_id,sync_log_id,field_changed,old_value,new_value) VALUES (:id,:dossier,:sync,'statut','rejete','valide')"
                ),
                {"id": duplicate_history, "dossier": dossier, "sync": sync_id},
            )
        assert await inspect_legacy_head(tenant, redis) == "ambiguous_history"
        assert await stage_legacy_head(tenant, redis) == "unmatched"
        assert await redis.llen(queue) == 1
        async with engine.begin() as conn:
            await conn.execute(
                text(f"DELETE FROM {tenant.db_schema}.dossier_history WHERE id=:id"),
                {"id": duplicate_history},
            )
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "ALTER TABLE public.audit_logs ADD CONSTRAINT fixture_legacy_audit CHECK (action <> 'legacy_notif_stage')"
                    )
                )
            with pytest.raises(IntegrityError):
                await stage_legacy_head(tenant, redis)
        finally:
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "ALTER TABLE public.audit_logs DROP CONSTRAINT IF EXISTS fixture_legacy_audit"
                    )
                )
        assert await redis.llen(queue) == 1
        async with engine.connect() as conn:
            assert (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM public.notification_transitions WHERE tenant_id=:id"
                    ),
                    {"id": tenant.id},
                )
                == 0
            )
        with pytest.raises(ConnectionError):
            await stage_legacy_head(tenant, FailedAck())
        assert await redis.llen(queue) == 1
        assert await stage_legacy_head(tenant, redis) == "staged"
        assert await stage_legacy_head(tenant, redis) == "empty"

        class LostReply:
            async def eval(self, script, *args):
                from app.services.notification.legacy_migration import _ACK_HEAD

                result = await redis.eval(script, *args)
                if script == _ACK_HEAD:
                    raise ConnectionError("fixture response lost after acknowledgement")
                return result

        await redis.rpush(queue, raw)
        with pytest.raises(ConnectionError):
            await stage_legacy_head(tenant, LostReply())
        assert await stage_legacy_head(tenant, redis) == "empty"
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT state,reason_code FROM public.notification_transitions WHERE tenant_id=:tenant AND history_id=:history"
                    ),
                    {"tenant": tenant.id, "history": history_id},
                )
            ).one()
            assert tuple(row) == ("review", "legacy_delivery_unknown")
            assert (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM public.notification_outbox_events WHERE tenant_id=:tenant"
                    ),
                    {"tenant": tenant.id},
                )
                == 0
            )
            assert (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM public.audit_logs WHERE tenant_slug=:slug AND action='legacy_notif_stage'"
                    ),
                    {"slug": tenant.slug},
                )
                == 1
            )
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE public.notification_transitions SET state='pending', reason_code='review_retry' WHERE tenant_id=:tenant AND history_id=:history"
                ),
                {"tenant": tenant.id, "history": history_id},
            )
        await redis.rpush(queue, raw)
        assert await inspect_legacy_head(tenant, redis) == "conflict"
        assert await stage_legacy_head(tenant, redis) == "conflict"
        assert await redis.llen(queue) == 1
    finally:
        await redis.delete(queue)
        await redis.aclose()


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_IMPORT_ARQ") != "1", reason="requires isolated Redis fixture")
async def test_legacy_stage_leaves_unmatched_event_in_queue(environment, monkeypatch):
    from redis.asyncio import Redis

    sessions, _, tenant, _, _, _, _, _, dossier = environment
    host, port = _fixture_redis_address()
    redis = Redis(host=host, port=port, password="fixture-redis-2026")
    queue = f"{tenant.slug}:notification:dossier_changes"
    monkeypatch.setattr(
        "app.services.notification.legacy_migration.get_session_factory", lambda: sessions
    )
    raw = json.dumps(
        {
            "dossier_id": str(dossier),
            "numero": "fixture",
            "old_statut": "rejete",
            "new_statut": "valide",
            "sync_log_id": str(uuid.uuid4()),
        }
    )
    try:
        await redis.rpush(queue, raw)
        assert await inspect_legacy_head(tenant, redis) == "missing_history"
        assert await stage_legacy_head(tenant, redis) == "unmatched"
        assert await redis.lindex(queue, 0) == raw.encode()
        await redis.lpush(queue, "not-json")
        assert await inspect_legacy_head(tenant, redis) == "invalid"
        assert await redis.llen(queue) == 2
        await redis.lpush(queue, b"x" * 65537)
        assert await inspect_legacy_head(tenant, redis) == "invalid"
        assert await stage_legacy_head(tenant, redis) == "unmatched"
        assert await redis.llen(queue) == 3
    finally:
        await redis.delete(queue)
        await redis.aclose()


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("TEST_IMPORT_S3_ENDPOINT"), reason="requires isolated S3 fixture")
@pytest.mark.parametrize("use_config", [True, False])
async def test_http_real_s3_and_database_import_path(environment, monkeypatch, use_config):
    sessions, engine, tenant, _, actor, _, _, _, dossier = environment
    endpoint = os.environ["TEST_IMPORT_S3_ENDPOINT"]
    if endpoint not in {"127.0.0.1:19091", "fixture-minio:9000"}:
        raise RuntimeError("Refusing non-fixture S3 endpoint")
    storage = Minio(
        endpoint, access_key="fixtureadmin", secret_key="fixture-secret-2026", secure=False
    )
    await storage.make_bucket(tenant.minio_bucket)
    settings = get_settings().model_copy(
        update={"notification_outbox_enabled": True, "dossier_durable_import_enabled": True}
    )
    monkeypatch.setattr("app.api.v1.dossiers.get_settings", lambda: settings)
    monkeypatch.setattr("app.api.v1.dossiers.get_session_factory", lambda: sessions)
    monkeypatch.setattr("app.workers.import_dossier.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.dossier.import_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.dossier.import_intent.get_minio", lambda: storage)
    monkeypatch.setattr("app.core.minio.get_minio", lambda: storage)
    monkeypatch.setattr(
        "app.core.middleware.TenantResolver.from_tenant_id_header", AsyncMock(return_value=tenant)
    )
    from app.main import app

    admin = AdminTokenPayload(
        sub=str(actor),
        role="admin_tenant",
        tenant_id=str(tenant.id),
        exp=9999999999,
        iat=0,
        jti="test",
        type="access",
    )
    monkeypatch.setitem(app.dependency_overrides, get_current_admin, lambda: admin)
    headers = {
        "Authorization": "Bearer fixture",
        "X-Tenant-ID": str(tenant.id),
        "Idempotency-Key": str(uuid.uuid4()),
    }
    payload = (
        "Référence externe,État personnalisé\nfixture,valide\n"
        if use_config
        else 'numero,statut,raison_sociale\nfixture,valide,"=HYPERLINK(""https://example.com"")"\n'
    ).encode()
    worker = None
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            config = await client.post(
                "/api/v1/dossiers/sync-configs",
                headers=headers,
                json={
                    "column_mapping": {"Référence externe": "numero", "État personnalisé": "statut"}
                },
            )
            assert config.status_code == 201, config.text
            config_id = config.json()["id"]
            import_url = "/api/v1/dossiers/import-requests"
            if use_config:
                import_url += f"?sync_config_id={config_id}"
            response = await client.post(
                import_url,
                headers=headers,
                files={"file": ("fixture.csv", payload)},
            )
            assert response.status_code == 202, response.text
            request_id = response.json()["id"]
            assert response.json()["state"] == "queued"
            replay = await client.post(
                import_url,
                headers=headers,
                files={"file": ("fixture.csv", payload)},
            )
            assert replay.json()["id"] == request_id
            changed = await client.put(
                f"/api/v1/dossiers/sync-configs/{config_id}",
                headers=headers,
                json={
                    "column_mapping": {"Référence externe": "statut", "État personnalisé": "numero"}
                },
            )
            assert changed.status_code == 200, changed.text
            if os.getenv("TEST_IMPORT_ARQ") == "1":
                db = make_url(URL)
                targets = {
                    "127.0.0.1:19091": ("127.0.0.1", 55493, "127.0.0.1", 16389),
                    "fixture-minio:9000": ("fixture-postgres", 5432, "fixture-redis", 6379),
                }
                db_host, db_port, redis_host, redis_port = targets[endpoint]
                if (
                    db.host != db_host
                    or db.port != db_port
                    or not db.database.startswith("ragtest_")
                ):
                    raise RuntimeError("Refusing non-fixture worker database")
                worker_env = os.environ.copy()
                worker_env.update(
                    {
                        "ENVIRONMENT": "development",
                        "POSTGRES_HOST": db_host,
                        "POSTGRES_PORT": str(db_port),
                        "POSTGRES_DB": db.database,
                        "POSTGRES_USER": "fixture",
                        "POSTGRES_PASSWORD": "fixture-test",
                        "REDIS_HOST": redis_host,
                        "REDIS_PORT": str(redis_port),
                        "REDIS_PASSWORD": "fixture-redis-2026",
                        "MINIO_ENDPOINT": endpoint,
                        "MINIO_ROOT_USER": "fixtureadmin",
                        "MINIO_ROOT_PASSWORD": "fixture-secret-2026",
                        "MINIO_USE_SSL": "false",
                        "KMS_MASTER_KEY": "07" * 32,
                        "NOTIFICATION_OUTBOX_ENABLED": "true",
                        "DOSSIER_DURABLE_IMPORT_ENABLED": "true",
                    }
                )
                worker = await asyncio.to_thread(
                    subprocess.Popen,
                    [sys.executable, "-m", "arq", "app.workers.import_dossier.WorkerSettings"],
                    env=worker_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                for _ in range(50):
                    if worker.poll() is not None:
                        raise AssertionError(f"Fixture worker exited: {worker.returncode}")
                    async with engine.connect() as conn:
                        current = await conn.scalar(
                            text("SELECT state FROM public.dossier_import_requests WHERE id=:id"),
                            {"id": uuid.UUID(request_id)},
                        )
                    if current == "completed":
                        break
                    if current in {"review", "failed", "canceled"}:
                        raise AssertionError(f"Fixture import ended in {current}")
                    await asyncio.sleep(1)
                else:
                    raise AssertionError("Fixture worker did not complete the import")
            else:
                assert await process_one_durable_import({}) == "completed"
            status = await client.get(
                f"/api/v1/dossiers/import-requests/{request_id}", headers=headers
            )
            assert status.status_code == 200 and status.json()["state"] == "completed"
            assert "object_key" not in status.json()
        async with engine.connect() as conn:
            if not use_config:
                # Import keeps untrusted spreadsheet-looking text as data. Any
                # future spreadsheet export must neutralize it at that boundary.
                company = await conn.scalar(
                    text(f"SELECT raison_sociale FROM {tenant.db_schema}.dossiers WHERE id=:id"),
                    {"id": dossier},
                )
                assert company == '=HYPERLINK("https://example.com")'
            assert (
                await conn.scalar(
                    text(f"SELECT statut FROM {tenant.db_schema}.dossiers WHERE id=:id"),
                    {"id": dossier},
                )
                == "valide"
            )
            assert (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM public.notification_transitions WHERE tenant_id=:id"
                    ),
                    {"id": tenant.id},
                )
                == 1
            )
    finally:
        if worker is not None:
            worker.terminate()
            try:
                await asyncio.to_thread(worker.wait, timeout=10)
            except subprocess.TimeoutExpired:
                worker.kill()
                await asyncio.to_thread(worker.wait, timeout=10)
        async with engine.connect() as conn:
            keys = (
                (
                    await conn.execute(
                        text(
                            "SELECT object_key FROM public.dossier_import_requests WHERE tenant_id=:id"
                        ),
                        {"id": tenant.id},
                    )
                )
                .scalars()
                .all()
            )
        for key in keys:
            await storage.remove_object(tenant.minio_bucket, key)
        await storage.remove_bucket(tenant.minio_bucket)


@pytest.mark.asyncio
async def test_resume_interrupted_upload_requires_original_actor_and_exact_bytes(
    environment, monkeypatch
):
    _, _, tenant, _, actor, other_actor, _, _, _ = environment
    payload = b"numero,statut\nfixture,valide\n"
    intent = await register_import_intent(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        extension=".csv",
        file_sha256=hashlib.sha256(payload).hexdigest(),
        file_size=len(payload),
        sync_config_id=None,
    )
    upload = AsyncMock()
    monkeypatch.setattr(
        "app.services.dossier.import_intent.get_minio", lambda: MagicMock(put_object=upload)
    )
    monkeypatch.setattr(
        "app.services.dossier.import_intent._read_stored_import", AsyncMock(return_value=payload)
    )
    with pytest.raises(ImportIntentConflictError):
        await resume_durable_upload(
            tenant, actor_id=other_actor, event_id=intent.id, extension=".csv", contents=payload
        )
    with pytest.raises(ImportIntentConflictError):
        await resume_durable_upload(
            tenant, actor_id=actor, event_id=intent.id, extension=".csv", contents=b"other"
        )
    upload.assert_not_awaited()
    resumed = await resume_durable_upload(
        tenant, actor_id=actor, event_id=intent.id, extension=".csv", contents=payload
    )
    assert resumed.id == intent.id and resumed.state == "queued"
    repeated = await resume_durable_upload(
        tenant, actor_id=actor, event_id=intent.id, extension=".csv", contents=payload
    )
    assert repeated.id == intent.id and repeated.state == "queued"
    upload.assert_awaited_once()


@pytest.mark.asyncio
async def test_durable_import_api_replay_and_tenant_isolation(environment, monkeypatch):
    sessions, _, tenant, _, actor, _, _, _, _ = environment
    settings = get_settings().model_copy(
        update={"notification_outbox_enabled": True, "dossier_durable_import_enabled": True}
    )
    monkeypatch.setattr("app.api.v1.dossiers.get_settings", lambda: settings)
    monkeypatch.setattr("app.api.v1.dossiers.get_session_factory", lambda: sessions)
    monkeypatch.setattr(
        "app.services.dossier.import_intent.get_minio", lambda: MagicMock(put_object=AsyncMock())
    )
    payload = b"numero,statut\nfixture,valide\n"
    monkeypatch.setattr(
        "app.services.dossier.import_intent._read_stored_import", AsyncMock(return_value=payload)
    )
    admin = AdminTokenPayload(
        sub=str(actor),
        role="admin_tenant",
        tenant_id=str(tenant.id),
        exp=9999999999,
        iat=0,
        jti="test",
        type="access",
    )
    key = uuid.uuid4()

    async def send(contents):
        return await create_import_request(
            file=UploadFile(filename="test.csv", file=io.BytesIO(contents)),
            request_key=key,
            sync_config_id=None,
            tenant=tenant,
            admin=admin,
        )

    first = await send(payload)
    assert first["state"] == "queued"
    assert await send(payload) == first
    with pytest.raises(HTTPException) as exc:
        await send(b"autre")
    assert exc.value.status_code == 409
    state = await get_import_request(uuid.UUID(first["id"]), tenant, admin)
    assert state["state"] == "queued"
    assert "object_key" not in state and "file_sha256" not in state
    monkeypatch.setattr(
        "app.api.v1.dossiers.get_settings",
        lambda: settings.model_copy(update={"dossier_durable_import_enabled": False}),
    )
    assert (await get_import_request(uuid.UUID(first["id"]), tenant, admin))["state"] == "queued"
    other = TenantContext(
        id=uuid.uuid4(), slug="otherfixture", name="Other", status="active", whatsapp_config=None
    )
    history = await list_import_reviews(
        page=1, page_size=10, scope="all", tenant=tenant, admin=admin
    )
    other_history = await list_import_reviews(
        page=1, page_size=10, scope="all", tenant=other, admin=admin
    )
    review_only = await list_import_reviews(
        page=1, page_size=10, scope="review", tenant=tenant, admin=admin
    )
    assert history["total"] == 1 and history["items"][0]["state"] == "queued"
    assert other_history["total"] == 0 and review_only["total"] == 0
    assert "object_key" not in history["items"][0] and "file_sha256" not in history["items"][0]
    with pytest.raises(HTTPException) as exc:
        await get_import_request(uuid.UUID(first["id"]), other, admin)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_IMPORT_ARQ") != "1", reason="requires isolated Redis fixture")
async def test_cutover_inventory_detects_all_unreconciled_stores(environment, monkeypatch):
    from redis.asyncio import Redis

    from app.scripts.check_dossier_cutover import collect_inventory

    sessions, engine, tenant, _, _, _, _, _, _ = environment
    monkeypatch.setattr("app.scripts.check_dossier_cutover.get_session_factory", lambda: sessions)
    host, port = _fixture_redis_address()
    redis = Redis(host=host, port=port, password="fixture-redis-2026")
    queue = f"{tenant.slug}:notification:dossier_changes"
    import_queue = "arq:queue:dossier-import"

    class Storage:
        pending = False

        async def bucket_exists(self, bucket):
            return bucket == tenant.minio_bucket

        async def list_objects(self, bucket, prefix, recursive):
            yield None  # miniopy_async emits an empty page as None
            if self.pending and prefix == "imports/pending/":
                yield MagicMock(object_name="synthetic")

    storage = Storage()
    try:
        clear = await collect_inventory(redis, storage)
        assert clear.clear
        await redis.rpush(queue, "synthetic event")
        await redis.zadd(import_queue, {"synthetic job": 1})
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"INSERT INTO {tenant.db_schema}.sync_configs (id,column_mapping,schedule_cron) VALUES (:id,'{{}}','0 6 * * *')"
                ),
                {"id": uuid.uuid4()},
            )
            await conn.execute(
                text(
                    f"INSERT INTO {tenant.db_schema}.sync_logs (id,source_type,status) VALUES (:id,'csv','pending')"
                ),
                {"id": uuid.uuid4()},
            )
        storage.pending = True
        result = await collect_inventory(redis, storage)
        assert not result.clear
        assert result.redis_notification_items == result.import_queue_items == 1
        assert result.scheduled_configs == result.unfinished_syncs == 1
        assert result.buckets_with_pending_files == 1
        assert tenant.slug not in str(result)
        await redis.delete(queue)
        await redis.set(queue, "wrong redis type")
        with pytest.raises(Exception, match="WRONGTYPE"):
            await collect_inventory(redis, storage)
    finally:
        await redis.delete(queue, import_queue)
        await redis.aclose()


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_IMPORT_ARQ") != "1", reason="requires isolated storage fixture")
async def test_cutover_inventory_distinguishes_real_empty_and_nonempty_buckets(
    environment, monkeypatch
):
    from redis.asyncio import Redis

    from app.scripts.check_dossier_cutover import collect_inventory

    sessions, _, tenant, _, _, _, _, _, _ = environment
    monkeypatch.setattr("app.scripts.check_dossier_cutover.get_session_factory", lambda: sessions)
    host, port = _fixture_redis_address()
    redis = Redis(host=host, port=port, password="fixture-redis-2026")
    storage = Minio(
        os.environ["TEST_IMPORT_S3_ENDPOINT"],
        access_key="fixtureadmin",
        secret_key="fixture-secret-2026",
        secure=False,
    )
    key = "imports/pending/fixture.csv"
    await storage.make_bucket(tenant.minio_bucket)
    try:
        assert (await collect_inventory(redis, storage)).clear
        await storage.put_object(tenant.minio_bucket, key, io.BytesIO(b"fixture"), length=7)
        assert (await collect_inventory(redis, storage)).buckets_with_pending_files == 1
    finally:
        await storage.remove_object(tenant.minio_bucket, key)
        await storage.remove_bucket(tenant.minio_bucket)
        await redis.aclose()


@pytest.mark.asyncio
async def test_legacy_import_exception_rolls_back_every_row_and_does_not_publish(
    environment, monkeypatch
):
    _, engine, tenant, _, _, _, _, _, dossier = environment
    sync_id = uuid.uuid4()
    settings = get_settings().model_copy(update={"notification_outbox_enabled": False})
    monkeypatch.setattr("app.services.dossier.import_service.get_settings", lambda: settings)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                f"INSERT INTO {tenant.db_schema}.sync_logs (id,source_type,status) VALUES (:id,'csv','pending')"
            ),
            {"id": sync_id},
        )
    service = DossierImportService()
    publish = AsyncMock()
    monkeypatch.setattr(service, "_publish_notifications", publish)
    original_update = service._update_dossier

    def fail_after_mutation(*args, **kwargs):
        original_update(*args, **kwargs)
        raise RuntimeError("synthetic failure after staging history and notification")

    monkeypatch.setattr(service, "_update_dossier", fail_after_mutation)
    rows = [
        DossierImportRow(row_number=2, numero="new-fixture", statut="valide"),
        DossierImportRow(row_number=3, numero="fixture", statut="valide"),
    ]
    with pytest.raises(RuntimeError, match="synthetic failure"):
        await service.import_dossiers(rows, sync_id, tenant)
    publish.assert_not_awaited()
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text(f"SELECT statut FROM {tenant.db_schema}.dossiers WHERE id=:id"),
                {"id": dossier},
            )
            == "rejete"
        )
        assert (
            await conn.scalar(
                text(f"SELECT count(*) FROM {tenant.db_schema}.dossiers WHERE numero='new-fixture'")
            )
            == 0
        )
        assert (
            await conn.scalar(
                text(
                    f"SELECT count(*) FROM {tenant.db_schema}.dossier_history WHERE sync_log_id=:id"
                ),
                {"id": sync_id},
            )
            == 0
        )
        assert (
            await conn.scalar(
                text(f"SELECT status FROM {tenant.db_schema}.sync_logs WHERE id=:id"),
                {"id": sync_id},
            )
            == "pending"
        )


@pytest.mark.asyncio
async def test_durable_import_worker_applies_once_with_stable_journal(environment, monkeypatch):
    _, engine, tenant, _, _, _, _, _, dossier = environment
    intent = await _queue_durable_import(environment, monkeypatch)
    assert await process_one_durable_import({}) == "completed"
    assert await process_one_durable_import({}) == "empty"
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT state,attempts,sync_log_id,outcome_code FROM public.dossier_import_requests WHERE id=:id"
                ),
                {"id": intent.id},
            )
        ).one()
        assert (
            row.state == "completed"
            and row.attempts == 1
            and row.sync_log_id is not None
            and row.outcome_code == "imported"
        )
        assert (
            await conn.scalar(
                text(f"SELECT statut FROM {tenant.db_schema}.dossiers WHERE id=:id"),
                {"id": dossier},
            )
            == "valide"
        )
        assert (
            await conn.scalar(
                text("SELECT count(*) FROM public.notification_transitions WHERE tenant_id=:id"),
                {"id": tenant.id},
            )
            == 1
        )
        assert (
            await conn.scalar(
                text(f"SELECT status FROM {tenant.db_schema}.sync_logs WHERE id=:id"),
                {"id": row.sync_log_id},
            )
            == "completed"
        )


@pytest.mark.asyncio
async def test_durable_import_rejects_invalid_phone_with_auditable_row_error(
    environment, monkeypatch
):
    _, engine, tenant, _, _, _, _, _, dossier = environment
    async with engine.connect() as conn:
        previous = await conn.scalar(
            text(f"SELECT statut FROM {tenant.db_schema}.dossiers WHERE id=:id"), {"id": dossier}
        )
    payload = b"numero,statut,phone\nfixture,valide,+212612345\n"
    intent = await _queue_durable_import(environment, monkeypatch, payload)

    assert await process_one_durable_import({}) == "completed"
    async with engine.connect() as conn:
        actual = await conn.scalar(
            text(f"SELECT statut FROM {tenant.db_schema}.dossiers WHERE id=:id"), {"id": dossier}
        )
        sync = (
            await conn.execute(
                text(
                    f"SELECT s.rows_updated,s.rows_errored,s.error_details FROM {tenant.db_schema}.sync_logs s "
                    "JOIN public.dossier_import_requests r ON r.sync_log_id=s.id WHERE r.id=:id"
                ),
                {"id": intent.id},
            )
        ).one()
        transitions = await conn.scalar(
            text("SELECT count(*) FROM public.notification_transitions WHERE tenant_id=:id"),
            {"id": tenant.id},
        )
    assert actual == previous
    assert (sync.rows_updated, sync.rows_errored) == (0, 1)
    assert sync.error_details["errors"][0]["field"] == "phone"
    assert "+212612345" not in str(sync.error_details)
    assert transitions == 0


@pytest.mark.asyncio
async def test_review_verifies_committed_journal_without_replaying(environment, monkeypatch):
    sessions, engine, tenant, _, actor, _, _, _, dossier = environment
    intent = await _queue_durable_import(environment, monkeypatch)
    monkeypatch.setattr("app.services.dossier.import_review.get_session_factory", lambda: sessions)
    monkeypatch.setattr(
        "app.services.dossier.import_leases.finalize_import_from_journal",
        AsyncMock(side_effect=RuntimeError("simulated interruption")),
    )
    assert await process_one_durable_import({}) == "review"
    decisions = await asyncio.gather(
        *(review_import(tenant, intent.id, actor, "verify_completed") for _ in range(2)),
        return_exceptions=True,
    )
    assert sum(decision == "completed" for decision in decisions) == 1
    assert sum(isinstance(decision, ImportReviewConflictError) for decision in decisions) == 1
    with pytest.raises(ImportReviewConflictError):
        await review_import(tenant, intent.id, actor, "verify_completed")
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text(f"SELECT statut FROM {tenant.db_schema}.dossiers WHERE id=:id"),
                {"id": dossier},
            )
            == "valide"
        )
        assert (
            await conn.scalar(
                text("SELECT count(*) FROM public.notification_transitions WHERE tenant_id=:id"),
                {"id": tenant.id},
            )
            == 1
        )
        assert (
            await conn.scalar(
                text(
                    "SELECT count(*) FROM public.audit_logs WHERE action='import_reviewed' AND resource_id=:id"
                ),
                {"id": str(intent.id)},
            )
            == 1
        )


@pytest.mark.asyncio
async def test_review_without_journal_is_not_success_and_audit_is_atomic(environment, monkeypatch):
    sessions, engine, tenant, _, actor, other_actor, _, _, _ = environment
    intent = await _queue_durable_import(environment, monkeypatch)
    monkeypatch.setattr("app.services.dossier.import_review.get_session_factory", lambda: sessions)
    monkeypatch.setattr("app.api.v1.dossiers.get_session_factory", lambda: sessions)
    async with sessions.begin() as session:
        await claim_next_import(session)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE public.dossier_import_requests SET lease_until=clock_timestamp()-interval '1 second' WHERE id=:id"
            ),
            {"id": intent.id},
        )
    async with sessions.begin() as session:
        await quarantine_expired_imports(session)
    admin = AdminTokenPayload(
        sub=str(actor),
        role="admin_tenant",
        tenant_id=str(tenant.id),
        exp=9999999999,
        iat=0,
        jti="test",
        type="access",
    )
    other_tenant = TenantContext(
        id=uuid.uuid4(), slug="otherfixture", name="Other", status="active", whatsapp_config=None
    )
    own = await list_import_reviews(page=1, page_size=20, tenant=tenant, admin=admin)
    other = await list_import_reviews(page=1, page_size=20, tenant=other_tenant, admin=admin)
    assert own["total"] == 1 and own["items"][0]["id"] == str(intent.id)
    assert other["total"] == 0 and other["items"] == []
    with pytest.raises(ImportReviewConflictError):
        await review_import(tenant, intent.id, actor, "verify_completed")
    with pytest.raises(ImportReviewConflictError):
        await review_import(tenant, intent.id, other_actor, "close_unconfirmed")
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "ALTER TABLE public.audit_logs ADD CONSTRAINT test_import_review_audit CHECK (action <> 'import_reviewed')"
                )
            )
        with pytest.raises(IntegrityError):
            await review_import(tenant, intent.id, actor, "close_unconfirmed")
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "ALTER TABLE public.audit_logs DROP CONSTRAINT IF EXISTS test_import_review_audit"
                )
            )
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT state FROM public.dossier_import_requests WHERE id=:id"),
                {"id": intent.id},
            )
            == "review"
        )
    assert await review_import(tenant, intent.id, actor, "close_unconfirmed") == "canceled"
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT outcome_code FROM public.dossier_import_requests WHERE id=:id"),
                {"id": intent.id},
            )
            == "closed_unconfirmed"
        )


@pytest.mark.asyncio
async def test_durable_import_rechecks_actor_before_data_commit(environment, monkeypatch):
    _, engine, tenant, _, actor, _, _, _, dossier = environment
    intent = await _queue_durable_import(environment, monkeypatch)

    async def read_and_revoke(*args, **kwargs):
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE public.admins SET is_active=false WHERE id=:id"), {"id": actor}
            )
        return b"numero,statut\nfixture,valide\n"

    monkeypatch.setattr("app.services.dossier.import_intent._read_stored_import", read_and_revoke)
    assert await process_one_durable_import({}) == "review"
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT state FROM public.dossier_import_requests WHERE id=:id"),
                {"id": intent.id},
            )
            == "review"
        )
        assert (
            await conn.scalar(
                text(f"SELECT statut FROM {tenant.db_schema}.dossiers WHERE id=:id"),
                {"id": dossier},
            )
            == "rejete"
        )
        assert (
            await conn.scalar(
                text("SELECT count(*) FROM public.notification_transitions WHERE tenant_id=:id"),
                {"id": tenant.id},
            )
            == 0
        )


@pytest.mark.asyncio
async def test_expired_import_rolls_back_dossier_and_transition(environment, monkeypatch):
    sessions, engine, tenant, _, _, _, _, _, dossier = environment
    intent = await _queue_durable_import(environment, monkeypatch)

    async def shorten_lease(*args, **kwargs):
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE public.dossier_import_requests SET lease_until=clock_timestamp()+interval '1 second' WHERE id=:id"
                ),
                {"id": intent.id},
            )
        return b"numero,statut\nfixture,valide\n"

    original = DossierImportService._process_batch

    async def slow_batch(self, *args, **kwargs):
        await original(self, *args, **kwargs)
        await asyncio.sleep(2)

    monkeypatch.setattr("app.services.dossier.import_intent._read_stored_import", shorten_lease)
    monkeypatch.setattr(DossierImportService, "_process_batch", slow_batch)
    assert await process_one_durable_import({}) == "await_reaper"
    async with sessions.begin() as session:
        assert await quarantine_expired_imports(session) == 1
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT state FROM public.dossier_import_requests WHERE id=:id"),
                {"id": intent.id},
            )
            == "review"
        )
        assert (
            await conn.scalar(
                text(f"SELECT statut FROM {tenant.db_schema}.dossiers WHERE id=:id"),
                {"id": dossier},
            )
            == "rejete"
        )
        assert (
            await conn.scalar(
                text("SELECT count(*) FROM public.notification_transitions WHERE tenant_id=:id"),
                {"id": tenant.id},
            )
            == 0
        )


@pytest.mark.asyncio
async def test_durable_import_rejects_changed_stored_file(environment, monkeypatch):
    _, engine, tenant, _, _, _, _, _, dossier = environment
    intent = await _queue_durable_import(environment, monkeypatch)
    monkeypatch.setattr(
        "app.services.dossier.import_intent._read_stored_import",
        AsyncMock(return_value=b"numero,statut\nfixture,rejete\n"),
    )
    assert await process_one_durable_import({}) == "review"
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT state FROM public.dossier_import_requests WHERE id=:id"),
                {"id": intent.id},
            )
            == "review"
        )
        assert (
            await conn.scalar(
                text(f"SELECT statut FROM {tenant.db_schema}.dossiers WHERE id=:id"),
                {"id": dossier},
            )
            == "rejete"
        )
        assert (
            await conn.scalar(
                text("SELECT count(*) FROM public.notification_transitions WHERE tenant_id=:id"),
                {"id": tenant.id},
            )
            == 0
        )


@pytest.mark.asyncio
async def test_import_execution_reservation_rolls_back_when_audit_fails(environment, monkeypatch):
    sessions, engine, _, _, _, _, _, _, _ = environment
    intent = await _queue_durable_import(environment, monkeypatch)
    async with sessions.begin() as session:
        claim = await claim_next_import(session)
    constraint = "test_import_execution_audit"
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"ALTER TABLE public.audit_logs ADD CONSTRAINT {constraint} CHECK (action <> 'import_started')"
                )
            )
        with pytest.raises(IntegrityError):
            async with sessions.begin() as session:
                await reserve_import_execution(session, claim)
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT IF EXISTS {constraint}")
            )
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text(
                    "SELECT execution_started_at FROM public.dossier_import_requests WHERE id=:id"
                ),
                {"id": intent.id},
            )
            is None
        )
    async with sessions.begin() as session:
        assert await reserve_import_execution(session, claim) is not None


@pytest.mark.asyncio
async def test_import_reservation_is_single_use_and_requires_matching_journal(
    environment, monkeypatch
):
    sessions, engine, _, _, _, _, _, _, _ = environment
    await _queue_durable_import(environment, monkeypatch)
    async with sessions.begin() as session:
        claim = await claim_next_import(session)

    async def reserve():
        try:
            async with sessions.begin() as session:
                return await reserve_import_execution(session, claim)
        except ImportClaimLostError:
            return None

    results = await asyncio.gather(*(reserve() for _ in range(5)))
    assert sum(result is not None for result in results) == 1
    with pytest.raises(ImportClaimLostError):
        async with sessions.begin() as session:
            await finalize_import_from_journal(session, claim)
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT state FROM public.dossier_import_requests WHERE id=:id"),
                {"id": claim.id},
            )
            == "processing"
        )


@pytest.mark.asyncio
async def test_import_claim_requires_current_actor(environment, monkeypatch):
    sessions, engine, tenant, _, actor, _, _, _, _ = environment
    payload = b"fixture"
    intent = await register_import_intent(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        extension=".csv",
        file_sha256=hashlib.sha256(payload).hexdigest(),
        file_size=len(payload),
        sync_config_id=None,
    )
    monkeypatch.setattr(
        "app.services.dossier.import_intent._read_stored_import", AsyncMock(return_value=payload)
    )
    await confirm_import_uploaded(tenant, actor_id=actor, event_id=intent.id)
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE public.admins SET is_active=false WHERE id=:id"), {"id": actor}
        )
    async with sessions.begin() as session:
        assert await claim_next_import(session) is None
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT state,attempts,outcome_code FROM public.dossier_import_requests WHERE id=:id"
                ),
                {"id": intent.id},
            )
        ).one()
        assert tuple(row) == ("review", 0, "actor_unavailable")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_action", ["import_claim", "import_expired"])
async def test_import_claim_and_expiry_are_atomic_with_audit(
    environment, monkeypatch, failure_action
):
    sessions, engine, tenant, _, actor, _, _, _, _ = environment
    payload = b"fixture"
    intent = await register_import_intent(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        extension=".csv",
        file_sha256=hashlib.sha256(payload).hexdigest(),
        file_size=len(payload),
        sync_config_id=None,
    )
    monkeypatch.setattr(
        "app.services.dossier.import_intent._read_stored_import", AsyncMock(return_value=payload)
    )
    await confirm_import_uploaded(tenant, actor_id=actor, event_id=intent.id)
    if failure_action == "import_expired":
        async with sessions.begin() as session:
            assert await claim_next_import(session) is not None
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE public.dossier_import_requests SET lease_until=clock_timestamp()-interval '1 second' WHERE id=:id"
                ),
                {"id": intent.id},
            )
    constraint = "test_import_claim_audit"
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"ALTER TABLE public.audit_logs ADD CONSTRAINT {constraint} CHECK (action <> '{failure_action}')"
                )
            )
        with pytest.raises(IntegrityError):
            async with sessions.begin() as session:
                if failure_action == "import_claim":
                    await claim_next_import(session)
                else:
                    await quarantine_expired_imports(session)
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT state,attempts FROM public.dossier_import_requests WHERE id=:id"),
                    {"id": intent.id},
                )
            ).one()
            assert tuple(row) == (
                ("queued", 0) if failure_action == "import_claim" else ("processing", 1)
            )
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT IF EXISTS {constraint}")
            )


@pytest.mark.asyncio
async def test_import_claims_serialize_per_institution_and_expiry_requires_review(
    environment, monkeypatch
):
    sessions, engine, tenant, _, actor, _, _, _, _ = environment
    foreign_id, foreign_actor = uuid.uuid4(), uuid.uuid4()
    foreign_slug = "nf" + foreign_id.hex[:16]
    foreign = TenantContext(foreign_id, foreign_slug, "Foreign", "active", None)
    payload = b"fixture"
    monkeypatch.setattr(
        "app.services.dossier.import_intent._read_stored_import", AsyncMock(return_value=payload)
    )

    async def queue(target, owner):
        intent = await register_import_intent(
            target,
            actor_id=owner,
            request_key=uuid.uuid4(),
            extension=".csv",
            file_sha256=hashlib.sha256(payload).hexdigest(),
            file_size=len(payload),
            sync_config_id=None,
        )
        await confirm_import_uploaded(target, actor_id=owner, event_id=intent.id)
        return intent

    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO public.tenants (id,name,slug,region,status) VALUES (:id,'Foreign',:slug,'Test','active')"
                ),
                {"id": foreign_id, "slug": foreign_slug},
            )
            await conn.execute(
                text(
                    "INSERT INTO public.admins (id,email,password_hash,full_name,role,tenant_id,is_active) VALUES (:id,:email,'fixture','Foreign','admin_tenant',:tenant,true)"
                ),
                {
                    "id": foreign_actor,
                    "email": f"{foreign_actor.hex}@fixture.test",
                    "tenant": foreign_id,
                },
            )
        await queue(tenant, actor)
        await queue(tenant, actor)
        await queue(foreign, foreign_actor)

        async def claim():
            async with sessions.begin() as session:
                return await claim_next_import(session)

        results = await asyncio.gather(*(claim() for _ in range(12)))
        claims = [result for result in results if result is not None]
        assert len(claims) == 2 and {item.tenant_id for item in claims} == {tenant.id, foreign_id}
        first = next(item for item in claims if item.tenant_id == tenant.id)
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE public.dossier_import_requests SET lease_until=clock_timestamp()-interval '1 second' WHERE id=:id"
                ),
                {"id": first.id},
            )
        async with sessions.begin() as session:
            assert await quarantine_expired_imports(session) == 1
        async with sessions.begin() as session:
            assert await claim_next_import(session) is None
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT state,attempts,outcome_code FROM public.dossier_import_requests WHERE id=:id"
                    ),
                    {"id": first.id},
                )
            ).one()
            assert tuple(row) == ("review", 1, "lease_expired")
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM public.audit_logs WHERE tenant_slug=:slug"),
                {"slug": foreign_slug},
            )
            await conn.execute(
                text("DELETE FROM public.dossier_import_requests WHERE tenant_id=:id"),
                {"id": foreign_id},
            )
            await conn.execute(
                text("DELETE FROM public.admins WHERE id=:id"), {"id": foreign_actor}
            )
            await conn.execute(text("DELETE FROM public.tenants WHERE id=:id"), {"id": foreign_id})


@pytest.mark.asyncio
async def test_upload_retry_after_ambiguous_storage_response_reuses_same_object(
    environment, monkeypatch
):
    _, engine, tenant, _, actor, _, _, _, _ = environment
    key = uuid.uuid4()
    objects = {}
    calls = 0

    async def put_object(*, bucket_name, object_name, data, length, content_type):
        nonlocal calls
        calls += 1
        objects[(bucket_name, object_name)] = data.read()
        if calls == 1:
            raise TimeoutError("response lost")

    async def read_object(bucket, object_key, *, limit):
        return objects[(bucket, object_key)]

    monkeypatch.setattr(
        "app.services.dossier.import_intent.get_minio", lambda: MagicMock(put_object=put_object)
    )
    monkeypatch.setattr("app.services.dossier.import_intent._read_stored_import", read_object)

    async def upload(payload):
        return await upload_durable_import(
            tenant,
            actor_id=actor,
            request_key=key,
            extension=".csv",
            contents=payload,
            sync_config_id=None,
        )

    with pytest.raises(ImportStorageVerificationError):
        await upload(b"fixture")
    with pytest.raises(ImportIntentConflictError):
        await upload(b"changed")
    outcome = await upload(b"fixture")
    assert outcome.state == "queued" and calls == 2 and len(objects) == 1
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT count(*) FROM public.dossier_import_requests WHERE tenant_id=:id"),
                {"id": tenant.id},
            )
            == 1
        )
        assert (
            await conn.scalar(
                text(
                    "SELECT count(*) FROM public.audit_logs WHERE tenant_slug=:slug AND action='import_queued'"
                ),
                {"slug": tenant.slug},
            )
            == 1
        )


@pytest.mark.asyncio
async def test_durable_cutover_rejects_active_schedules(environment, monkeypatch):
    from app.api.v1.dossiers import create_sync_config, update_sync_config
    from app.schemas.sync import SyncConfigCreate, SyncConfigUpdate
    from app.workers.import_dossier import assert_no_active_legacy_schedules

    _, engine, tenant, _, actor, _, _, _, _ = environment
    settings = get_settings().model_copy(update={"dossier_durable_import_enabled": True})
    monkeypatch.setattr("app.api.v1.dossiers.get_settings", lambda: settings)
    admin = AdminTokenPayload(
        sub=str(actor),
        role="admin_tenant",
        tenant_id=str(tenant.id),
        exp=9999999999,
        iat=0,
        jti="test",
        type="access",
    )
    await assert_no_active_legacy_schedules()
    with pytest.raises(HTTPException) as exc:
        await create_sync_config(
            SyncConfigCreate(column_mapping={}, schedule_cron="0 6 * * *"), tenant, admin
        )
    assert exc.value.status_code == 409
    unscheduled = await create_sync_config(SyncConfigCreate(column_mapping={}), tenant, admin)
    with pytest.raises(HTTPException) as exc:
        await update_sync_config(unscheduled.id, SyncConfigUpdate(schedule_cron=""), tenant, admin)
    assert exc.value.status_code == 409
    config_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                f"INSERT INTO {tenant.db_schema}.sync_configs (id,column_mapping,is_active,schedule_cron) VALUES (:id,'{{}}'::jsonb,true,'0 6 * * *')"
            ),
            {"id": config_id},
        )
    with pytest.raises(RuntimeError, match="scheduled dossier import"):
        await assert_no_active_legacy_schedules()
    with pytest.raises(HTTPException) as exc:
        await update_sync_config(
            config_id, SyncConfigUpdate(watched_folder="imports/pending/"), tenant, admin
        )
    assert exc.value.status_code == 409
    await update_sync_config(config_id, SyncConfigUpdate(is_active=False), tenant, admin)
    await assert_no_active_legacy_schedules()
    # An empty string is still non-NULL to the worker's startup guard.
    await update_sync_config(config_id, SyncConfigUpdate(schedule_cron=""), tenant, admin)
    with pytest.raises(HTTPException) as exc:
        await update_sync_config(config_id, SyncConfigUpdate(is_active=True), tenant, admin)
    assert exc.value.status_code == 409
    await update_sync_config(config_id, SyncConfigUpdate(schedule_cron="0 6 * * *"), tenant, admin)
    with pytest.raises(HTTPException) as exc:
        await update_sync_config(config_id, SyncConfigUpdate(is_active=True), tenant, admin)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_stale_upload_quarantine_and_retry_refresh(environment):
    from app.services.dossier.import_leases import quarantine_stale_uploads

    sessions, engine, tenant, _, actor, _, _, _, _ = environment
    key = uuid.uuid4()
    params = dict(
        actor_id=actor,
        request_key=key,
        extension=".csv",
        file_sha256=hashlib.sha256(b"fixture").hexdigest(),
        file_size=7,
        sync_config_id=None,
    )
    event = await register_import_intent(tenant, **params)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE public.dossier_import_requests SET updated_at=now()-interval '31 minutes' WHERE id=:id"
            ),
            {"id": event.id},
        )
    await register_import_intent(tenant, **params)
    async with sessions() as session:
        assert await quarantine_stale_uploads(session) == 0
        await session.commit()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE public.dossier_import_requests SET updated_at=now()-interval '31 minutes' WHERE id=:id"
            ),
            {"id": event.id},
        )
        await conn.execute(
            text(
                "ALTER TABLE public.audit_logs ADD CONSTRAINT test_upload_expiry CHECK (action <> 'import_upload_stale')"
            )
        )
    try:
        async with sessions() as session:
            with pytest.raises(IntegrityError):
                await quarantine_stale_uploads(session)
            await session.rollback()
        async with engine.connect() as conn:
            assert (
                await conn.scalar(
                    text("SELECT state FROM public.dossier_import_requests WHERE id=:id"),
                    {"id": event.id},
                )
                == "uploading"
            )
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text("ALTER TABLE public.audit_logs DROP CONSTRAINT test_upload_expiry")
            )
    async with sessions() as session:
        assert await quarantine_stale_uploads(session) == 1
        await session.commit()
    replay = await register_import_intent(tenant, **params)
    assert replay.state == "review"
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT outcome_code FROM public.dossier_import_requests WHERE id=:id"),
                {"id": event.id},
            )
            == "upload_unconfirmed"
        )
        assert (
            await conn.scalar(
                text(
                    "SELECT count(*) FROM public.audit_logs WHERE action='import_upload_stale' AND resource_id=:id"
                ),
                {"id": str(event.id)},
            )
            == 1
        )


@pytest.mark.asyncio
async def test_import_upload_verification_is_idempotent_and_audited(environment, monkeypatch):
    _, engine, tenant, _, actor, _, _, _, _ = environment
    payload = b"fixture,content\n1,2\n"
    intent = await register_import_intent(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        extension=".csv",
        file_sha256=hashlib.sha256(payload).hexdigest(),
        file_size=len(payload),
        sync_config_id=None,
    )
    reader = AsyncMock(return_value=payload)
    monkeypatch.setattr("app.services.dossier.import_intent._read_stored_import", reader)
    outcomes = await asyncio.gather(
        *(confirm_import_uploaded(tenant, actor_id=actor, event_id=intent.id) for _ in range(5))
    )
    assert sum(item.created for item in outcomes) == 1 and all(
        item.state == "queued" for item in outcomes
    )
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text(
                    "SELECT count(*) FROM public.audit_logs WHERE action='import_queued' AND tenant_slug=:slug"
                ),
                {"slug": tenant.slug},
            )
            == 1
        )
    prior_calls = reader.await_count
    assert (
        await confirm_import_uploaded(tenant, actor_id=actor, event_id=intent.id)
    ).state == "queued"
    assert reader.await_count == prior_calls


@pytest.mark.asyncio
async def test_import_upload_mismatch_and_audit_failure_do_not_queue(environment, monkeypatch):
    _, engine, tenant, _, actor, _, _, _, _ = environment
    payload = b"fixture"
    intent = await register_import_intent(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        extension=".csv",
        file_sha256=hashlib.sha256(payload).hexdigest(),
        file_size=len(payload),
        sync_config_id=None,
    )
    reader = AsyncMock(return_value=b"wrong!!")
    monkeypatch.setattr("app.services.dossier.import_intent._read_stored_import", reader)
    with pytest.raises(ImportStorageVerificationError):
        await confirm_import_uploaded(tenant, actor_id=actor, event_id=intent.id)
    reader.return_value = payload
    constraint = "test_import_queued_audit"
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"ALTER TABLE public.audit_logs ADD CONSTRAINT {constraint} CHECK (action <> 'import_queued')"
                )
            )
        with pytest.raises(IntegrityError):
            await confirm_import_uploaded(tenant, actor_id=actor, event_id=intent.id)
        async with engine.connect() as conn:
            assert (
                await conn.scalar(
                    text("SELECT state FROM public.dossier_import_requests WHERE id=:id"),
                    {"id": intent.id},
                )
                == "uploading"
            )
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT IF EXISTS {constraint}")
            )


@pytest.mark.asyncio
async def test_import_upload_rechecks_actor_after_storage_read(environment, monkeypatch):
    _, engine, tenant, _, actor, _, _, _, _ = environment
    payload = b"fixture"
    intent = await register_import_intent(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        extension=".csv",
        file_sha256=hashlib.sha256(payload).hexdigest(),
        file_size=len(payload),
        sync_config_id=None,
    )
    started, proceed = asyncio.Event(), asyncio.Event()

    async def read(*args, **kwargs):
        started.set()
        await proceed.wait()
        return payload

    monkeypatch.setattr("app.services.dossier.import_intent._read_stored_import", read)
    task = asyncio.create_task(confirm_import_uploaded(tenant, actor_id=actor, event_id=intent.id))
    try:
        await asyncio.wait_for(started.wait(), 3)
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE public.admins SET is_active=false WHERE id=:id"), {"id": actor}
            )
        proceed.set()
        with pytest.raises(ImportIntentConflictError):
            await task
        async with engine.connect() as conn:
            assert (
                await conn.scalar(
                    text("SELECT state FROM public.dossier_import_requests WHERE id=:id"),
                    {"id": intent.id},
                )
                == "uploading"
            )
    finally:
        proceed.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_import_intention_is_idempotent_scoped_and_audited(environment, monkeypatch):
    sessions, engine, tenant, _, actor, supervisor, _, _, _ = environment
    key = uuid.uuid4()

    async def register(**changes):
        values = dict(
            actor_id=actor,
            request_key=key,
            extension=".csv",
            file_sha256="ab" * 32,
            file_size=17,
            sync_config_id=None,
        )
        values.update(changes)
        return await register_import_intent(tenant, **values)

    results = await asyncio.gather(*(register() for _ in range(12)))
    assert len({item.id for item in results}) == 1 and sum(item.created for item in results) == 1
    assert results[0].object_key == f"imports/manual/{results[0].id.hex}.csv"
    for changes in ({"file_size": 18}, {"file_sha256": "bc" * 32}, {"actor_id": supervisor}):
        with pytest.raises(ImportIntentConflictError):
            await register(**changes)
    with pytest.raises(ImportIntentConflictError):
        await register(request_key=uuid.uuid4(), actor_id=supervisor)
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT state, object_key FROM public.dossier_import_requests WHERE tenant_id=:id"
                ),
                {"id": tenant.id},
            )
        ).one()
        assert row.state == "uploading" and row.object_key == results[0].object_key
        assert (
            await conn.scalar(
                text(
                    "SELECT count(*) FROM public.audit_logs WHERE action='import_intent' AND tenant_slug=:slug"
                ),
                {"slug": tenant.slug},
            )
            == 1
        )
    with pytest.raises(IntegrityError):
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE public.dossier_import_requests SET object_key='imports/pending/private.csv' WHERE tenant_id=:id"
                ),
                {"id": tenant.id},
            )
    monkeypatch.setattr("app.core.tenant_lifecycle.get_session_factory", lambda: sessions)
    provisioning = TenantProvisioningService()
    provisioning._empty_and_remove_bucket = AsyncMock()
    with pytest.raises(TenantRetentionConflictError):
        await provisioning.deprovision_tenant(tenant.slug, tenant_id=tenant.id, actor_id=actor)
    provisioning._empty_and_remove_bucket.assert_not_awaited()


@pytest.mark.asyncio
async def test_import_intention_audit_failure_rolls_back(environment):
    _, engine, tenant, _, actor, _, _, _, _ = environment
    constraint = "test_import_intent_audit"
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"ALTER TABLE public.audit_logs ADD CONSTRAINT {constraint} CHECK (action <> 'import_intent')"
                )
            )
        with pytest.raises(IntegrityError):
            await register_import_intent(
                tenant,
                actor_id=actor,
                request_key=uuid.uuid4(),
                extension=".csv",
                file_sha256="ab" * 32,
                file_size=17,
                sync_config_id=None,
            )
        async with engine.connect() as conn:
            assert (
                await conn.scalar(
                    text("SELECT count(*) FROM public.dossier_import_requests WHERE tenant_id=:id"),
                    {"id": tenant.id},
                )
                == 0
            )
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT IF EXISTS {constraint}")
            )


@pytest.mark.asyncio
async def test_import_intention_rejects_unknown_or_disabled_configuration(environment):
    _, engine, tenant, _, actor, _, _, _, _ = environment
    config_id = uuid.uuid4()

    async def register():
        return await register_import_intent(
            tenant,
            actor_id=actor,
            request_key=uuid.uuid4(),
            extension=".csv",
            file_sha256="ab" * 32,
            file_size=17,
            sync_config_id=config_id,
        )

    with pytest.raises(ImportIntentConflictError):
        await register()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                f"INSERT INTO {tenant.db_schema}.sync_configs (id,column_mapping,is_active) VALUES (:id,'{{}}'::jsonb,false)"
            ),
            {"id": config_id},
        )
    with pytest.raises(ImportIntentConflictError):
        await register()
    async with engine.begin() as conn:
        await conn.execute(
            text(f"UPDATE {tenant.db_schema}.sync_configs SET is_active=true WHERE id=:id"),
            {"id": config_id},
        )
    assert (await register()).created


@pytest.mark.asyncio
async def test_availability_counts_only_current_institution_and_reports_unknown_redis(
    environment, monkeypatch
):
    sessions, engine, tenant, cipher, actor, _, contact, _, dossier = environment
    event = await register_manual_notification(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        contact_id=contact,
        dossier_id=dossier,
        event_type=NotificationEventType.decision_finale,
        cipher=cipher,
    )
    foreign_id, foreign_slug = uuid.uuid4(), "foreign" + uuid.uuid4().hex[:12]
    settings = get_settings().model_copy(update={"notification_outbox_enabled": True})
    monkeypatch.setattr("app.api.v1.notifications.get_settings", lambda: settings)
    monkeypatch.setattr("app.api.v1.notifications.get_session_factory", lambda: sessions)
    redis = MagicMock(exists=AsyncMock(return_value=1))
    monkeypatch.setattr("app.api.v1.notifications.get_redis", lambda: redis)
    admin = AdminTokenPayload(
        sub=str(actor),
        role="admin_tenant",
        tenant_id=str(tenant.id),
        exp=9999999999,
        iat=0,
        jti=str(uuid.uuid4()),
        type="access",
    )
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO public.tenants (id,name,slug,region,status) VALUES (:id,'Foreign',:slug,'Test','active')"
                ),
                {"id": foreign_id, "slug": foreign_slug},
            )
            await conn.execute(
                text("""INSERT INTO public.notification_outbox_events
                (id,tenant_id,request_key,actor_id,dossier_id,contact_id,event_type,expected_status,phone_number_id,recipient_fingerprint,template_name)
                SELECT gen_random_uuid(),:foreign,gen_random_uuid(),actor_id,dossier_id,contact_id,event_type,expected_status,phone_number_id,recipient_fingerprint,template_name FROM public.notification_outbox_events WHERE id=:id"""),
                {"id": event.id, "foreign": foreign_id},
            )
        result = await notification_availability(tenant, admin)
        assert result["worker_seen"] is True and result["pending_requests"] == 1
        assert result["processing_requests"] == 0 and result["review_requests"] == 0
        redis.exists.return_value = 0
        assert (await notification_availability(tenant, admin))["worker_seen"] is False
        redis.exists.side_effect = ConnectionError("private redis detail")
        assert (await notification_availability(tenant, admin))["worker_seen"] is None
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM public.notification_outbox_events WHERE tenant_id=:id"),
                {"id": foreign_id},
            )
            await conn.execute(text("DELETE FROM public.tenants WHERE id=:id"), {"id": foreign_id})


@pytest.mark.asyncio
async def test_presence_requires_enabled_mode_and_database_schema(environment, monkeypatch):
    sessions, _, _, _, _, _, _, _, _ = environment
    redis = MagicMock(set=AsyncMock())
    settings = get_settings().model_copy(update={"notification_outbox_enabled": True})
    monkeypatch.setattr("app.services.notification.presence.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.notification.presence.get_session_factory", lambda: sessions)
    monkeypatch.setattr("app.services.notification.presence.get_redis", lambda: redis)
    await publish_presence()
    redis.set.assert_awaited_once_with(HEARTBEAT_KEY, "1", ex=45)
    settings.notification_outbox_enabled = False
    await publish_presence()
    redis.set.assert_awaited_once()
    settings.notification_outbox_enabled = True
    session = AsyncMock()
    session.execute.side_effect = RuntimeError("schema missing")
    session.__aenter__.return_value = session
    monkeypatch.setattr(
        "app.services.notification.presence.get_session_factory", lambda: lambda: session
    )
    with pytest.raises(RuntimeError, match="schema missing"):
        await publish_presence()
    redis.set.assert_awaited_once()


async def _import_transition(environment, monkeypatch):
    _, engine, tenant, _, _, _, _, _, _ = environment
    sync_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(f"INSERT INTO {tenant.db_schema}.sync_logs (id,source_type) VALUES (:id,'csv')"),
            {"id": sync_id},
        )
    settings = get_settings().model_copy(update={"notification_outbox_enabled": True})
    monkeypatch.setattr("app.services.dossier.import_service.get_settings", lambda: settings)
    await DossierImportService().import_dossiers(
        [DossierImportRow(row_number=1, numero="fixture", statut="valide")], sync_id, tenant
    )


@pytest.mark.asyncio
async def test_transition_review_rejects_wrong_institution(environment, monkeypatch):
    sessions, engine, tenant, cipher, _, supervisor, contact, _, _ = environment
    await _import_transition(environment, monkeypatch)
    async with engine.begin() as conn:
        await conn.execute(
            text(f"UPDATE {tenant.db_schema}.contacts SET opt_in_status='pending' WHERE id=:id"),
            {"id": contact},
        )
    async with sessions.begin() as session:
        assert await process_next_transition(session, cipher=cipher) == "review"
    async with engine.begin() as conn:
        ident = await conn.scalar(
            text("SELECT id FROM public.notification_transitions WHERE tenant_id=:id"),
            {"id": tenant.id},
        )
        await conn.execute(
            text("UPDATE public.admins SET tenant_id=NULL WHERE id=:id"), {"id": supervisor}
        )
    settings = get_settings().model_copy(update={"notification_outbox_enabled": True})
    monkeypatch.setattr("app.api.v1.notifications.get_settings", lambda: settings)
    reviewer = AdminTokenPayload(
        sub=str(supervisor),
        role="supervisor",
        tenant_id=str(tenant.id),
        exp=9999999999,
        iat=0,
        jti=str(uuid.uuid4()),
        type="access",
    )
    with pytest.raises(HTTPException) as exc:
        await review_notification_transition(
            ident, TransitionReviewRequest(action="retry"), tenant, reviewer
        )
    assert exc.value.status_code == 409
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT state FROM public.notification_transitions WHERE id=:id"),
                {"id": ident},
            )
            == "review"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["retry", "dismiss"])
async def test_transition_review_is_scoped_audited_and_transactional(
    environment, monkeypatch, action
):
    sessions, engine, tenant, cipher, _, supervisor, contact, _, _ = environment
    await _import_transition(environment, monkeypatch)
    async with engine.begin() as conn:
        await conn.execute(
            text(f"UPDATE {tenant.db_schema}.contacts SET opt_in_status='pending' WHERE id=:id"),
            {"id": contact},
        )
    async with sessions.begin() as session:
        assert await process_next_transition(session, cipher=cipher) == "review"
    settings = get_settings().model_copy(update={"notification_outbox_enabled": True})
    monkeypatch.setattr("app.api.v1.notifications.get_settings", lambda: settings)
    monkeypatch.setattr("app.api.v1.notifications.get_session_factory", lambda: sessions)
    reviewer = AdminTokenPayload(
        sub=str(supervisor),
        role="supervisor",
        tenant_id=str(tenant.id),
        exp=9999999999,
        iat=0,
        jti=str(uuid.uuid4()),
        type="access",
    )
    listing = await list_notification_transitions(tenant, reviewer, before=None)
    assert len(listing["events"]) == 1 and listing["events"][0]["reason_code"] == "consent_missing"
    ident = uuid.UUID(listing["events"][0]["id"])
    constraint = "test_notif_trans_review_audit"
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"ALTER TABLE public.audit_logs ADD CONSTRAINT {constraint} CHECK (action <> 'notif_trans_review')"
                )
            )
        with pytest.raises(IntegrityError):
            await review_notification_transition(
                ident, TransitionReviewRequest(action=action), tenant, reviewer
            )
        async with engine.begin() as conn:
            assert (
                await conn.scalar(
                    text("SELECT state FROM public.notification_transitions WHERE id=:id"),
                    {"id": ident},
                )
                == "review"
            )
            await conn.execute(text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT {constraint}"))
        result = await review_notification_transition(
            ident, TransitionReviewRequest(action=action), tenant, reviewer
        )
        assert result["state"] == ("pending" if action == "retry" else "skipped")
        async with engine.connect() as conn:
            assert (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM public.audit_logs WHERE tenant_slug=:slug AND action='notif_trans_review'"
                    ),
                    {"slug": tenant.slug},
                )
                == 1
            )
            assert (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM public.notification_outbox_events WHERE tenant_id=:id"
                    ),
                    {"id": tenant.id},
                )
                == 0
            )
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT IF EXISTS {constraint}")
            )


@pytest.mark.asyncio
async def test_repeated_transition_failure_backs_off_then_requires_review(environment, monkeypatch):
    sessions, engine, tenant, cipher, _, _, _, _, _ = environment
    await _import_transition(environment, monkeypatch)
    settings = get_settings().model_copy(
        update={"notification_outbox_enabled": True, "kms_master_key": "07" * 32}
    )
    monkeypatch.setattr("app.workers.notification_outbox.get_settings", lambda: settings)
    monkeypatch.setattr("app.workers.notification_outbox.get_session_factory", lambda: sessions)
    monkeypatch.setattr(
        "app.services.notification.transition_processor.TenantResolver._build_context",
        AsyncMock(side_effect=RuntimeError("private provider detail")),
    )
    for expected in (1, 2, 3):
        assert await convert_one_transition() == "error"
        async with engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT state,failure_count,retry_after FROM public.notification_transitions WHERE tenant_id=:id"
                    ),
                    {"id": tenant.id},
                )
            ).one()
            assert row.failure_count == expected
            if expected < 3:
                assert row.state == "pending" and row.retry_after is not None
                async with sessions.begin() as session:
                    assert await process_next_transition(session, cipher=cipher) == "empty"
                await conn.execute(
                    text(
                        "UPDATE public.notification_transitions SET retry_after=clock_timestamp()-interval '1 second' WHERE tenant_id=:id"
                    ),
                    {"id": tenant.id},
                )
            else:
                assert row.state == "review" and row.retry_after is None
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text(
                    "SELECT count(*) FROM public.audit_logs WHERE tenant_slug=:slug AND action='notif_trans_error'"
                ),
                {"slug": tenant.slug},
            )
            == 3
        )
        assert (
            await conn.scalar(
                text("SELECT count(*) FROM public.notification_outbox_events WHERE tenant_id=:id"),
                {"id": tenant.id},
            )
            == 0
        )


@pytest.mark.asyncio
async def test_worker_converts_and_delivers_import_transition(environment, monkeypatch):
    sessions, engine, tenant, _, _, _, _, _, _ = environment
    await _import_transition(environment, monkeypatch)
    sender = AsyncMock()
    sender.send_template.return_value = "wamid.fixture"
    settings = get_settings().model_copy(
        update={"notification_outbox_enabled": True, "kms_master_key": "07" * 32}
    )
    monkeypatch.setattr("app.workers.notification_outbox.get_settings", lambda: settings)
    monkeypatch.setattr("app.workers.notification_outbox.get_session_factory", lambda: sessions)
    monkeypatch.setattr("app.workers.notification_outbox.WhatsAppSenderService", lambda: sender)
    outcomes = await drain_notifications({})
    assert outcomes.get("accepted") == 1
    sender.send_template.assert_awaited_once()
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT state FROM public.notification_transitions WHERE tenant_id=:id"),
                {"id": tenant.id},
            )
            == "completed"
        )
        assert (
            await conn.scalar(
                text("SELECT state FROM public.notification_outbox_events WHERE tenant_id=:id"),
                {"id": tenant.id},
            )
            == "accepted"
        )


@pytest.mark.asyncio
async def test_manual_request_prevents_automatic_duplicate(environment, monkeypatch):
    sessions, engine, tenant, cipher, actor, _, contact, _, dossier = environment
    await _import_transition(environment, monkeypatch)
    await register_manual_notification(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        contact_id=contact,
        dossier_id=dossier,
        event_type=NotificationEventType.decision_finale,
        cipher=cipher,
    )
    async with sessions.begin() as session:
        assert await process_next_transition(session, cipher=cipher) == "review"
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT count(*) FROM public.notification_outbox_events WHERE tenant_id=:id"),
                {"id": tenant.id},
            )
            == 1
        )


@pytest.mark.asyncio
async def test_changed_transition_link_blocks_automatic_delivery(environment, monkeypatch):
    sessions, engine, tenant, cipher, _, _, _, _, _ = environment
    await _import_transition(environment, monkeypatch)
    async with sessions.begin() as session:
        assert await process_next_transition(session, cipher=cipher) == "completed"
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE public.notification_outbox_events SET status_transition_id=:fake WHERE tenant_id=:id"
            ),
            {"id": tenant.id, "fake": uuid.uuid4()},
        )
    async with sessions.begin() as session:
        claim = await claim_next_notification(session)
    sender = AsyncMock()
    assert await deliver_notification(claim, cipher=cipher, sender=sender) == "uncertain"
    sender.send_template.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_transition_conversion_and_delivery_are_single_attempt(
    environment, monkeypatch
):
    sessions, engine, tenant, cipher, _, _, _, _, _ = environment
    await _import_transition(environment, monkeypatch)

    async def convert():
        async with sessions.begin() as session:
            return await process_next_transition(session, cipher=cipher)

    results = await asyncio.gather(*(convert() for _ in range(8)))
    assert results.count("completed") == 1 and results.count("empty") == 7
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT origin,actor_id,source_transition_id,state FROM public.notification_outbox_events WHERE tenant_id=:id"
                ),
                {"id": tenant.id},
            )
        ).one()
        assert (
            row.origin == "transition"
            and row.actor_id is None
            and row.source_transition_id is not None
            and row.state == "pending"
        )
    async with sessions.begin() as session:
        claim = await claim_next_notification(session)
    sender = AsyncMock()
    sender.send_template.return_value = "wamid.fixture"
    assert await deliver_notification(claim, cipher=cipher, sender=sender) == "accepted"
    assert (
        sender.send_template.await_args.kwargs["components"][0]["parameters"][2]["text"] == "Validé"
    )
    sender.send_template.assert_awaited_once()


@pytest.mark.asyncio
async def test_transition_audit_failure_rolls_back_outbox(environment, monkeypatch):
    sessions, engine, tenant, cipher, _, _, _, _, _ = environment
    await _import_transition(environment, monkeypatch)
    constraint = "test_transition_done_audit"
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"ALTER TABLE public.audit_logs ADD CONSTRAINT {constraint} CHECK (action <> 'notif_trans_result')"
                )
            )
        with pytest.raises(IntegrityError):
            async with sessions.begin() as session:
                await process_next_transition(session, cipher=cipher)
        async with engine.begin() as conn:
            assert (
                await conn.scalar(
                    text("SELECT state FROM public.notification_transitions WHERE tenant_id=:id"),
                    {"id": tenant.id},
                )
                == "pending"
            )
            assert (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM public.notification_outbox_events WHERE tenant_id=:id"
                    ),
                    {"id": tenant.id},
                )
                == 0
            )
            await conn.execute(text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT {constraint}"))
        async with sessions.begin() as session:
            assert await process_next_transition(session, cipher=cipher) == "completed"
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT IF EXISTS {constraint}")
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change,expected",
    [("optout", "skipped"), ("pending", "review"), ("status", "skipped"), ("channel", "review")],
)
async def test_transition_conversion_checks_current_data(
    environment, monkeypatch, change, expected
):
    sessions, engine, tenant, cipher, _, _, contact, _, dossier = environment
    await _import_transition(environment, monkeypatch)
    changes = {
        "optout": (
            f"UPDATE {tenant.db_schema}.contacts SET opt_in_status='opted_out' WHERE id=:id",
            contact,
        ),
        "pending": (
            f"UPDATE {tenant.db_schema}.contacts SET opt_in_status='pending' WHERE id=:id",
            contact,
        ),
        "status": (f"UPDATE {tenant.db_schema}.dossiers SET statut='rejete' WHERE id=:id", dossier),
        "channel": (
            "UPDATE public.tenants SET whatsapp_config='{}'::jsonb WHERE id=:id",
            tenant.id,
        ),
    }
    query, ident = changes[change]
    async with engine.begin() as conn:
        await conn.execute(text(query), {"id": ident})
    async with sessions.begin() as session:
        assert await process_next_transition(session, cipher=cipher) == expected
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT count(*) FROM public.notification_outbox_events WHERE tenant_id=:id"),
                {"id": tenant.id},
            )
            == 0
        )


@pytest.mark.asyncio
async def test_simultaneous_legacy_imports_do_not_mix_institution_events(environment, monkeypatch):
    _, engine, tenant, _, _, _, _, _, _ = environment
    other_id = uuid.uuid4()
    other_slug = "nf" + other_id.hex[:16]
    other_schema = "tenant_" + other_slug
    other = TenantContext(
        id=other_id, slug=other_slug, name="Other", status="active", whatsapp_config=None
    )
    sync_one, sync_two, other_dossier = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    settings = get_settings().model_copy(update={"notification_outbox_enabled": False})
    monkeypatch.setattr("app.services.dossier.import_service.get_settings", lambda: settings)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO public.tenants (id,name,slug,region,status) VALUES (:id,'Other',:slug,'Test','active')"
                ),
                {"id": other_id, "slug": other_slug},
            )
        await TenantProvisioningService()._create_schema(other_slug)
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"INSERT INTO {tenant.db_schema}.sync_logs (id,source_type) VALUES (:id,'csv')"
                ),
                {"id": sync_one},
            )
            await conn.execute(
                text(f"INSERT INTO {other_schema}.sync_logs (id,source_type) VALUES (:id,'csv')"),
                {"id": sync_two},
            )
            await conn.execute(
                text(
                    f"INSERT INTO {other_schema}.dossiers (id,numero,statut) VALUES (:id,'other-fixture','rejete')"
                ),
                {"id": other_dossier},
            )
        service = DossierImportService()
        service._publish_notifications = AsyncMock()
        await asyncio.gather(
            service.import_dossiers(
                [DossierImportRow(row_number=1, numero="fixture", statut="valide")],
                sync_one,
                tenant,
            ),
            service.import_dossiers(
                [DossierImportRow(row_number=1, numero="other-fixture", statut="valide")],
                sync_two,
                other,
            ),
        )
        by_tenant = {
            call.args[0].id: call.args[1] for call in service._publish_notifications.await_args_list
        }
        assert len(by_tenant) == 2
        assert [item["numero"] for item in by_tenant[tenant.id]] == ["fixture"]
        assert [item["numero"] for item in by_tenant[other.id]] == ["other-fixture"]
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {other_schema} CASCADE"))
            await conn.execute(text("DELETE FROM public.tenants WHERE id=:id"), {"id": other_id})


@pytest.mark.asyncio
@pytest.mark.parametrize("audit_fails", [False, True])
async def test_import_and_transition_commit_or_rollback_together(
    environment, monkeypatch, audit_fails
):
    sessions, engine, tenant, _, actor, _, _, _, dossier = environment
    sync_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(f"INSERT INTO {tenant.db_schema}.sync_logs (id,source_type) VALUES (:id,'csv')"),
            {"id": sync_id},
        )
    settings = get_settings().model_copy(update={"notification_outbox_enabled": True})
    monkeypatch.setattr("app.services.dossier.import_service.get_settings", lambda: settings)
    constraint = "test_nf_transition_audit"
    try:
        if audit_fails:
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        f"ALTER TABLE public.audit_logs ADD CONSTRAINT {constraint} CHECK (action <> 'notif_transition')"
                    )
                )
        service = DossierImportService()
        if audit_fails:
            with pytest.raises(IntegrityError):
                await service.import_dossiers(
                    [DossierImportRow(row_number=1, numero="fixture", statut="valide")],
                    sync_id,
                    tenant,
                )
        else:
            report = await service.import_dossiers(
                [DossierImportRow(row_number=1, numero="fixture", statut="valide")], sync_id, tenant
            )
            assert report.rows_updated == 1
        async with engine.connect() as conn:
            current = await conn.scalar(
                text(f"SELECT statut FROM {tenant.db_schema}.dossiers WHERE id=:id"),
                {"id": dossier},
            )
            count = await conn.scalar(
                text("SELECT count(*) FROM public.notification_transitions WHERE tenant_id=:id"),
                {"id": tenant.id},
            )
            history = await conn.scalar(
                text(
                    f"SELECT count(*) FROM {tenant.db_schema}.dossier_history WHERE dossier_id=:id"
                ),
                {"id": dossier},
            )
            audits = await conn.scalar(
                text(
                    "SELECT count(*) FROM public.audit_logs WHERE tenant_slug=:slug AND action='notif_transition'"
                ),
                {"slug": tenant.slug},
            )
            assert (current, count, history, audits) == (
                ("rejete", 0, 0, 0) if audit_fails else ("valide", 1, 1, 1)
            )
        if not audit_fails:
            monkeypatch.setattr("app.core.tenant_lifecycle.get_session_factory", lambda: sessions)
            provisioning = TenantProvisioningService()
            provisioning._empty_and_remove_bucket = AsyncMock()
            with pytest.raises(TenantRetentionConflictError):
                await provisioning.deprovision_tenant(
                    tenant.slug, tenant_id=tenant.id, actor_id=actor
                )
            provisioning._empty_and_remove_bucket.assert_not_awaited()
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT IF EXISTS {constraint}")
            )


@pytest.mark.asyncio
async def test_notification_list_paginates_without_skips(environment, monkeypatch):
    sessions, engine, tenant, cipher, actor, _, contact, _, dossier = environment
    settings = get_settings().model_copy(update={"notification_outbox_enabled": True})
    monkeypatch.setattr("app.api.v1.notifications.get_settings", lambda: settings)
    monkeypatch.setattr("app.api.v1.notifications.get_session_factory", lambda: sessions)
    request = await register_manual_notification(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        contact_id=contact,
        dossier_id=dossier,
        event_type=NotificationEventType.decision_finale,
        cipher=cipher,
    )
    async with engine.begin() as conn:
        await conn.execute(
            text("""INSERT INTO public.notification_outbox_events
          (id,tenant_id,request_key,actor_id,dossier_id,contact_id,event_type,expected_status,phone_number_id,recipient_fingerprint,template_name,state,attempts,provider_message_id)
          SELECT gen_random_uuid(),tenant_id,gen_random_uuid(),actor_id,dossier_id,contact_id,event_type,expected_status,phone_number_id,recipient_fingerprint,template_name,'accepted',1,'fixture' FROM public.notification_outbox_events CROSS JOIN generate_series(1,52) WHERE id=:id"""),
            {"id": request.id},
        )
    owner = AdminTokenPayload(
        sub=str(actor),
        role="admin_tenant",
        tenant_id=str(tenant.id),
        exp=9999999999,
        iat=0,
        jti=str(uuid.uuid4()),
        type="access",
    )
    first = await list_notification_requests(tenant, owner, before=None)
    second = await list_notification_requests(tenant, owner, before=int(first["next_before"]))
    assert len(first["events"]) == 50 and len(second["events"]) == 3
    assert first["has_more"] and not second["has_more"] and second["next_before"] is None
    assert len({event["id"] for event in first["events"] + second["events"]}) == 53


@pytest.mark.asyncio
async def test_durable_api_registration_listing_and_review(environment, monkeypatch):
    sessions, _, tenant, _, actor, supervisor, contact, _, dossier = environment
    settings = get_settings().model_copy(
        update={"notification_outbox_enabled": True, "kms_master_key": "07" * 32}
    )
    monkeypatch.setattr("app.api.v1.notifications.get_settings", lambda: settings)
    monkeypatch.setattr("app.api.v1.notifications.get_session_factory", lambda: sessions)

    def admin(ident, role):
        return AdminTokenPayload(
            sub=str(ident),
            role=role,
            tenant_id=str(tenant.id),
            exp=9999999999,
            iat=0,
            jti=str(uuid.uuid4()),
            type="access",
        )

    owner, reviewer = admin(actor, "admin_tenant"), admin(supervisor, "supervisor")
    request = DurableNotificationRequest(
        request_key=uuid.uuid4(),
        contact_id=contact,
        dossier_id=dossier,
        event_type="decision_finale",
    )
    created = await create_notification_request(request, tenant, owner)
    repeated = await create_notification_request(request, tenant, owner)
    assert created["id"] == repeated["id"] and created["created"] and not repeated["created"]
    listing = await list_notification_requests(tenant, reviewer, before=None)
    assert listing["events"][0]["request_key"] is None
    assert listing["events"][0]["state"] == "pending"
    assert "phone" not in str(listing).lower()
    async with sessions.begin() as session:
        claim = await claim_next_notification(session)
        await quarantine_notification(session, claim)
    result = await review_notification_request(
        uuid.UUID(created["id"]),
        NotificationReviewRequest(action="resolve", decision="unknown_no_retry"),
        tenant,
        reviewer,
    )
    assert result["state"] == "resolved"


@pytest.mark.asyncio
@pytest.mark.parametrize("before_delivery", [False, True])
async def test_status_transition_return_is_distinguished_and_stale_send_blocked(
    environment, before_delivery
):
    sessions, engine, tenant, cipher, actor, _, contact, _, dossier = environment

    async def register():
        return await register_manual_notification(
            tenant,
            actor_id=actor,
            request_key=uuid.uuid4(),
            contact_id=contact,
            dossier_id=dossier,
            event_type=NotificationEventType.decision_finale,
            cipher=cipher,
        )

    event = await register()
    async with sessions.begin() as session:
        claim = await claim_next_notification(session)
    sender = AsyncMock()
    sender.send_template.return_value = "wamid.fixture"
    if not before_delivery:
        assert await deliver_notification(claim, cipher=cipher, sender=sender) == "accepted"
    async with engine.begin() as conn:
        await conn.execute(
            text(
                f"INSERT INTO {tenant.db_schema}.dossier_history (id,dossier_id,field_changed,old_value,new_value,changed_at) VALUES (:one,:dossier,'statut','rejete','en_cours',clock_timestamp()-interval '1 second'),(:two,:dossier,'statut','en_cours','rejete',clock_timestamp())"
            ),
            {"one": uuid.uuid4(), "two": uuid.uuid4(), "dossier": dossier},
        )
    if before_delivery:
        assert await deliver_notification(claim, cipher=cipher, sender=sender) == "uncertain"
        sender.send_template.assert_not_awaited()
        with pytest.raises(NotificationRequestConflictError):
            await register()
    else:
        new_event = await register()
        assert new_event.created and new_event.id != event.id


@pytest.mark.asyncio
async def test_ambiguous_status_history_cannot_register(environment):
    _, engine, tenant, cipher, actor, _, contact, _, dossier = environment
    async with engine.begin() as conn:
        await conn.execute(
            text(
                f"INSERT INTO {tenant.db_schema}.dossier_history (id,dossier_id,field_changed,old_value,new_value,changed_at) VALUES (:one,:dossier,'statut','rejete','en_cours',now()),(:two,:dossier,'statut','en_cours','rejete',now())"
            ),
            {"one": uuid.uuid4(), "two": uuid.uuid4(), "dossier": dossier},
        )
    with pytest.raises(NotificationRequestConflictError):
        await register_manual_notification(
            tenant,
            actor_id=actor,
            request_key=uuid.uuid4(),
            contact_id=contact,
            dossier_id=dossier,
            event_type=NotificationEventType.decision_finale,
            cipher=cipher,
        )


@pytest.mark.asyncio
async def test_review_rejects_cross_institution_or_inactive_reviewer(environment):
    sessions, engine, tenant, cipher, actor, supervisor, contact, _, dossier = environment
    event = await register_manual_notification(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        contact_id=contact,
        dossier_id=dossier,
        event_type=NotificationEventType.decision_finale,
        cipher=cipher,
    )
    async with sessions.begin() as session:
        claim = await claim_next_notification(session)
        await quarantine_notification(session, claim)
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE public.admins SET tenant_id=NULL WHERE id=:id"), {"id": supervisor}
        )
    with pytest.raises(NotificationRequestConflictError):
        await review_notification(tenant, event.id, supervisor, action="follow_up")
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE public.admins SET tenant_id=:tenant, is_active=false WHERE id=:id"),
            {"tenant": tenant.id, "id": supervisor},
        )
    with pytest.raises(NotificationRequestConflictError):
        await review_notification(tenant, event.id, supervisor, action="follow_up")
    assert await review_notification(tenant, event.id, actor, action="follow_up") == "follow_up"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_failure", [False, True])
async def test_worker_claims_and_does_not_retry(environment, monkeypatch, provider_failure):
    sessions, engine, tenant, cipher, actor, _, contact, _, dossier = environment
    event = await register_manual_notification(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        contact_id=contact,
        dossier_id=dossier,
        event_type=NotificationEventType.decision_finale,
        cipher=cipher,
    )
    sender = AsyncMock()
    if provider_failure:
        sender.send_template.side_effect = TimeoutError("fixture only")
    else:
        sender.send_template.return_value = "wamid.fixture"
    settings = get_settings().model_copy(
        update={"notification_outbox_enabled": True, "kms_master_key": "07" * 32}
    )
    monkeypatch.setattr("app.workers.notification_outbox.get_session_factory", lambda: sessions)
    monkeypatch.setattr("app.workers.notification_outbox.get_settings", lambda: settings)
    monkeypatch.setattr("app.workers.notification_outbox.WhatsAppSenderService", lambda: sender)
    expected = "uncertain" if provider_failure else "accepted"
    assert await process_one_notification({}) == expected
    assert await process_one_notification({}) == "empty"
    sender.send_template.assert_awaited_once()
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT state,attempts FROM public.notification_outbox_events WHERE id=:id"),
                {"id": event.id},
            )
        ).one()
        assert tuple(row) == (expected, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decision,can_reregister",
    [("confirmed_delivered", False), ("confirmed_not_sent", True), ("unknown_no_retry", False)],
)
async def test_review_audited_and_prevents_unsafe_reregistration(
    environment, decision, can_reregister
):
    sessions, engine, tenant, cipher, actor, supervisor, contact, _, dossier = environment

    async def register():
        return await register_manual_notification(
            tenant,
            actor_id=actor,
            request_key=uuid.uuid4(),
            contact_id=contact,
            dossier_id=dossier,
            event_type=NotificationEventType.decision_finale,
            cipher=cipher,
        )

    event = await register()
    async with sessions.begin() as session:
        claim = await claim_next_notification(session)
        await quarantine_notification(session, claim)
    with pytest.raises(ValueError):
        await review_notification(tenant, event.id, supervisor, action="resolve")
    assert (
        await review_notification(tenant, event.id, supervisor, action="follow_up") == "follow_up"
    )
    constraint = "test_nf_reject_review"
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"ALTER TABLE public.audit_logs ADD CONSTRAINT {constraint} CHECK (action <> 'notif_review' OR details->>'action' <> 'resolve')"
                )
            )
        with pytest.raises(IntegrityError):
            await review_notification(
                tenant, event.id, supervisor, action="resolve", decision=decision
            )
        async with engine.begin() as conn:
            assert (
                await conn.scalar(
                    text("SELECT state FROM public.notification_outbox_events WHERE id=:id"),
                    {"id": event.id},
                )
                == "follow_up"
            )
            await conn.execute(text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT {constraint}"))
        assert (
            await review_notification(
                tenant, event.id, supervisor, action="resolve", decision=decision
            )
            == "resolved"
        )
        with pytest.raises(NotificationRequestConflictError):
            await review_notification(
                tenant, event.id, supervisor, action="resolve", decision=decision
            )
        if can_reregister:
            assert (await register()).created
        else:
            with pytest.raises(NotificationRequestConflictError):
                await register()
        async with engine.connect() as conn:
            assert (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM public.audit_logs WHERE action='notif_review' AND resource_id=:id"
                    ),
                    {"id": str(event.id)},
                )
                == 2
            )
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT IF EXISTS {constraint}")
            )


@pytest.mark.asyncio
async def test_registration_requires_explicit_opt_in(environment):
    _, engine, tenant, cipher, actor, _, contact, _, dossier = environment
    async with engine.begin() as conn:
        await conn.execute(
            text(f"UPDATE {tenant.db_schema}.contacts SET opt_in_status='pending' WHERE id=:id"),
            {"id": contact},
        )
    with pytest.raises(NotificationRequestConflictError):
        await register_manual_notification(
            tenant,
            actor_id=actor,
            request_key=uuid.uuid4(),
            contact_id=contact,
            dossier_id=dossier,
            event_type=NotificationEventType.decision_finale,
            cipher=cipher,
        )


@pytest.mark.asyncio
async def test_delivery_does_not_race_with_stop_acceptance(environment):
    sessions, engine, tenant, cipher, actor, _, contact, _, dossier = environment
    event = await register_manual_notification(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        contact_id=contact,
        dossier_id=dossier,
        event_type=NotificationEventType.decision_finale,
        cipher=cipher,
    )
    async with sessions.begin() as session:
        claim = await claim_next_notification(session)
    async with engine.connect() as conn:
        fingerprint = await conn.scalar(
            text(
                "SELECT recipient_fingerprint FROM public.notification_outbox_events WHERE id=:id"
            ),
            {"id": event.id},
        )
    sender = AsyncMock()
    async with sessions.begin() as stop_session:
        await lock_for_acceptance(stop_session, tenant.id, fingerprint)
        with pytest.raises(NotificationLeaseLostError):
            await deliver_notification(claim, cipher=cipher, sender=sender)
        await stop_session.execute(
            text(f"UPDATE {tenant.db_schema}.contacts SET opt_in_status='opted_out' WHERE id=:id"),
            {"id": contact},
        )
    with pytest.raises(NotificationLeaseLostError):
        await deliver_notification(claim, cipher=cipher, sender=sender)
    sender.send_template.assert_not_awaited()


@pytest.mark.asyncio
async def test_delivery_concurrency_acceptance_and_correct_status(environment):
    sessions, engine, tenant, cipher, actor, _, contact, _, dossier = environment
    event = await register_manual_notification(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        contact_id=contact,
        dossier_id=dossier,
        event_type=NotificationEventType.decision_finale,
        cipher=cipher,
    )
    async with sessions.begin() as session:
        claim = await claim_next_notification(session)
    sender = AsyncMock()
    sender.send_template.return_value = "wamid.fixture"
    result = await asyncio.gather(
        *(deliver_notification(claim, cipher=cipher, sender=sender) for _ in range(2)),
        return_exceptions=True,
    )
    assert result.count("accepted") == 1
    assert sender.send_template.await_count == 1
    with pytest.raises(NotificationRequestConflictError):
        await register_manual_notification(
            tenant,
            actor_id=actor,
            request_key=uuid.uuid4(),
            contact_id=contact,
            dossier_id=dossier,
            event_type=NotificationEventType.decision_finale,
            cipher=cipher,
        )
    assert (
        sender.send_template.await_args.kwargs["components"][0]["parameters"][2]["text"] == "Rejeté"
    )
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT state FROM public.notification_outbox_events WHERE id=:id"),
                {"id": event.id},
            )
            == "accepted"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["consent", "pending_consent", "status", "owner", "phone", "channel", "admin"]
)
async def test_delivery_rechecks_current_authoritative_data(environment, change):
    sessions, engine, tenant, cipher, actor, _, contact, other_contact, dossier = environment
    event = await register_manual_notification(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        contact_id=contact,
        dossier_id=dossier,
        event_type=NotificationEventType.decision_finale,
        cipher=cipher,
    )
    async with sessions.begin() as session:
        claim = await claim_next_notification(session)
    changes = {
        "consent": (
            f"UPDATE {tenant.db_schema}.contacts SET opt_in_status='opted_out' WHERE id=:id",
            contact,
        ),
        "pending_consent": (
            f"UPDATE {tenant.db_schema}.contacts SET opt_in_status='pending' WHERE id=:id",
            contact,
        ),
        "status": (f"UPDATE {tenant.db_schema}.dossiers SET statut='valide' WHERE id=:id", dossier),
        "owner": (
            f"UPDATE {tenant.db_schema}.dossiers SET contact_id=:other WHERE id=:id",
            dossier,
        ),
        "phone": (
            f"UPDATE {tenant.db_schema}.contacts SET phone='+212600000009' WHERE id=:id",
            contact,
        ),
        "channel": (
            "UPDATE public.tenants SET whatsapp_config=jsonb_set(whatsapp_config::jsonb,'{phone_number_id}',to_jsonb('972'::text)) WHERE id=:id",
            tenant.id,
        ),
        "admin": ("UPDATE public.admins SET is_active=false WHERE id=:id", actor),
    }
    query, ident = changes[change]
    async with engine.begin() as conn:
        await conn.execute(text(query), {"id": ident, "other": other_contact})
    sender = AsyncMock()
    assert await deliver_notification(claim, cipher=cipher, sender=sender) == "uncertain"
    sender.send_template.assert_not_awaited()
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT outcome_code FROM public.notification_outbox_events WHERE id=:id"),
                {"id": event.id},
            )
            == "precondition_changed"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", [False, True])
async def test_legacy_notification_backlog_blocks_provider_send(
    environment, monkeypatch, unavailable
):
    sessions, engine, tenant, cipher, actor, _, contact, _, dossier = environment
    event = await register_manual_notification(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        contact_id=contact,
        dossier_id=dossier,
        event_type=NotificationEventType.decision_finale,
        cipher=cipher,
    )
    redis = MagicMock(
        llen=AsyncMock(side_effect=ConnectionError("private detail"))
        if unavailable
        else AsyncMock(return_value=1)
    )
    monkeypatch.setattr("app.services.notification.delivery.get_redis", lambda: redis)
    async with sessions.begin() as session:
        claim = await claim_next_notification(session)
    sender = AsyncMock()
    assert await deliver_notification(claim, cipher=cipher, sender=sender) == "uncertain"
    sender.send_template.assert_not_awaited()
    redis.llen.assert_awaited_once_with(f"{tenant.slug}:notification:dossier_changes")
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT state,outcome_code FROM public.notification_outbox_events WHERE id=:id"
                ),
                {"id": event.id},
            )
        ).one()
        assert tuple(row) == (
            "uncertain",
            "legacy_queue_unavailable" if unavailable else "legacy_backlog",
        )
    async with sessions.begin() as session:
        assert await claim_next_notification(session) is None


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_IMPORT_ARQ") != "1", reason="requires isolated Redis fixture")
@pytest.mark.parametrize("own_backlog", [True, False])
async def test_notification_legacy_guard_is_tenant_scoped_with_real_redis(
    environment, monkeypatch, own_backlog
):
    from redis.asyncio import Redis

    sessions, _, tenant, cipher, actor, _, contact, _, dossier = environment
    host, port = _fixture_redis_address()
    redis = Redis(host=host, port=port, password="fixture-redis-2026")
    own_key = f"{tenant.slug}:notification:dossier_changes"
    other_key = f"fixtureother{uuid.uuid4().hex[:12]}:notification:dossier_changes"
    monkeypatch.setattr("app.services.notification.delivery.get_redis", lambda: redis)
    try:
        await redis.rpush(own_key if own_backlog else other_key, "fixture-event")
        await register_manual_notification(
            tenant,
            actor_id=actor,
            request_key=uuid.uuid4(),
            contact_id=contact,
            dossier_id=dossier,
            event_type=NotificationEventType.decision_finale,
            cipher=cipher,
        )
        async with sessions.begin() as session:
            claim = await claim_next_notification(session)
        sender = AsyncMock()
        sender.send_template.return_value = "wamid.fixture"
        outcome = await deliver_notification(claim, cipher=cipher, sender=sender)
        assert outcome == ("uncertain" if own_backlog else "accepted")
        if own_backlog:
            sender.send_template.assert_not_awaited()
        else:
            sender.send_template.assert_awaited_once()
        assert await redis.llen(own_key if own_backlog else other_key) == 1
    finally:
        await redis.delete(own_key, other_key)
        await redis.aclose()


@pytest.mark.asyncio
async def test_delivery_provider_timeout_is_not_retried(environment):
    sessions, engine, tenant, cipher, actor, _, contact, _, dossier = environment
    event = await register_manual_notification(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        contact_id=contact,
        dossier_id=dossier,
        event_type=NotificationEventType.decision_finale,
        cipher=cipher,
    )
    async with sessions.begin() as session:
        claim = await claim_next_notification(session)

    async def stalled(**kwargs):
        await asyncio.sleep(2)

    sender = AsyncMock()
    sender.send_template.side_effect = stalled
    assert (
        await deliver_notification(claim, cipher=cipher, sender=sender, timeout_seconds=1)
        == "uncertain"
    )
    async with sessions.begin() as session:
        assert await claim_next_notification(session) is None
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT state,attempts FROM public.notification_outbox_events WHERE id=:id"),
                {"id": event.id},
            )
        ).one()
        assert tuple(row) == ("uncertain", 1)


@pytest.mark.asyncio
async def test_delivery_does_not_send_when_lease_is_too_short(environment):
    sessions, _, tenant, cipher, actor, _, contact, _, dossier = environment
    await register_manual_notification(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        contact_id=contact,
        dossier_id=dossier,
        event_type=NotificationEventType.decision_finale,
        cipher=cipher,
    )
    async with sessions.begin() as session:
        claim = await claim_next_notification(session, lease_seconds=10)
    sender = AsyncMock()
    assert await deliver_notification(claim, cipher=cipher, sender=sender) == "uncertain"
    sender.send_template.assert_not_awaited()


@pytest.mark.asyncio
async def test_delivery_audit_failure_after_send_never_retries(environment):
    sessions, engine, tenant, cipher, actor, _, contact, _, dossier = environment
    event = await register_manual_notification(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        contact_id=contact,
        dossier_id=dossier,
        event_type=NotificationEventType.decision_finale,
        cipher=cipher,
    )
    async with sessions.begin() as session:
        claim = await claim_next_notification(session)
    sender = AsyncMock()
    sender.send_template.return_value = "wamid.fixture"
    constraint = "test_nf_delivery_audit_failure"
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"ALTER TABLE public.audit_logs ADD CONSTRAINT {constraint} CHECK (action <> 'notif_accepted')"
                )
            )
        with pytest.raises(IntegrityError):
            await deliver_notification(claim, cipher=cipher, sender=sender)
        with pytest.raises(NotificationLeaseLostError):
            await deliver_notification(claim, cipher=cipher, sender=sender)
        async with engine.begin() as conn:
            await conn.execute(text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT {constraint}"))
            await conn.execute(
                text(
                    "UPDATE public.notification_outbox_events SET lease_until=clock_timestamp()-interval '1 second' WHERE id=:id"
                ),
                {"id": event.id},
            )
        async with sessions.begin() as session:
            assert await quarantine_expired_notifications(session) == 1
        async with sessions.begin() as session:
            assert await claim_next_notification(session) is None
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT state,attempts FROM public.notification_outbox_events WHERE id=:id"
                    ),
                    {"id": event.id},
                )
            ).one()
            assert tuple(row) == ("uncertain", 1)
        sender.send_template.assert_awaited_once()
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT IF EXISTS {constraint}")
            )


@pytest.mark.asyncio
async def test_provider_acceptance_requires_current_claim_and_atomic_audit(environment):
    sessions, engine, tenant, cipher, actor, _, contact, _, dossier = environment
    event = await register_manual_notification(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        contact_id=contact,
        dossier_id=dossier,
        event_type=NotificationEventType.decision_finale,
        cipher=cipher,
    )
    async with sessions.begin() as session:
        claim = await claim_next_notification(session)
    assert claim and claim.id == event.id
    for invalid in ("", " " * 3, "x" * 256):
        async with sessions.begin() as session:
            with pytest.raises(ValueError):
                await record_provider_acceptance(session, claim, provider_message_id=invalid)
    async with sessions.begin() as session:
        with pytest.raises(NotificationLeaseLostError):
            await record_provider_acceptance(
                session,
                NotificationClaim(claim.id, claim.tenant_id, uuid.uuid4()),
                provider_message_id="wamid.fixture",
            )
    constraint = "test_nf_reject_acceptance"
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"ALTER TABLE public.audit_logs ADD CONSTRAINT {constraint} CHECK (action <> 'notif_accepted')"
                )
            )
        with pytest.raises(IntegrityError):
            async with sessions.begin() as session:
                await record_provider_acceptance(
                    session, claim, provider_message_id="wamid.fixture"
                )
        async with engine.begin() as conn:
            assert (
                await conn.scalar(
                    text("SELECT state FROM public.notification_outbox_events WHERE id=:id"),
                    {"id": event.id},
                )
                == "processing"
            )
            await conn.execute(text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT {constraint}"))
        async with sessions.begin() as session:
            await record_provider_acceptance(session, claim, provider_message_id="wamid.fixture")
        async with sessions.begin() as session:
            with pytest.raises(NotificationLeaseLostError):
                await record_provider_acceptance(
                    session, claim, provider_message_id="wamid.fixture"
                )
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT state,attempts,provider_message_id FROM public.notification_outbox_events WHERE id=:id"
                    ),
                    {"id": event.id},
                )
            ).one()
            assert tuple(row) == ("accepted", 1, "wamid.fixture")
            assert (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM public.audit_logs WHERE resource_id=:id AND action='notif_accepted'"
                    ),
                    {"id": str(event.id)},
                )
                == 1
            )
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT IF EXISTS {constraint}")
            )


@pytest_asyncio.fixture
async def environment(monkeypatch):
    url = make_url(URL)
    if not url.database or not url.database.startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    engine = create_async_engine(URL, pool_size=5, max_overflow=3)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    ident, actor, other_actor, contact, other_contact, dossier = (uuid.uuid4() for _ in range(6))
    slug = "nf" + ident.hex[:16]
    schema = "tenant_" + slug
    tenant = TenantContext(
        id=ident, slug=slug, name="Fixture", status="active", whatsapp_config=None
    )
    master = "07" * 32
    cipher = VersionedEnvelopeService(sessions, master)
    settings = get_settings().model_copy(
        update={"kms_master_key": master, "whatsapp_config_require_encryption": False}
    )
    monkeypatch.setattr("app.services.notification.outbox.get_session_factory", lambda: sessions)
    monkeypatch.setattr("app.services.notification.delivery.get_session_factory", lambda: sessions)
    monkeypatch.setattr(
        "app.services.notification.delivery.get_redis",
        lambda: MagicMock(llen=AsyncMock(return_value=0)),
    )
    monkeypatch.setattr("app.services.notification.review.get_session_factory", lambda: sessions)
    monkeypatch.setattr(
        "app.services.notification.transition_review.get_session_factory", lambda: sessions
    )
    monkeypatch.setattr("app.services.tenant.provisioning.get_session_factory", lambda: sessions)
    monkeypatch.setattr("app.services.dossier.import_intent.get_session_factory", lambda: sessions)
    monkeypatch.setattr("app.core.database.get_session_factory", lambda: sessions)
    monkeypatch.setattr("app.core.tenant.get_session_factory", lambda: sessions)
    monkeypatch.setattr("app.core.config.get_settings", lambda: settings)
    try:
        async with engine.begin() as conn:
            assert await conn.scalar(text("SELECT current_database()")) == url.database
            await conn.execute(
                text(
                    "INSERT INTO public.tenants (id,name,slug,region,status,whatsapp_config) VALUES (:id,'Fixture',:slug,'Test','active','{\"phone_number_id\":\"971\",\"access_token\":\"fixture\"}')"
                ),
                {"id": ident, "slug": slug},
            )
            await conn.execute(
                text(
                    "INSERT INTO public.admins (id,email,password_hash,full_name,role,tenant_id,is_active) VALUES (:id,:email,'fixture','Fixture','admin_tenant',:tenant,true),(:other,:email2,'fixture','Other','supervisor',:tenant,true)"
                ),
                {
                    "id": actor,
                    "email": f"{actor.hex}@fixture.test",
                    "other": other_actor,
                    "email2": f"{other_actor.hex}@fixture.test",
                    "tenant": ident,
                },
            )
        await TenantProvisioningService()._create_schema(slug)
        await KMSService(sessions, AsyncMock(), master).generate_tenant_key(ident)
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"INSERT INTO {schema}.contacts (id,phone,name,opt_in_status) VALUES (:id,'+212600000001','Fixture','opted_in'),(:other,'+212600000002','Other','opted_in')"
                ),
                {"id": contact, "other": other_contact},
            )
            await conn.execute(
                text(
                    f"INSERT INTO {schema}.dossiers (id,numero,contact_id,statut) VALUES (:id,'fixture',:contact,'rejete')"
                ),
                {"id": dossier, "contact": contact},
            )
        yield sessions, engine, tenant, cipher, actor, other_actor, contact, other_contact, dossier
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM public.audit_logs WHERE tenant_slug=:slug"), {"slug": slug}
            )
            await conn.execute(
                text("DELETE FROM public.notification_outbox_events WHERE tenant_id=:id"),
                {"id": ident},
            )
            await conn.execute(
                text("DELETE FROM public.dossier_import_requests WHERE tenant_id=:id"),
                {"id": ident},
            )
            await conn.execute(
                text("DELETE FROM public.notification_transitions WHERE tenant_id=:id"),
                {"id": ident},
            )
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
            await conn.execute(
                text("DELETE FROM public.admins WHERE id IN (:one,:two)"),
                {"one": actor, "two": other_actor},
            )
            await conn.execute(text("DELETE FROM public.tenants WHERE id=:id"), {"id": ident})
        await engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_replays_create_one_audited_intention(environment):
    _, engine, tenant, cipher, actor, other_actor, contact, other_contact, dossier = environment
    key = uuid.uuid4()

    async def register(**changes):
        values = dict(
            actor_id=actor,
            request_key=key,
            contact_id=contact,
            dossier_id=dossier,
            event_type=NotificationEventType.decision_finale,
            cipher=cipher,
        )
        values.update(changes)
        return await register_manual_notification(tenant, **values)

    results = await asyncio.gather(*(register() for _ in range(12)))
    assert len({result.id for result in results}) == 1
    assert sum(result.created for result in results) == 1
    with pytest.raises(NotificationRequestConflictError):
        await register(contact_id=other_contact)
    with pytest.raises(NotificationRequestConflictError):
        await register(request_key=uuid.uuid4())
    with pytest.raises(NotificationRequestConflictError):
        await register(actor_id=other_actor, request_key=uuid.uuid4())
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT expected_status,state,recipient_fingerprint FROM public.notification_outbox_events WHERE tenant_id=:tenant"
                ),
                {"tenant": tenant.id},
            )
        ).one()
        assert row.expected_status == "rejete" and row.state == "pending"
        assert (
            "+212600000001" not in row.recipient_fingerprint
            and len(row.recipient_fingerprint) == 64
        )
        assert (
            await conn.scalar(
                text(
                    "SELECT count(*) FROM public.audit_logs WHERE tenant_slug=:slug AND action='notif_queued'"
                ),
                {"slug": tenant.slug},
            )
            == 1
        )


@pytest.mark.asyncio
async def test_audit_failure_rolls_back_queue_insertion(environment):
    _, engine, tenant, cipher, actor, _, contact, _, dossier = environment
    constraint = "reject_notif_" + tenant.id.hex
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"ALTER TABLE public.audit_logs ADD CONSTRAINT {constraint} CHECK (tenant_slug <> '{tenant.slug}' OR action <> 'notif_queued') NOT VALID"
                )
            )
        with pytest.raises(IntegrityError):
            await register_manual_notification(
                tenant,
                actor_id=actor,
                request_key=uuid.uuid4(),
                contact_id=contact,
                dossier_id=dossier,
                event_type=NotificationEventType.decision_finale,
                cipher=cipher,
            )
        async with engine.connect() as conn:
            assert (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM public.notification_outbox_events WHERE tenant_id=:id"
                    ),
                    {"id": tenant.id},
                )
                == 0
            )
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT IF EXISTS {constraint}")
            )


@pytest.mark.asyncio
async def test_recipient_status_consent_and_database_constraints(environment):
    _, engine, tenant, cipher, actor, _, contact, other_contact, dossier = environment

    async def register(**changes):
        values = dict(
            actor_id=actor,
            request_key=uuid.uuid4(),
            contact_id=contact,
            dossier_id=dossier,
            event_type=NotificationEventType.decision_finale,
            cipher=cipher,
        )
        values.update(changes)
        return await register_manual_notification(tenant, **values)

    with pytest.raises(NotificationRequestConflictError):
        await register(contact_id=other_contact)
    with pytest.raises(NotificationRequestConflictError):
        await register(event_type=NotificationEventType.status_update)
    async with engine.begin() as conn:
        await conn.execute(
            text(f"UPDATE {tenant.db_schema}.contacts SET opt_in_status='opted_out' WHERE id=:id"),
            {"id": contact},
        )
    with pytest.raises(NotificationRequestConflictError):
        await register()
    async with engine.begin() as conn:
        await conn.execute(
            text(f"UPDATE {tenant.db_schema}.contacts SET opt_in_status='opted_in' WHERE id=:id"),
            {"id": contact},
        )
    await register()
    for statement in (
        "UPDATE public.notification_outbox_events SET expected_status='en_cours' WHERE tenant_id=:id",
        "UPDATE public.notification_outbox_events SET state='resolved',attempts=1 WHERE tenant_id=:id",
        "UPDATE public.notification_outbox_events SET state='accepted',attempts=0 WHERE tenant_id=:id",
        "UPDATE public.notification_outbox_events SET actor_id=NULL WHERE tenant_id=:id",
        "UPDATE public.notification_outbox_events SET origin='transition' WHERE tenant_id=:id",
    ):
        with pytest.raises(IntegrityError):
            async with engine.begin() as conn:
                await conn.execute(text(statement), {"id": tenant.id})


@pytest.mark.asyncio
async def test_other_institution_admin_cannot_register(environment):
    _, engine, tenant, cipher, _, foreign_actor, contact, _, dossier = environment
    foreign_id = uuid.uuid4()
    foreign_slug = "foreign" + foreign_id.hex[:12]
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO public.tenants (id,name,slug,region,status) VALUES (:id,'Foreign',:slug,'Test','active')"
                ),
                {"id": foreign_id, "slug": foreign_slug},
            )
            await conn.execute(
                text("UPDATE public.admins SET tenant_id=:tenant,role='admin_tenant' WHERE id=:id"),
                {"tenant": foreign_id, "id": foreign_actor},
            )
        with pytest.raises(NotificationRequestConflictError):
            await register_manual_notification(
                tenant,
                actor_id=foreign_actor,
                request_key=uuid.uuid4(),
                contact_id=contact,
                dossier_id=dossier,
                event_type=NotificationEventType.decision_finale,
                cipher=cipher,
            )
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE public.admins SET tenant_id=:tenant WHERE id=:id"),
                {"tenant": tenant.id, "id": foreign_actor},
            )
            await conn.execute(text("DELETE FROM public.tenants WHERE id=:id"), {"id": foreign_id})


@pytest.mark.asyncio
async def test_tenant_removal_stops_before_cleanup_when_notification_retained(
    environment, monkeypatch
):
    sessions, _, tenant, cipher, actor, _, contact, _, dossier = environment
    await register_manual_notification(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        contact_id=contact,
        dossier_id=dossier,
        event_type=NotificationEventType.decision_finale,
        cipher=cipher,
    )
    monkeypatch.setattr("app.core.tenant_lifecycle.get_session_factory", lambda: sessions)
    service = TenantProvisioningService()
    service._empty_and_remove_bucket = AsyncMock()
    with pytest.raises(TenantRetentionConflictError):
        await service.deprovision_tenant(tenant.slug, tenant_id=tenant.id, actor_id=actor)
    service._empty_and_remove_bucket.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_claim_and_expiry_are_single_attempt_and_audited(environment):
    sessions, engine, tenant, cipher, actor, _, contact, _, dossier = environment
    event = await register_manual_notification(
        tenant,
        actor_id=actor,
        request_key=uuid.uuid4(),
        contact_id=contact,
        dossier_id=dossier,
        event_type=NotificationEventType.decision_finale,
        cipher=cipher,
    )

    async def claim():
        async with sessions.begin() as session:
            return await claim_next_notification(session)

    outcomes = await asyncio.gather(*(claim() for _ in range(12)))
    claims = [item for item in outcomes if item is not None]
    assert len(claims) == 1 and claims[0].id == event.id
    wrong = NotificationClaim(event.id, tenant.id, uuid.uuid4())
    with pytest.raises(NotificationLeaseLostError):
        async with sessions.begin() as session:
            await quarantine_notification(session, wrong)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE public.notification_outbox_events SET lease_until=now()-interval '1 second' WHERE id=:id"
            ),
            {"id": event.id},
        )
    constraint = "reject_exp_" + tenant.id.hex
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"ALTER TABLE public.audit_logs ADD CONSTRAINT {constraint} CHECK (tenant_slug <> '{tenant.slug}' OR action <> 'notif_lease_expired') NOT VALID"
                )
            )
        with pytest.raises(IntegrityError):
            async with sessions.begin() as session:
                await quarantine_expired_notifications(session)
        async with engine.begin() as conn:
            assert (
                await conn.scalar(
                    text("SELECT state FROM public.notification_outbox_events WHERE id=:id"),
                    {"id": event.id},
                )
                == "processing"
            )
            await conn.execute(text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT {constraint}"))
        async with sessions.begin() as session:
            assert await quarantine_expired_notifications(session) == 1
        async with sessions.begin() as session:
            assert await claim_next_notification(session) is None
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT state,attempts,outcome_code FROM public.notification_outbox_events WHERE id=:id"
                    ),
                    {"id": event.id},
                )
            ).one()
            assert row == ("uncertain", 1, "lease_expired")
            assert (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM public.audit_logs WHERE tenant_slug=:slug AND action='notif_lease_expired'"
                    ),
                    {"slug": tenant.slug},
                )
                == 1
            )
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"ALTER TABLE public.audit_logs DROP CONSTRAINT IF EXISTS {constraint}")
            )
