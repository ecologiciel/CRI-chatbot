"""Publication transactions on a disposable PostgreSQL fixture only."""
import asyncio
import os
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select, text
from qdrant_client import AsyncQdrantClient, models
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.tenant import update_demo_publication, update_tenant
from app.core.database import set_tenant_search_path
from app.core.exceptions import TenantLifecycleBusyError
from app.core.tenant import TenantContext
from app.services.rag.ai_authorization import _lock_document_ai, revoke_document_ai_grant
from app.models.audit import AuditLog
from app.models.enums import KBDocumentStatus, TenantStatus
from app.models.tenant import Tenant
from app.models.kb import KBDocument, KBDocumentAIGrant, KBChunk
from app.schemas.auth import AdminTokenPayload
from app.schemas.tenant import DemoPublicationUpdate, TenantUpdate

URL = os.getenv("TEST_PUBLICATION_DB_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires disposable PostgreSQL")


@pytest.mark.asyncio
async def test_publication_waits_for_row_and_keeps_concurrent_configuration():
    database = make_url(URL)
    if database.host != "fixture-db" or not database.database.startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture database")
    engine = create_async_engine(URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    qdrant = AsyncQdrantClient(url="http://fixture-qdrant:6333")
    await qdrant.create_collection("kb_fixture", vectors_config=models.VectorParams(size=3, distance=models.Distance.COSINE))
    await qdrant.create_collection("kb_other", vectors_config=models.VectorParams(size=3, distance=models.Distance.COSINE))
    actor_id, tenant_id = uuid.uuid4(), uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: Tenant.__table__.create(sync))
            await conn.run_sync(lambda sync: AuditLog.__table__.create(sync))
            for schema in ("tenant_fixture", "tenant_other"):
                await conn.execute(text(f"CREATE SCHEMA {schema}"))
                await conn.execute(text("SELECT pg_catalog.set_config('search_path', :path, true)"),
                                   {"path": f"{schema}, pg_catalog, pg_temp"})
                await conn.run_sync(lambda sync: KBDocument.__table__.create(sync, checkfirst=True))
                await conn.run_sync(lambda sync: KBDocumentAIGrant.__table__.create(sync, checkfirst=True))
                await conn.run_sync(lambda sync: KBChunk.__table__.create(sync, checkfirst=True))
        async with factory.begin() as session:
            session.add(Tenant(id=tenant_id, name="Fixture", slug="fixture", region="Fixture",
                               status=TenantStatus.active, public_config={"web_enabled": False, "disclaimer": "before"}))
        admin = AdminTokenPayload(sub=str(actor_id), role="super_admin", tenant_id=None,
                                  exp=9999999999, iat=1700000000, jti=str(uuid.uuid4()), type="access")
        with patch("app.api.v1.tenant.get_session_factory", return_value=factory), \
             patch("app.api.v1.tenant.get_qdrant", return_value=qdrant), \
             patch("app.api.v1.tenant.get_settings", return_value=SimpleNamespace(embedding_dimension=3)):
            # A source in another institution must not make this demo eligible.
            async with factory.begin() as session:
                await set_tenant_search_path(session, "tenant_other")
                other_doc = uuid.uuid4()
                session.add(KBDocument(id=other_doc, title="Other fixture", status=KBDocumentStatus.indexed,
                    validated_at=datetime.now(UTC), validated_by=actor_id, source_authority="Fixture",
                    source_reference="Ref", source_version="v1", active_index_version=1))
                await session.flush()
                session.add(KBChunk(document_id=other_doc, content="Other", chunk_index=0,
                                    index_version=1, qdrant_point_id="other-point"))
            with pytest.raises(TenantLifecycleBusyError):
                await update_demo_publication(tenant_id, DemoPublicationUpdate(enabled=True), admin)
            async with factory.begin() as session:
                await set_tenant_search_path(session, "tenant_fixture")
                doc_id = uuid.uuid4()
                point_id = str(uuid.uuid4())
                session.add(KBDocument(id=doc_id, title="Fixture", status=KBDocumentStatus.indexed,
                    validated_at=datetime.now(UTC), validated_by=actor_id, source_authority="Fixture",
                    source_reference="Ref", source_version="v1", active_index_version=1))
                await session.flush()
                session.add(KBChunk(document_id=doc_id, content="Fixture", chunk_index=0,
                                    index_version=1, qdrant_point_id=point_id))
            # A matching vector alone is insufficient without a current grant.
            await qdrant.upsert("kb_fixture", points=[models.PointStruct(id=point_id, vector=[0.1, 0.2, 0.3])], wait=True)
            with pytest.raises(TenantLifecycleBusyError):
                await update_demo_publication(tenant_id, DemoPublicationUpdate(enabled=True), admin)
            async with factory.begin() as session:
                await set_tenant_search_path(session, "tenant_fixture")
                session.add(KBDocumentAIGrant(document_id=doc_id, file_sha256="a" * 64, provider="gemini",
                    allow_embedding=True, allow_generation=False, reviewed_by=actor_id,
                    reviewed_at=datetime.now(UTC), index_version=1))
            with pytest.raises(TenantLifecycleBusyError):
                await update_demo_publication(tenant_id, DemoPublicationUpdate(enabled=True), admin)
            async with factory.begin() as session:
                await set_tenant_search_path(session, "tenant_fixture")
                grant = await session.get(KBDocumentAIGrant, doc_id)
                grant.allow_generation = True
                grant.index_version = 2
            with pytest.raises(TenantLifecycleBusyError):
                await update_demo_publication(tenant_id, DemoPublicationUpdate(enabled=True), admin)
            async with factory.begin() as session:
                await set_tenant_search_path(session, "tenant_fixture")
                grant = await session.get(KBDocumentAIGrant, doc_id)
                grant.index_version = 1
                grant.revoked_at = datetime.now(UTC)
            with pytest.raises(TenantLifecycleBusyError):
                await update_demo_publication(tenant_id, DemoPublicationUpdate(enabled=True), admin)
            async with factory.begin() as session:
                await set_tenant_search_path(session, "tenant_fixture")
                grant = await session.get(KBDocumentAIGrant, doc_id)
                grant.revoked_at = None
            await qdrant.delete("kb_fixture", points_selector=[point_id], wait=True)
            # SQL metadata alone is insufficient, even if the vector exists in another tenant collection.
            await qdrant.upsert("kb_other", points=[models.PointStruct(id=point_id, vector=[0.1, 0.2, 0.3])], wait=True)
            with pytest.raises(TenantLifecycleBusyError):
                await update_demo_publication(tenant_id, DemoPublicationUpdate(enabled=True), admin)
            await qdrant.upsert("kb_fixture", points=[models.PointStruct(id=point_id, vector=[0.1, 0.2, 0.3])], wait=True)
            # Revocation committed while the vector request is waiting must
            # prevent a publication based on the earlier grant snapshot.
            entered, release = asyncio.Event(), asyncio.Event()
            async def paused_retrieve(**kwargs):
                entered.set()
                await asyncio.wait_for(release.wait(), timeout=4)
                return await qdrant.retrieve(**kwargs)
            proxy = SimpleNamespace(retrieve=paused_retrieve)
            context = TenantContext(tenant_id, "fixture", "Fixture", "active", None)
            with patch("app.core.tenant.get_session_factory", return_value=factory), \
                 patch("app.api.v1.tenant.get_qdrant", return_value=proxy):
                publishing = asyncio.create_task(update_demo_publication(
                    tenant_id, DemoPublicationUpdate(enabled=True), admin))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=4)
                    assert await asyncio.wait_for(revoke_document_ai_grant(context, doc_id, actor_id), timeout=4)
                finally:
                    release.set()
                with pytest.raises(TenantLifecycleBusyError):
                    await asyncio.wait_for(publishing, timeout=4)
            async with factory.begin() as session:
                await set_tenant_search_path(session, "tenant_fixture")
                grant = await session.get(KBDocumentAIGrant, doc_id)
                grant.revoked_at = None
                grant.index_version = 1
            # If publication gets the shared document lock first, revocation
            # waits until the publication transaction has completed.
            locked, continue_publication = asyncio.Event(), asyncio.Event()
            async def paused_lock(session, tenant, document_id, *, shared=False):
                await _lock_document_ai(session, tenant, document_id, shared=shared)
                locked.set()
                await asyncio.wait_for(continue_publication.wait(), timeout=4)
            with patch("app.core.tenant.get_session_factory", return_value=factory), \
                 patch("app.services.rag.publication_readiness._lock_document_ai", side_effect=paused_lock):
                publishing = asyncio.create_task(update_demo_publication(
                    tenant_id, DemoPublicationUpdate(enabled=True), admin))
                revoking = None
                try:
                    await asyncio.wait_for(locked.wait(), timeout=4)
                    revoking = asyncio.create_task(revoke_document_ai_grant(context, doc_id, actor_id))
                    done, _ = await asyncio.wait({revoking}, timeout=0.2)
                    assert not done, "revocation must wait for the publication transaction"
                finally:
                    continue_publication.set()
                assert (await asyncio.wait_for(publishing, timeout=4)).public_config["web_enabled"] is True
                assert await asyncio.wait_for(revoking, timeout=4)
            await update_demo_publication(tenant_id, DemoPublicationUpdate(enabled=False), admin)
            async with factory.begin() as session:
                await set_tenant_search_path(session, "tenant_fixture")
                grant = await session.get(KBDocumentAIGrant, doc_id)
                grant.revoked_at = None
                grant.index_version = 1
            async with factory() as held:
                row = (await held.execute(select(Tenant).where(Tenant.id == tenant_id).with_for_update())).scalar_one()
                row.public_config = {"web_enabled": False, "disclaimer": "after"}
                await held.flush()
                publish = asyncio.create_task(update_demo_publication(
                    tenant_id, DemoPublicationUpdate(enabled=True), admin
                ))
                try:
                    done, _ = await asyncio.wait({publish}, timeout=0.3)
                    assert not done, "publication must wait for the concurrent transaction"
                    await held.commit()
                    result = await asyncio.wait_for(publish, timeout=5)
                finally:
                    if not publish.done():
                        publish.cancel()
                        await asyncio.gather(publish, return_exceptions=True)
            assert result.public_config == {"web_enabled": True, "disclaimer": "after"}
            async with factory() as session:
                row = await session.get(Tenant, tenant_id)
                assert row.public_config == {"web_enabled": True, "disclaimer": "after"}
                audits = (await session.execute(select(AuditLog).where(AuditLog.resource_id == str(tenant_id)))).scalars().all()
                assert len(audits) == 3
                assert all(audit.details == {"fields": ["public_config.web_enabled"]} for audit in audits)
            # A stale generic configuration cannot undo publication.
            with pytest.raises(TenantLifecycleBusyError):
                await update_tenant(tenant_id, TenantUpdate(public_config={"web_enabled": False, "disclaimer": "stale"}), admin)
            async with factory() as session:
                row = await session.get(Tenant, tenant_id)
                assert row.public_config == {"web_enabled": True, "disclaimer": "after"}
            updated = await update_tenant(tenant_id, TenantUpdate(public_config={"disclaimer": "after"}), admin)
            assert updated.public_config == {"web_enabled": True, "disclaimer": "after"}
            # A failed audit insert must roll back the publication change.
            async with factory.begin() as session:
                await session.execute(text("ALTER TABLE public.audit_logs ADD CONSTRAINT reject_fixture_audit CHECK (resource_type <> 'tenant') NOT VALID"))
            with pytest.raises(IntegrityError):
                await update_demo_publication(tenant_id, DemoPublicationUpdate(enabled=False), admin)
            async with factory.begin() as session:
                row = await session.get(Tenant, tenant_id)
                assert row.public_config == {"web_enabled": True, "disclaimer": "after"}
                await session.execute(text("ALTER TABLE public.audit_logs DROP CONSTRAINT reject_fixture_audit"))
            result = await update_demo_publication(tenant_id, DemoPublicationUpdate(enabled=False), admin)
            assert result.public_config == {"web_enabled": False, "disclaimer": "after"}
            # More than one SQL batch: only the last point is present.
            await qdrant.delete("kb_fixture", points_selector=[point_id], wait=True)
            final_point = str(uuid.UUID(int=(1 << 128) - 1))
            async with factory.begin() as session:
                await set_tenant_search_path(session, "tenant_fixture")
                await session.execute(delete(KBChunk).where(KBChunk.document_id == doc_id))
                session.add_all([KBChunk(document_id=doc_id, content="Fixture", chunk_index=i,
                    index_version=1, qdrant_point_id=str(uuid.UUID(int=i + 1))) for i in range(128)])
                session.add(KBChunk(document_id=doc_id, content="Last", chunk_index=128,
                                    index_version=1, qdrant_point_id=final_point))
            await qdrant.upsert("kb_fixture", points=[models.PointStruct(id=final_point, vector=[0.1, 0.2, 0.3])], wait=True)
            proxy = SimpleNamespace(retrieve=AsyncMock(wraps=qdrant.retrieve))
            with patch("app.api.v1.tenant.get_qdrant", return_value=proxy):
                result = await update_demo_publication(tenant_id, DemoPublicationUpdate(enabled=True), admin)
            assert result.public_config["web_enabled"] is True
            assert proxy.retrieve.await_count == 2
    finally:
        await qdrant.close()
        await engine.dispose()
