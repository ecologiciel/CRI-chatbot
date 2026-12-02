"""Authenticated HTTP document isolation with disposable PostgreSQL, Redis and MinIO.

Uses real JWT signing, tenant resolution, account checks and Redis sessions.
Real object storage is used; antivirus and audit writes are simulated.
"""
import hashlib
import io
import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import pytest
import redis.asyncio as aioredis
from arq import create_pool
from arq.connections import RedisSettings
from httpx import ASGITransport, AsyncClient
from miniopy_async import Minio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.tenant import TenantContext
from app.main import app
from app.models.admin import Admin
from app.models.audit import AuditLog
from app.models.enums import AdminRole, KBDocumentStatus, TenantStatus
from app.models.kb import KBChunk, KBDocument, KBDocumentAIGrant
from app.models.tenant import Tenant
from app.services.auth.jwt import JWTManager
from app.services.auth.session_manager import SessionManager

DB_URL = os.getenv("TEST_KB_HTTP_DB_URL")
REDIS_URL = os.getenv("TEST_KB_HTTP_REDIS_URL")
MINIO_ENDPOINT = os.getenv("TEST_KB_HTTP_MINIO_ENDPOINT")
pytestmark = pytest.mark.skipif(not DB_URL or not REDIS_URL or not MINIO_ENDPOINT, reason="requires isolated PostgreSQL, Redis and MinIO")


@pytest.mark.asyncio
async def test_authenticated_document_lifecycle_and_tenant_bucket_isolation():
    database = make_url(DB_URL)
    if not database.database.startswith("ragtest_") or database.host != "fixture-db":
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    if urlparse(REDIS_URL).hostname != "fixture-redis":
        raise RuntimeError("Refusing non-fixture Redis")
    if MINIO_ENDPOINT != "fixture-minio:9000":
        raise RuntimeError("Refusing non-fixture MinIO")
    minio = Minio(MINIO_ENDPOINT, access_key="fixtureuser", secret_key="fixture-pass", secure=False)
    engine = create_async_engine(DB_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    redis = aioredis.from_url(REDIS_URL, decode_responses=True)
    manager = SessionManager(redis)
    queue = await create_pool(RedisSettings(host="fixture-redis", port=6379))
    suffix = uuid.uuid4().hex[:12]
    a = TenantContext(uuid.uuid4(), f"a{suffix}", "Institution A", "active", None)
    b = TenantContext(uuid.uuid4(), f"b{suffix}", "Institution B", "active", None)
    admin_a, admin_b, doc_a, doc_b = (uuid.uuid4() for _ in range(4))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda c: Tenant.__table__.create(c, checkfirst=True))
            await conn.run_sync(lambda c: Admin.__table__.create(c, checkfirst=True))
            await conn.run_sync(lambda c: AuditLog.__table__.create(c, checkfirst=True))
            for tenant in (a, b):
                await conn.execute(text(f"CREATE SCHEMA {tenant.db_schema}"))
                await conn.execute(text(f"SET LOCAL search_path TO {tenant.db_schema}, public"))
                await conn.run_sync(lambda c: KBDocument.__table__.create(c, checkfirst=True))
                await conn.run_sync(lambda c: KBDocumentAIGrant.__table__.create(c, checkfirst=True))
                await conn.run_sync(lambda c: KBChunk.__table__.create(c, checkfirst=True))
        async with factory() as session:
            session.add_all([
                Tenant(id=t.id, slug=t.slug, name=t.name, region="fixture", status=TenantStatus.active)
                for t in (a, b)
            ])
            await session.flush()
            session.add_all([
                Admin(id=ident, email=f"{ident}@example.invalid", password_hash="fixture", full_name="Fixture",
                      role=AdminRole.admin_tenant, tenant_id=tenant.id, is_active=True)
                for ident, tenant in ((admin_a, a), (admin_b, b))
            ])
            await session.commit()
        for tenant, content in ((a, b"alpha-private-fixture"), (b, b"beta-private-fixture")):
            await minio.make_bucket(tenant.minio_bucket)
            await minio.put_object(tenant.minio_bucket, "kb/fixture.txt", io.BytesIO(content), len(content))
        with patch("app.core.tenant.get_session_factory", return_value=factory), \
             patch("app.core.rbac.get_session_factory", return_value=factory), \
             patch("app.services.auth.session_manager.get_session_manager", return_value=manager), \
             patch("app.core.audit_middleware._fire_audit", AsyncMock(return_value=True)), \
             patch("app.api.v1.kb.get_arq_pool", return_value=queue), \
             patch("app.api.v1.kb.get_minio", MagicMock(return_value=minio)) as get_store, \
             patch("app.core.minio.get_minio", return_value=minio), \
             patch("app.api.v1.kb.scan_document", AsyncMock()):
            for tenant, doc_id in ((a, doc_a), (b, doc_b)):
                async with tenant.db_session() as session:
                    session.add(KBDocument(id=doc_id, title=f"Fixture {tenant.name}", language="fr",
                                           file_path="kb/fixture.txt", status=KBDocumentStatus.pending_validation))
            tokens = {}
            for admin_id, tenant in ((admin_a, a), (admin_b, b)):
                token, jti = JWTManager.create_access_token(admin_id, AdminRole.admin_tenant.value, tenant.id)
                await manager.register_session(str(admin_id), jti, "127.0.0.1")
                tokens[tenant.id] = token
            headers_a = {"X-Tenant-ID": str(a.id), "Authorization": f"Bearer {tokens[a.id]}"}
            headers_b = {"X-Tenant-ID": str(b.id), "Authorization": f"Bearer {tokens[b.id]}"}
            async with AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="http://test") as client:
                own = await client.get(f"/api/v1/kb/documents/{doc_a}", headers=headers_a)
                assert own.status_code == 200 and own.json()["id"] == str(doc_a)
                a_file = await client.get(f"/api/v1/kb/documents/{doc_a}/file", headers=headers_a)
                b_file = await client.get(f"/api/v1/kb/documents/{doc_b}/file", headers=headers_b)
                assert a_file.status_code == 200 and a_file.content == b"alpha-private-fixture"
                assert b_file.status_code == 200 and b_file.content == b"beta-private-fixture"
                calls_before_denials = get_store.call_count
                switched = await client.get(f"/api/v1/kb/documents/{doc_a}", headers={**headers_a, "X-Tenant-ID": str(b.id)})
                assert switched.status_code == 403
                assert (await client.get(f"/api/v1/kb/documents/{doc_a}", headers=headers_b)).status_code == 404
                assert (await client.get(f"/api/v1/kb/documents/{doc_a}/file", headers=headers_b)).status_code == 404
                assert (await client.get(f"/api/v1/kb/documents/{doc_a}/ai-authorization-evidence", headers=headers_b)).status_code == 404
                assert (await client.get(f"/api/v1/kb/documents/{doc_a}/ai-authorization-evidence", headers={"X-Tenant-ID": str(a.id)})).status_code == 401
                evidence = {"source_authority": "Fixture", "source_reference": "Ref", "source_version": "v1", "external_ai_authorized": True, "reviewed_file_sha256": "a" * 64}
                assert (await client.post(f"/api/v1/kb/documents/{doc_a}/validate", headers=headers_b, json=evidence)).status_code == 404
                assert (await client.post(f"/api/v1/kb/documents/{doc_a}/reindex", headers=headers_b)).status_code == 404
                assert (await client.delete(f"/api/v1/kb/documents/{doc_a}", headers=headers_b)).status_code == 404
                assert (await client.get(f"/api/v1/kb/documents/{doc_b}", headers=headers_b)).status_code == 200
                assert (await client.get(f"/api/v1/kb/documents/{doc_b}", headers={"X-Tenant-ID": str(b.id)})).status_code == 401
            assert get_store.call_count == calls_before_denials
            for tenant, document_id in ((a, doc_a), (b, doc_b)):
                async with tenant.db_session() as session:
                    row = await session.get(KBDocument, document_id)
                    assert row.status == KBDocumentStatus.pending_validation
                    assert row.validated_at is None
            async with AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="http://test") as client:
                uploaded = await client.post(
                    "/api/v1/kb/documents", headers=headers_a,
                    data={"title": "Synthetic public document", "language": "fr"},
                    files={"file": ("fixture.txt", b"Synthetic document for institution A", "text/plain")},
                )
                assert uploaded.status_code == 202, uploaded.text
                new_id = uploaded.json()["id"]
                assert uploaded.json()["status"] == "pending_validation"
                before = await client.get(f"/api/v1/kb/documents/{new_id}/ai-authorization-evidence", headers=headers_a)
                assert before.status_code == 200 and before.json() == {"audit_event_found": False}
                assert await queue.queued_jobs() == []
                own_file = await client.get(f"/api/v1/kb/documents/{new_id}/file", headers=headers_a)
                assert own_file.status_code == 200 and own_file.content == b"Synthetic document for institution A"
                assert (await client.get(f"/api/v1/kb/documents/{new_id}/file", headers=headers_b)).status_code == 404
                evidence = {"source_authority": "Fixture", "source_reference": "Ref", "source_version": "v1", "external_ai_authorized": True,
                            "reviewed_file_sha256": hashlib.sha256(b"Synthetic document for institution A").hexdigest()}
                assert (await client.post(f"/api/v1/kb/documents/{new_id}/validate", headers=headers_b, json=evidence)).status_code == 404
                assert await queue.queued_jobs() == []
                accepted = await client.post(f"/api/v1/kb/documents/{new_id}/validate", headers=headers_a, json=evidence)
                assert accepted.status_code == 202, accepted.text
                assert accepted.json()["status"] == "pending"
                review = {"confirmed": True, "file_sha256": hashlib.sha256(b"Synthetic document for institution A").hexdigest(),
                          "provider": "gemini", "allow_embedding": True, "allow_generation": True}
                review_url = f"/api/v1/kb/documents/{new_id}/ai-review"
                assert (await client.get(review_url, headers=headers_b)).status_code == 404
                assert (await client.post(review_url, headers=headers_a, json={**review, "confirmed": False})).status_code == 422
                assert (await client.post(review_url, headers=headers_b, json=review)).status_code == 404
                assert (await client.post(review_url, headers=headers_a, json={**review, "file_sha256": "a" * 64})).status_code == 422
                partial = await client.post(review_url, headers=headers_a, json={**review, "allow_generation": False})
                assert partial.status_code == 200
                assert (await client.get(review_url, headers=headers_a)).json() == {"state": "recorded", "provider": "gemini", "allow_embedding": True, "allow_generation": False, "search_metadata_eligible": False, "enforcement_active": False}
                recorded = await client.post(review_url, headers=headers_a, json=review)
                assert recorded.status_code == 200 and recorded.json() == {"recorded": True, "enforcement_active": False}
                assert (await client.get(review_url, headers=headers_a)).json() == {"state": "recorded", "provider": "gemini", "allow_embedding": True, "allow_generation": True, "search_metadata_eligible": False, "enforcement_active": False}
                assert (await client.post(review_url + "/revoke", headers=headers_b)).status_code == 404
                assert (await client.post(review_url + "/revoke", headers=headers_a)).json() == {"revoked": True, "enforcement_active": False}
                assert (await client.get(review_url, headers=headers_a)).json() == {"state": "revoked", "provider": "gemini", "allow_embedding": False, "allow_generation": False, "search_metadata_eligible": False, "enforcement_active": False}
                after = await client.get(f"/api/v1/kb/documents/{new_id}/ai-authorization-evidence", headers=headers_a)
                assert after.status_code == 200 and after.json() == {"audit_event_found": True}
                assert (await client.get(f"/api/v1/kb/documents/{new_id}/ai-authorization-evidence", headers=headers_b)).status_code == 404
                jobs = await queue.queued_jobs()
                assert len(jobs) == 1
                assert jobs[0].function == "ingest_document_task" and jobs[0].args == (a.slug, new_id)
                assert (await client.post(f"/api/v1/kb/documents/{new_id}/validate", headers=headers_a, json=evidence)).status_code == 422
                assert len(await queue.queued_jobs()) == 1
                second = await client.post(
                    "/api/v1/kb/documents", headers=headers_a,
                    data={"title": "Synthetic enqueue failure", "language": "fr"},
                    files={"file": ("failure.txt", b"Synthetic failure test", "text/plain")},
                )
                assert second.status_code == 202
                failure_id = second.json()["id"]
                evidence["reviewed_file_sha256"] = hashlib.sha256(b"Synthetic failure test").hexdigest()
                with patch("app.api.v1.kb.get_arq_pool", side_effect=RuntimeError("private-fixture-error")):
                    unavailable = await client.post(f"/api/v1/kb/documents/{failure_id}/validate", headers=headers_a, json=evidence)
                assert unavailable.status_code == 503
                assert "private-fixture-error" not in unavailable.text
                assert len(await queue.queued_jobs()) == 1
                failure = await client.get(f"/api/v1/kb/documents/{failure_id}", headers=headers_a)
                assert failure.status_code == 200 and failure.json()["status"] == "error"
                assert "private-fixture-error" not in failure.text
            async with engine.connect() as conn:
                audit = (await conn.execute(text(
                    "SELECT tenant_slug, user_id, details FROM public.audit_logs WHERE action='kb_validate' AND resource_id=:id"
                ), {"id": new_id})).one()
                assert audit.tenant_slug == a.slug and audit.user_id == admin_a
                assert audit.details == {"decision": "approved", "external_ai_authorized": True}
    finally:
        await queue.aclose()
        await redis.aclose()
        async with engine.begin() as conn:
            for tenant in (a, b):
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {tenant.db_schema} CASCADE"))
        await engine.dispose()
