"""Authenticated document lifecycle through an ARQ worker and real Qdrant.

Uses real JWT signing, tenant resolution, account checks and Redis sessions.
Real object storage is used; antivirus and audit writes are simulated.
"""

import asyncio
import io
import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import pytest
import redis.asyncio as aioredis
from arq import create_pool
from arq.connections import RedisSettings
from arq.worker import Worker
from httpx import ASGITransport, AsyncClient
from miniopy_async import Minio
from qdrant_client import AsyncQdrantClient, models
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.tenant import TenantContext
from app.main import app
from app.models.admin import Admin
from app.models.audit import AuditLog
from app.models.enums import AdminRole, KBDocumentStatus, TenantStatus
from app.models.kb import KBChunk, KBDocument
from app.models.tenant import Tenant
from app.services.auth.jwt import JWTManager
from app.services.auth.session_manager import SessionManager

DB_URL = os.getenv("TEST_KB_HTTP_DB_URL")
REDIS_URL = os.getenv("TEST_KB_HTTP_REDIS_URL")
MINIO_ENDPOINT = os.getenv("TEST_KB_HTTP_MINIO_ENDPOINT")
QDRANT_URL = os.getenv("TEST_KB_HTTP_QDRANT_URL")
pytestmark = pytest.mark.skipif(
    not DB_URL or not REDIS_URL or not MINIO_ENDPOINT or not QDRANT_URL,
    reason="requires isolated PostgreSQL, Redis and MinIO",
)


@pytest.mark.asyncio
async def test_authenticated_document_lifecycle_and_tenant_bucket_isolation():
    database = make_url(DB_URL)
    if not database.database.startswith("ragtest_") or database.host != "fixture-db":
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    if urlparse(REDIS_URL).hostname != "fixture-redis":
        raise RuntimeError("Refusing non-fixture Redis")
    if MINIO_ENDPOINT != "fixture-minio:9000":
        raise RuntimeError("Refusing non-fixture MinIO")
    if QDRANT_URL != "http://fixture-qdrant:6333":
        raise RuntimeError("Refusing non-fixture Qdrant")
    qdrant = AsyncQdrantClient(url=QDRANT_URL)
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
                await conn.run_sync(lambda c: KBChunk.__table__.create(c, checkfirst=True))
        async with factory() as session:
            session.add_all(
                [
                    Tenant(
                        id=t.id,
                        slug=t.slug,
                        name=t.name,
                        region="fixture",
                        status=TenantStatus.active,
                    )
                    for t in (a, b)
                ]
            )
            await session.flush()
            session.add_all(
                [
                    Admin(
                        id=ident,
                        email=f"{ident}@example.invalid",
                        password_hash="fixture",
                        full_name="Fixture",
                        role=AdminRole.admin_tenant,
                        tenant_id=tenant.id,
                        is_active=True,
                    )
                    for ident, tenant in ((admin_a, a), (admin_b, b))
                ]
            )
            await session.commit()
        for tenant, content in ((a, b"alpha-private-fixture"), (b, b"beta-private-fixture")):
            await minio.make_bucket(tenant.minio_bucket)
            await minio.put_object(
                tenant.minio_bucket, "kb/fixture.txt", io.BytesIO(content), len(content)
            )
        with (
            patch("app.core.tenant.get_session_factory", return_value=factory),
            patch("app.core.rbac.get_session_factory", return_value=factory),
            patch("app.services.auth.session_manager.get_session_manager", return_value=manager),
            patch("app.core.audit_middleware._fire_audit", AsyncMock(return_value=True)),
            patch("app.api.v1.kb.get_arq_pool", return_value=queue),
            patch("app.api.v1.kb.get_minio", MagicMock(return_value=minio)) as get_store,
            patch("app.core.minio.get_minio", return_value=minio),
            patch("app.api.v1.kb.scan_document", AsyncMock()),
        ):
            for tenant, doc_id in ((a, doc_a), (b, doc_b)):
                async with tenant.db_session() as session:
                    session.add(
                        KBDocument(
                            id=doc_id,
                            title=f"Fixture {tenant.name}",
                            language="fr",
                            category=f"category-{tenant.name[-1]}",
                            file_path="kb/fixture.txt",
                            status=KBDocumentStatus.pending_validation,
                        )
                    )
            tokens = {}
            for admin_id, tenant in ((admin_a, a), (admin_b, b)):
                token, jti = JWTManager.create_access_token(
                    admin_id, AdminRole.admin_tenant.value, tenant.id
                )
                await manager.register_session(str(admin_id), jti, "127.0.0.1")
                tokens[tenant.id] = token
            headers_a = {"X-Tenant-ID": str(a.id), "Authorization": f"Bearer {tokens[a.id]}"}
            headers_b = {"X-Tenant-ID": str(b.id), "Authorization": f"Bearer {tokens[b.id]}"}
            async with AsyncClient(
                transport=ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="http://test"
            ) as client:
                for tenant, own_id, other_id, own_category, other_category in (
                    (a, doc_a, doc_b, "category-A", "category-B"),
                    (b, doc_b, doc_a, "category-B", "category-A"),
                ):
                    headers = headers_a if tenant.id == a.id else headers_b
                    listing = await client.get("/api/v1/kb/documents", headers=headers)
                    assert listing.status_code == 200
                    assert listing.json()["total"] == 1
                    assert [item["id"] for item in listing.json()["items"]] == [str(own_id)]
                    assert str(other_id) not in listing.text
                    categories = await client.get(
                        "/api/v1/kb/documents/categories", headers=headers
                    )
                    assert categories.status_code == 200 and categories.json() == [own_category]
                    assert other_category not in categories.text
                    filtered = await client.get(
                        "/api/v1/kb/documents", headers=headers, params={"category": other_category}
                    )
                    assert filtered.status_code == 200 and filtered.json()["total"] == 0
                own = await client.get(f"/api/v1/kb/documents/{doc_a}", headers=headers_a)
                assert own.status_code == 200 and own.json()["id"] == str(doc_a)
                a_file = await client.get(f"/api/v1/kb/documents/{doc_a}/file", headers=headers_a)
                b_file = await client.get(f"/api/v1/kb/documents/{doc_b}/file", headers=headers_b)
                assert a_file.status_code == 200 and a_file.content == b"alpha-private-fixture"
                assert b_file.status_code == 200 and b_file.content == b"beta-private-fixture"
                calls_before_denials = get_store.call_count
                switched = await client.get(
                    f"/api/v1/kb/documents/{doc_a}", headers={**headers_a, "X-Tenant-ID": str(b.id)}
                )
                assert switched.status_code == 403
                assert (
                    await client.get(f"/api/v1/kb/documents/{doc_a}", headers=headers_b)
                ).status_code == 404
                assert (
                    await client.get(f"/api/v1/kb/documents/{doc_a}/file", headers=headers_b)
                ).status_code == 404
                evidence = {
                    "source_authority": "Fixture",
                    "source_reference": "Ref",
                    "source_version": "v1",
                    "external_ai_authorized": True,
                }
                assert (
                    await client.post(
                        f"/api/v1/kb/documents/{doc_a}/validate", headers=headers_b, json=evidence
                    )
                ).status_code == 404
                assert (
                    await client.post(f"/api/v1/kb/documents/{doc_a}/reindex", headers=headers_b)
                ).status_code == 404
                assert (
                    await client.delete(f"/api/v1/kb/documents/{doc_a}", headers=headers_b)
                ).status_code == 404
                assert (
                    await client.get(f"/api/v1/kb/documents/{doc_b}", headers=headers_b)
                ).status_code == 200
                assert (
                    await client.get(
                        f"/api/v1/kb/documents/{doc_b}", headers={"X-Tenant-ID": str(b.id)}
                    )
                ).status_code == 401
            assert get_store.call_count == calls_before_denials
            for tenant, document_id in ((a, doc_a), (b, doc_b)):
                async with tenant.db_session() as session:
                    row = await session.get(KBDocument, document_id)
                    assert row.status == KBDocumentStatus.pending_validation
                    assert row.validated_at is None
            async with AsyncClient(
                transport=ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="http://test"
            ) as client:
                uploaded = await client.post(
                    "/api/v1/kb/documents",
                    headers=headers_a,
                    data={"title": "Synthetic public document", "language": "fr"},
                    files={
                        "file": (
                            "fixture.txt",
                            b"Synthetic document for institution A",
                            "text/plain",
                        )
                    },
                )
                assert uploaded.status_code == 202, uploaded.text
                new_id = uploaded.json()["id"]
                assert uploaded.json()["status"] == "pending_validation"
                assert await queue.queued_jobs() == []
                own_file = await client.get(
                    f"/api/v1/kb/documents/{new_id}/file", headers=headers_a
                )
                assert (
                    own_file.status_code == 200
                    and own_file.content == b"Synthetic document for institution A"
                )
                assert (
                    await client.get(f"/api/v1/kb/documents/{new_id}/file", headers=headers_b)
                ).status_code == 404
                evidence = {
                    "source_authority": "Fixture",
                    "source_reference": "Ref",
                    "source_version": "v1",
                    "external_ai_authorized": True,
                }
                assert (
                    await client.post(
                        f"/api/v1/kb/documents/{new_id}/validate", headers=headers_b, json=evidence
                    )
                ).status_code == 404
                assert await queue.queued_jobs() == []
                for invalid_authorization in (None, False, "true"):
                    invalid_evidence = dict(evidence)
                    if invalid_authorization is None:
                        del invalid_evidence["external_ai_authorized"]
                    else:
                        invalid_evidence["external_ai_authorized"] = invalid_authorization
                    denied = await client.post(
                        f"/api/v1/kb/documents/{new_id}/validate",
                        headers=headers_a,
                        json=invalid_evidence,
                    )
                    assert denied.status_code == 422
                    assert await queue.queued_jobs() == []
                assert (
                    await client.get(f"/api/v1/kb/documents/{new_id}", headers=headers_a)
                ).json()["status"] == "pending_validation"
                accepted = await client.post(
                    f"/api/v1/kb/documents/{new_id}/validate", headers=headers_a, json=evidence
                )
                assert accepted.status_code == 202, accepted.text
                assert accepted.json()["status"] == "pending"
                jobs = await queue.queued_jobs()
                assert len(jobs) == 1
                assert jobs[0].function == "ingest_document_task" and jobs[0].args == (
                    a.slug,
                    new_id,
                )
                assert (
                    await client.post(
                        f"/api/v1/kb/documents/{new_id}/validate", headers=headers_a, json=evidence
                    )
                ).status_code == 422
                assert len(await queue.queued_jobs()) == 1
                second = await client.post(
                    "/api/v1/kb/documents",
                    headers=headers_a,
                    data={"title": "Synthetic enqueue failure", "language": "fr"},
                    files={"file": ("failure.txt", b"Synthetic failure test", "text/plain")},
                )
                assert second.status_code == 202
                failure_id = second.json()["id"]
                with patch(
                    "app.api.v1.kb.get_arq_pool", side_effect=RuntimeError("private-fixture-error")
                ):
                    unavailable = await client.post(
                        f"/api/v1/kb/documents/{failure_id}/validate",
                        headers=headers_a,
                        json=evidence,
                    )
                assert unavailable.status_code == 503
                assert "private-fixture-error" not in unavailable.text
                assert len(await queue.queued_jobs()) == 1
                failure = await client.get(f"/api/v1/kb/documents/{failure_id}", headers=headers_a)
                assert failure.status_code == 200 and failure.json()["status"] == "error"
                assert "private-fixture-error" not in failure.text
            async with engine.connect() as conn:
                audit = (
                    await conn.execute(
                        text(
                            "SELECT tenant_slug, user_id, details FROM public.audit_logs WHERE action='kb_validate' AND resource_id=:id"
                        ),
                        {"id": new_id},
                    )
                ).one()
                assert audit.tenant_slug == a.slug and audit.user_id == admin_a
                assert audit.details == {"decision": "approved", "external_ai_authorized": True}
            # Create the other institution's independent approved source.
            async with AsyncClient(
                transport=ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="http://test"
            ) as client:
                uploaded_b = await client.post(
                    "/api/v1/kb/documents",
                    headers=headers_b,
                    data={"title": "Synthetic B", "language": "fr"},
                    files={
                        "file": (
                            "fixture-b.txt",
                            b"Synthetic document exclusively for institution B",
                            "text/plain",
                        )
                    },
                )
                assert uploaded_b.status_code == 202
                id_b = uploaded_b.json()["id"]
                approved_b = await client.post(
                    f"/api/v1/kb/documents/{id_b}/validate", headers=headers_b, json=evidence
                )
                assert approved_b.status_code == 202
            for tenant in (a, b):
                await qdrant.create_collection(
                    tenant.qdrant_collection,
                    vectors_config=models.VectorParams(size=768, distance=models.Distance.COSINE),
                )
            embedding = AsyncMock()
            embedding.embed_batch.side_effect = lambda texts, tenant: [[0.1] * 768 for _ in texts]
            embedding.embed_single.return_value = [0.1] * 768
            from app.services.rag.ingestion import IngestionService
            from app.services.rag.retrieval import RetrievalService
            from app.workers.ingestion import ingest_document_task

            with (
                patch("app.core.tenant_lifecycle.get_session_factory", return_value=factory),
                patch("app.services.rag.ingestion.get_qdrant", return_value=qdrant),
                patch("app.services.rag.ingestion.get_embedding_service", return_value=embedding),
                patch("app.services.rag.ingestion.get_gemini_service", return_value=AsyncMock()),
                patch("app.services.rag.retrieval.get_qdrant", return_value=qdrant),
                patch("app.services.rag.retrieval.get_embedding_service", return_value=embedding),
                patch("app.services.antivirus.scan_document", AsyncMock()),
                patch(
                    "app.workers.ingestion.get_settings",
                    return_value=MagicMock(extraction_service_url=""),
                ),
            ):
                service = IngestionService()
                service._enrich_metadata = AsyncMock(
                    side_effect=lambda texts, tenant: [{} for _ in texts]
                )
                if os.getenv("TEST_KB_EXTERNAL_WORKER") == "1":

                    async def wait_for_external_worker():
                        while True:
                            async with a.db_session() as session:
                                document_a = await session.get(KBDocument, uuid.UUID(new_id))
                                status_a = document_a.status
                            async with b.db_session() as session:
                                document_b = await session.get(KBDocument, uuid.UUID(id_b))
                                status_b = document_b.status
                            if status_a == status_b == KBDocumentStatus.indexed:
                                return
                            if KBDocumentStatus.error in (status_a, status_b):
                                raise AssertionError("External worker reported document error")
                            await asyncio.sleep(0.2)

                    await asyncio.wait_for(wait_for_external_worker(), timeout=50)
                else:
                    with patch(
                        "app.services.rag.ingestion.get_ingestion_service", return_value=service
                    ):
                        worker = Worker(
                            [ingest_document_task],
                            redis_pool=queue,
                            burst=True,
                            handle_signals=False,
                            poll_delay=0.01,
                        )
                        await worker.async_run()
                        assert worker.jobs_complete == 2
                        assert worker.jobs_failed == 0
                assert await queue.queued_jobs() == []
                retrieval = RetrievalService()
                result_a = await retrieval.retrieve(a, "question", language="fr")
                result_b = await retrieval.retrieve(b, "question", language="fr")
                assert [chunk.document_id for chunk in result_a.chunks] == [new_id]
                assert [chunk.document_id for chunk in result_b.chunks] == [id_b]
                assert "institution A" in result_a.chunks[0].content
                assert "institution B" in result_b.chunks[0].content
                for tenant, ident in ((a, new_id), (b, id_b)):
                    async with tenant.db_session() as session:
                        document = await session.get(KBDocument, uuid.UUID(ident))
                        assert document.status == KBDocumentStatus.indexed
                        assert document.chunk_count > 0
    finally:
        await qdrant.close()
        await queue.aclose()
        await redis.aclose()
        async with engine.begin() as conn:
            for tenant in (a, b):
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {tenant.db_schema} CASCADE"))
        await engine.dispose()
