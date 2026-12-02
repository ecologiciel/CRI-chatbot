"""Provision two tenants via authenticated HTTP on disposable real services."""
import asyncio
import hashlib
import os
import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import pytest
import redis.asyncio as aioredis
from arq import create_pool
from arq.connections import RedisSettings
from httpx import ASGITransport, AsyncClient
from miniopy_async import Minio
from qdrant_client import AsyncQdrantClient
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.main import app
from app.models.admin import Admin
from app.models.enums import AdminRole
from app.models.kb import KBDocument, KBDocumentAIGrant
from app.models.tenant_key import TenantKey
from app.services.auth.jwt import JWTManager
from app.services.auth.session_manager import SessionManager
from app.services.rag.retrieval import RetrievalService

DB_URL = os.getenv("TEST_PROVISION_DB_URL")
REDIS_URL = os.getenv("TEST_PROVISION_REDIS_URL")
pytestmark = pytest.mark.skipif(not DB_URL or not REDIS_URL, reason="requires disposable services")


@pytest.mark.asyncio
async def test_http_creates_isolated_institution_resources(tmp_path):
    database = make_url(DB_URL)
    if database.host != "fixture-db" or not database.database.startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    if urlparse(REDIS_URL).hostname != "fixture-redis":
        raise RuntimeError("Refusing non-fixture Redis")
    engine = create_async_engine(DB_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    redis = aioredis.from_url(REDIS_URL, decode_responses=True)
    manager = SessionManager(redis)
    queue = await create_pool(RedisSettings(host="fixture-redis", port=6379))
    qdrant = AsyncQdrantClient(url="http://fixture-qdrant:6333")
    minio = Minio("fixture-minio:9000", access_key="fixtureuser", secret_key="fixture-pass", secure=False)
    admin_id = uuid.uuid4()
    suffix = uuid.uuid4().hex[:10]
    slugs = ("alpha" + suffix, "bravo" + suffix)
    tenant_ids = []
    try:
        from app.services.auth.service import AuthService
        async with factory() as session:
            session.add(Admin(id=admin_id, email=f"{admin_id}@example.com", password_hash=AuthService.hash_password("Fixture-Super-Password-42!"),
                              full_name="Fixture", role=AdminRole.super_admin, tenant_id=None,
                              is_active=True))
            await session.commit()
        token, jti = JWTManager.create_access_token(admin_id, AdminRole.super_admin.value, None)
        await manager.register_session(str(admin_id), jti, "127.0.0.1")
        headers = {"Authorization": f"Bearer {token}"}
        with ExitStack() as stack:
            stack.enter_context(patch("app.core.rbac.get_session_factory", return_value=factory))
            stack.enter_context(patch("app.core.tenant.get_session_factory", return_value=factory))
            stack.enter_context(patch("app.api.v1.admins.get_session_factory", return_value=factory))
            stack.enter_context(patch("app.api.v1.tenant.get_session_factory", return_value=factory))
            stack.enter_context(patch("app.api.v1.tenant.get_qdrant", return_value=qdrant))
            stack.enter_context(patch("app.api.v1.public_chat.get_session_factory", return_value=factory))
            stack.enter_context(patch("app.api.v1.public_chat.get_redis", return_value=redis))
            stack.enter_context(patch("app.services.auth.service.get_session_factory", return_value=factory))
            stack.enter_context(patch("app.services.auth.service.get_redis", return_value=redis))
            stack.enter_context(patch("app.services.auth.jwt.get_redis", return_value=redis))
            stack.enter_context(patch("app.services.tenant.provisioning.get_session_factory", return_value=factory))
            stack.enter_context(patch("app.services.auth.session_manager.get_session_manager", return_value=manager))
            stack.enter_context(patch("app.services.tenant.provisioning.get_redis", return_value=redis))
            stack.enter_context(patch("app.services.tenant.provisioning.get_qdrant", return_value=qdrant))
            stack.enter_context(patch("app.services.tenant.provisioning.get_minio", return_value=minio))
            stack.enter_context(patch("app.api.v1.kb.get_minio", return_value=minio))
            stack.enter_context(patch("app.core.minio.get_minio", return_value=minio))
            stack.enter_context(patch("app.api.v1.kb.get_arq_pool", return_value=queue))
            stack.enter_context(patch("app.api.v1.kb.scan_document", AsyncMock()))
            stack.enter_context(patch("app.core.audit_middleware._fire_audit", AsyncMock(return_value=True)))
            async with AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="http://test") as client:
                for slug in slugs:
                    response = await client.post("/api/v1/tenants/", headers=headers, json={
                        "name": "Institution fixture", "slug": slug,
                        "region": "Fixture", "is_demo": True,
                    })
                    assert response.status_code == 201, response.text
                    payload = response.json()
                    assert payload["slug"] == slug and payload["status"] == "active"
                    tenant_id = uuid.UUID(payload["id"])
                    tenant_ids.append(tenant_id)
                    async with factory() as session:
                        table = await session.scalar(text("SELECT to_regclass(:name)"), {"name": f"tenant_{slug}.kb_documents"})
                        key = await session.scalar(select(TenantKey).where(TenantKey.tenant_id == tenant_id, TenantKey.is_active.is_(True)))
                        audits = (await session.execute(text("SELECT action FROM public.audit_logs WHERE resource_id=:id"), {"id": str(tenant_id)})).scalars().all()
                    assert table is not None and key is not None
                    assert "tenant_activate" in audits
                    assert await minio.bucket_exists(f"cri-{slug}")
                    assert (await qdrant.get_collection(f"kb_{slug}")).config.params.vectors.size == 768
                duplicate = await client.post("/api/v1/tenants/", headers=headers, json={
                    "name": "Duplicate", "slug": slugs[0], "region": "Fixture",
                })
                assert duplicate.status_code == 409
                # An empty institution is not ready for public chat.
                for tenant_id in tenant_ids:
                    premature = await client.patch(f"/api/v1/tenants/{tenant_id}/demo-publication", headers=headers,
                                                   json={"enabled": True})
                    assert premature.status_code == 409
                # Create tenant-bound accounts through the real admin endpoint.
                emails = [f"fixture{suffix}{i}@example.com" for i in (0, 1)]
                password = "Fixture-Password-42!"
                created_admin_ids = []
                for tenant_id, email in zip(tenant_ids, emails, strict=True):
                    created = await client.post("/api/v1/auth/admins", headers=headers, json={
                        "email": email, "password": password, "full_name": "Fixture admin",
                        "role": "admin_tenant", "tenant_id": str(tenant_id),
                    })
                    assert created.status_code == 201, created.text
                    assert created.json()["tenant_id"] == str(tenant_id)
                    created_admin_ids.append(created.json()["id"])
                login = await client.post("/api/v1/auth/login", json={
                    "email": emails[0], "password": password,
                })
                assert login.status_code == 200, login.text
                tenant_headers = {"Authorization": "Bearer " + login.json()["access_token"]}
                own = await client.get("/api/v1/kb/documents", headers={
                    **tenant_headers, "X-Tenant-ID": str(tenant_ids[0]),
                })
                assert own.status_code == 200 and own.json()["total"] == 0
                other = await client.get("/api/v1/kb/documents", headers={
                    **tenant_headers, "X-Tenant-ID": str(tenant_ids[1]),
                })
                assert other.status_code == 403
                other_admins = await client.get(
                    "/api/v1/auth/admins", headers=tenant_headers,
                    params={"tenant_id": str(tenant_ids[1])},
                )
                assert other_admins.status_code == 200
                assert [item["email"] for item in other_admins.json()["items"]] == [emails[0]]
                # A newly provisioned tenant has a real, empty PostgreSQL
                # schema: retrieval should not contact external services.
                from app.core.tenant import TenantContext
                empty_embedder, empty_qdrant = AsyncMock(), AsyncMock()
                with patch("app.services.rag.retrieval.get_qdrant", return_value=empty_qdrant), \
                     patch("app.services.rag.retrieval.get_embedding_service", return_value=empty_embedder):
                    empty_retrieval = RetrievalService()
                    for tenant_id, slug in zip(tenant_ids, slugs, strict=True):
                        tenant = TenantContext(tenant_id, slug, "Fixture", "active", None)
                        result = await empty_retrieval.retrieve(tenant, "Question")
                        assert result.chunks == [] and not result.is_confident
                    empty_embedder.embed_single.assert_not_awaited()
                    empty_qdrant.search.assert_not_awaited()
                if os.getenv("TEST_PROVISION_ADMIN_LIMITS") == "1":
                    await _check_account_limits(client, factory, headers, tenant_ids, created_admin_ids, suffix)
                if os.getenv("TEST_PROVISION_WITH_WORKER") == "1":
                    document_ids = []
                    for index, (tenant_id, email) in enumerate(zip(tenant_ids, emails, strict=True)):
                        login = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
                        assert login.status_code == 200
                        scoped = {"Authorization": "Bearer " + login.json()["access_token"],
                                  "X-Tenant-ID": str(tenant_id)}
                        if index == 0:
                            tenant_headers = scoped
                        upload = await client.post("/api/v1/kb/documents", headers=scoped,
                            data={"title": f"Source fixture {index}", "language": "fr"},
                            files={"file": ("source.txt", f"Synthetic source uniquely for institution {index}".encode(), "text/plain")})
                        assert upload.status_code == 202, upload.text
                        document_id = upload.json()["id"]
                        document_ids.append(document_id)
                        approved = await client.post(f"/api/v1/kb/documents/{document_id}/validate", headers=scoped,
                            json={"source_authority": "Fixture", "source_reference": "Ref", "source_version": "v1",
                                  "external_ai_authorized": True, "source_url": f"https://example.com/fixture/{index}",
                                  "reviewed_file_sha256": hashlib.sha256(f"Synthetic source uniquely for institution {index}".encode()).hexdigest()})
                        assert approved.status_code == 202, approved.text
                    from app.core.tenant import TenantContext
                    tenants = [TenantContext(tenant_ids[i], slugs[i], "Fixture", "active", None) for i in (0, 1)]
                    async def wait_for_indexing():
                        while True:
                            states = []
                            for tenant, document_id in zip(tenants, document_ids, strict=True):
                                async with tenant.db_session() as session:
                                    document = await session.get(KBDocument, uuid.UUID(document_id))
                                    states.append(document.status.value)
                                    if document.status.value == "indexed":
                                        grant = await session.get(KBDocumentAIGrant, uuid.UUID(document_id))
                                        assert grant and grant.index_version == document.active_index_version
                            if states == ["indexed", "indexed"]:
                                return
                            if "error" in states:
                                raise AssertionError("Worker rejected fixture document")
                            await asyncio.sleep(0.2)
                    await asyncio.wait_for(wait_for_indexing(), timeout=50)
                    review_url = f"/api/v1/kb/documents/{document_ids[0]}/ai-review"
                    assert (await client.get(review_url, headers=tenant_headers)).json()["search_metadata_eligible"] is True
                    embedding = AsyncMock()
                    embedding.embed_single.return_value = [0.1] * 768
                    with patch("app.services.rag.retrieval.get_qdrant", return_value=qdrant), \
                         patch("app.services.rag.retrieval.get_embedding_service", return_value=embedding):
                        retrieval = RetrievalService()
                        for i, tenant in enumerate(tenants):
                            found = await retrieval.retrieve(tenant, "question", language="fr")
                            assert [chunk.document_id for chunk in found.chunks] == [document_ids[i]]
                            assert f"institution {i}" in found.chunks[0].content
                        async with tenants[0].db_session() as session:
                            grant = await session.get(KBDocumentAIGrant, uuid.UUID(document_ids[0]))
                            original_version = grant.index_version
                            grant.index_version = original_version + 1
                        assert not (await retrieval.retrieve(tenants[0], "question", language="fr")).chunks
                        assert (await client.get(review_url, headers=tenant_headers)).json()["search_metadata_eligible"] is False
                        assert (await retrieval.retrieve(tenants[1], "question", language="fr")).chunks
                        async with tenants[0].db_session() as session:
                            grant = await session.get(KBDocumentAIGrant, uuid.UUID(document_ids[0]))
                            grant.index_version = original_version
                            grant.allow_generation = False
                        assert not (await retrieval.retrieve(tenants[0], "question", language="fr")).chunks
                        assert (await client.get(review_url, headers=tenant_headers)).json()["search_metadata_eligible"] is False
                        async with tenants[0].db_session() as session:
                            grant = await session.get(KBDocumentAIGrant, uuid.UUID(document_ids[0]))
                            grant.allow_generation = True
                            from datetime import UTC, datetime
                            grant.revoked_at = datetime.now(UTC)
                        assert not (await retrieval.retrieve(tenants[0], "question", language="fr")).chunks
                        assert (await client.get(review_url, headers=tenant_headers)).json()["search_metadata_eligible"] is False
                        async with tenants[0].db_session() as session:
                            grant = await session.get(KBDocumentAIGrant, uuid.UUID(document_ids[0]))
                            grant.revoked_at = None
                        await _check_evaluation_eligibility(tenants[0], document_ids[0])
                        await _check_public_demos(client, headers, tenant_headers, tenant_ids, slugs, retrieval)
                    await _check_real_bootstrap(tmp_path, admin_id, queue, retrieval)
    finally:
        await queue.aclose()
        await qdrant.close()
        await redis.aclose()
        await engine.dispose()


async def _check_real_bootstrap(tmp_path, admin_id, queue, retrieval):
    """Actual bootstrap against the ASGI app and disposable storage services."""
    import json
    from app.scripts import import_onssa_demo as bootstrap
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    raw = "- Collecté le : 2026-01-02\nDocument fictif pour le test.\n".encode()
    (corpus / "fixture.md").write_bytes(raw)
    (tmp_path / "manifest.json").write_text(json.dumps({"source_authority": "Fixture", "sources": [{
        "title": "Source initialisation fictive", "slug": "fixture", "category": "test", "language": "fr",
        "url": "https://example.invalid/source"}]}), encoding="utf-8")
    environment = {"DEMO_API_URL": "http://test", "DEMO_CORPUS_DIR": str(tmp_path),
                   "DEMO_ADMIN_EMAIL": f"{admin_id}@example.com", "DEMO_ADMIN_PASSWORD": "Fixture-Super-Password-42!",
                   "DEMO_TENANT_ADMIN_EMAIL": f"tenant-{admin_id}@example.com",
                   "DEMO_TENANT_ADMIN_PASSWORD": "Fixture-Tenant-Password-42!", "DEMO_IMPORT_ONSSA_CORPUS": "true",
                   "DEMO_AUTHORIZE_EXTERNAL_AI": "true"}
    original_client = AsyncClient
    def fixture_client(**kwargs):
        return original_client(transport=ASGITransport(app=app, client=("127.0.0.1", 1234)), **kwargs)
    with patch.dict(os.environ, environment), patch.object(bootstrap.httpx, "AsyncClient", fixture_client):
        assert await bootstrap.main() == 0
        queued_once = await queue.queued_jobs()
        assert len(queued_once) == 1
        assert await bootstrap.main() == 0
        queued_twice = await queue.queued_jobs()
        assert len(queued_twice) == 1
        assert queued_twice[0].job_id == queued_once[0].job_id
    async with original_client(transport=ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="http://test") as public:
        assert (await public.post("/api/v1/public/onssa/session")).status_code == 404
    from app.core.tenant import TenantResolver
    tenant = await TenantResolver.from_slug("onssa")
    async with tenant.db_session() as session:
        docs = (await session.execute(select(KBDocument))).scalars().all()
        assert len(docs) == 1 and docs[0].status.value == "pending"
        grant = await session.get(KBDocumentAIGrant, docs[0].id)
        assert grant and grant.file_sha256 == hashlib.sha256(raw).hexdigest()
        assert grant.allow_embedding and grant.allow_generation
        document_id = docs[0].id
    if os.getenv("TEST_FIXTURE_BOOTSTRAP") == "1":
        await queue.set("fixture:bootstrap-ready", "1", ex=90)
        async def wait_until_indexed():
            while True:
                async with tenant.db_session() as session:
                    document = await session.get(KBDocument, document_id)
                    grant = await session.get(KBDocumentAIGrant, document_id)
                    if document.status.value == "indexed":
                        assert document.chunk_count > 0
                        assert grant.index_version == document.active_index_version
                        return
                    if document.status.value == "error":
                        raise AssertionError("Bootstrap fixture indexing failed")
                await asyncio.sleep(0.2)
        await asyncio.wait_for(wait_until_indexed(), timeout=60)
        found = await retrieval.retrieve(tenant, "Question fictive", language="fr")
        assert [chunk.document_id for chunk in found.chunks] == [str(document_id)]
        assert "Document fictif" in found.chunks[0].content


async def _check_evaluation_eligibility(tenant, document_id):
    """Evaluation must use the same published-corpus rules as retrieval."""
    from app.models.enums import KBDocumentStatus
    from app.services.rag.evaluation_documents import eligible_documents_query
    doc_id = uuid.UUID(document_id)
    async with tenant.db_session() as session:
        source = await session.get(KBDocument, doc_id)
        assert source and source.active_index_version is not None
        original_reference = source.source_reference
        original_status = source.status
        original_version = source.active_index_version
        async def eligible():
            await session.flush()
            return set((await session.execute(eligible_documents_query({doc_id}))).scalars())
        assert doc_id in await eligible()
        source.source_reference = " "
        assert doc_id not in await eligible()
        source.source_reference = original_reference
        source.status = KBDocumentStatus.pending
        assert doc_id in await eligible()  # A published old version remains searchable.
        source.active_index_version = None
        assert doc_id not in await eligible()
        source.active_index_version = original_version
        source.status = original_status


async def _check_public_demos(client, headers, tenant_headers, tenant_ids, slugs, retrieval):
    # Publish explicitly; a fresh institution is not public by default.
    assert (await client.post(f"/api/v1/public/{slugs[0]}/session")).status_code == 404
    denied = await client.patch(f"/api/v1/tenants/{tenant_ids[0]}/demo-publication", headers=tenant_headers,
                                json={"enabled": True})
    assert denied.status_code == 403
    for tenant_id in tenant_ids:
        enabled = await client.patch(f"/api/v1/tenants/{tenant_id}/demo-publication", headers=headers,
            json={"enabled": True})
        assert enabled.status_code == 200
    from app.schemas.ai import GeminiResponse
    from app.services.ai.language import LanguageDetectionService
    from app.services.guardrails.input_guard import InputGuardService
    from app.services.guardrails.output_guard import OutputGuardService
    from app.services.orchestrator import graph as graph_module
    from app.services.orchestrator.faq_agent import FAQAgent
    from app.services.orchestrator.feedback_collector import FeedbackCollector
    from app.services.orchestrator.intent import IntentDetector
    from app.services.orchestrator.response_validator import ResponseValidator
    from app.services.rag.generation import GenerationService

    provider = AsyncMock()
    provider.classify_intent.return_value = "faq"
    provider.generate_simple.return_value = "fr"
    generation_started = asyncio.Event()
    finish_generation = asyncio.Event()
    load_started = asyncio.Event()
    finish_load = asyncio.Event()
    concurrent_load_calls = 0
    async def fake_generate(request, tenant):
        nonlocal concurrent_load_calls
        if "classificateur de pertinence" in (request.system_instruction or ""):
            return GeminiResponse(text="oui", input_tokens=1, output_tokens=1,
                                  total_tokens=2, model="fixture", latency_ms=1)
        index = slugs.index(tenant.slug)
        assert f"institution {index}" in request.contents
        assert f"institution {1 - index}" not in request.contents
        if "PAUSE_TEST" in request.contents:
            generation_started.set()
            await asyncio.wait_for(finish_generation.wait(), timeout=10)
        if "PAUSE_LOAD" in request.contents:
            concurrent_load_calls += 1
            if concurrent_load_calls == 5:
                load_started.set()
            await asyncio.wait_for(finish_load.wait(), timeout=20)
        return GeminiResponse(text=f"Réponse fixture {index}", input_tokens=1,
                              output_tokens=1, total_tokens=2, model="fixture", latency_ms=1)
    provider.generate.side_effect = fake_generate
    with patch("app.services.rag.generation.get_retrieval_service", return_value=retrieval), \
         patch("app.services.rag.generation.get_gemini_service", return_value=provider), \
         patch("app.services.rag.generation.get_language_service", return_value=AsyncMock()):
        generation = GenerationService()
    guard = InputGuardService(local_only=True)
    guard._gemini = provider
    detector = IntentDetector(provider, LanguageDetectionService(), guard)
    faq = FAQAgent(retrieval, generation)
    validator = ResponseValidator(OutputGuardService())
    sender = AsyncMock()
    feedback = FeedbackCollector(sender)
    unused_agent = MagicMock()
    unused_agent.handle = AsyncMock(side_effect=AssertionError("Unexpected route"))
    with ExitStack() as stack:
        stack.enter_context(patch("app.services.orchestrator.graph.get_intent_detector", return_value=detector))
        stack.enter_context(patch("app.services.orchestrator.graph.get_faq_agent", return_value=faq))
        stack.enter_context(patch("app.services.orchestrator.graph.get_response_validator", return_value=validator))
        stack.enter_context(patch("app.services.orchestrator.graph.get_feedback_collector", return_value=feedback))
        for getter in ("get_incentives_agent", "get_internal_agent", "get_escalation_handler", "get_tracking_agent"):
            stack.enter_context(patch(f"app.services.orchestrator.graph.{getter}", return_value=unused_agent))
        graph = graph_module.build_conversation_graph()
        stack.enter_context(patch("app.services.orchestrator.graph.get_conversation_graph", return_value=graph))
        stack.enter_context(patch("app.services.ai.gemini.get_gemini_service", return_value=provider))
        async with AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="https://test") as public:
            session_tokens = []
            for i, slug in enumerate(slugs):
                session = await public.post(f"/api/v1/public/{slug}/session")
                assert session.status_code == 200
                session_tokens.append(session.cookies["demo_chat_session"])
                reply = await public.post(f"/api/v1/public/{slug}/messages", json={"message": "Quelle est la source ?", "language": "fr"})
                assert reply.status_code == 200, reply.text
                assert reply.json()["answer"] == f"Réponse fixture {i}"
                assert "source_content_hashes" not in reply.json()
                assert [source["title"] for source in reply.json()["sources"]] == [f"Source fixture {i}"]
                assert [source["url"] for source in reply.json()["sources"]] == [f"https://example.com/fixture/{i}"]
            from app.core.tenant import TenantContext
            context = TenantContext(tenant_ids[0], slugs[0], "Fixture", "active", None)
            # A source title can accidentally contain contact information. It
            # must not be exposed in public citations or recorded as such.
            async with context.db_session() as session:
                source = await session.scalar(select(KBDocument).where(KBDocument.title == "Source fixture 0"))
                source.title = "Source fixture 0 private@example.com"
                original_version = source.source_version
                original_authority = source.source_authority
                source.source_version = "Version de synthèse private@example.com"
                source.source_authority = "Institution 0612345678"
            private_title = await public.post(f"/api/v1/public/{slugs[0]}/messages",
                json={"message": "Quelle est la source ?", "language": "fr"})
            assert private_title.status_code == 200
            assert private_title.json()["answer"] == "Réponse fixture 0"
            assert private_title.json()["sources"]
            assert "private@example.com" not in str(private_title.json()["sources"])
            public_source = private_title.json()["sources"][0]
            assert "Version de synthèse" in public_source["version"]
            assert "Institution" in public_source["authority"]
            assert "0612345678" not in str(public_source)
            assert "document_id" not in public_source
            async with context.db_session() as session:
                source = await session.scalar(select(KBDocument).where(KBDocument.title == "Source fixture 0 private@example.com"))
                source.title = "Source fixture 0"
                source.source_version = original_version
                source.source_authority = original_authority
            async with context.db_session() as session:
                source = await session.scalar(select(KBDocument).where(KBDocument.title == "Source fixture 0"))
                original_url = source.source_url
                source.source_url = "https://example.com/fixture/0?token=synthetic-secret"
            private_url = await public.post(f"/api/v1/public/{slugs[0]}/messages",
                json={"message": "Quelle est la source ?", "language": "fr"})
            assert private_url.status_code == 200
            assert private_url.json()["answer"] == "Réponse fixture 0"
            assert private_url.json()["sources"][0]["url"] is None
            assert "synthetic-secret" not in str(private_url.json())
            async with context.db_session() as session:
                source = await session.scalar(select(KBDocument).where(KBDocument.title == "Source fixture 0"))
                source.source_url = original_url
            # Creating B's session must not overwrite A's path-scoped cookie.
            again = await public.post(f"/api/v1/public/{slugs[0]}/messages", json={"message": "Quelle est la source ?", "language": "fr"})
            assert again.status_code == 200 and again.json()["answer"] == "Réponse fixture 0"
            # An explicitly transplanted session from A cannot access B even
            # though both institutions are enabled and use the same origin.
            calls = provider.generate.await_count
            foreign = await public.post(f"/api/v1/public/{slugs[1]}/messages",
                headers={"Cookie": f"demo_chat_session={session_tokens[0]}"},
                json={"message": "Quelle est la source ?", "language": "fr"})
            assert foreign.status_code == 401
            assert provider.generate.await_count == calls
            # Five distinct sessions can occupy this API process. A sixth is
            # rejected promptly without entering the provider. No real AI call.
            import time
            load_tokens = []
            for index in (0, 0, 0, 1, 1, 0):
                session = await public.post(f"/api/v1/public/{slugs[index]}/session")
                assert session.status_code == 200
                load_tokens.append((index, session.cookies["demo_chat_session"]))
            async def load_turn(index, token):
                start = time.monotonic()
                response = await public.post(f"/api/v1/public/{slugs[index]}/messages",
                    headers={"Cookie": f"demo_chat_session={token}"},
                    json={"message": "Quelle est la source ? PAUSE_LOAD", "language": "fr"})
                return response, time.monotonic() - start
            running = [asyncio.create_task(load_turn(*item)) for item in load_tokens[:5]]
            try:
                await asyncio.wait_for(load_started.wait(), timeout=15)
                rejected, reject_seconds = await asyncio.wait_for(load_turn(*load_tokens[5]), timeout=5)
                assert rejected.status_code == 503
                assert concurrent_load_calls == 5
            finally:
                finish_load.set()
            results = await asyncio.wait_for(asyncio.gather(*running), timeout=20)
            assert all(response.status_code == 200 for response, _ in results)
            for (response, _), (index, _) in zip(results, load_tokens[:5], strict=True):
                assert response.json()["answer"] == f"Réponse fixture {index}"
                assert response.json()["sources"][0]["title"] == f"Source fixture {index}"
            print("CAPACITY_FIXTURE five_completed=5 sixth_status=503 "
                  f"rejected_seconds={reject_seconds:.3f} max_seconds={max(t for _, t in results):.3f}")
            # Repeat five concurrent turns in bounded waves using the same
            # isolated sessions. This can reveal connection leaks across turns.
            import statistics
            wave_seconds = []
            for _ in range(6):
                wave = await asyncio.wait_for(
                    asyncio.gather(*(load_turn(*item) for item in load_tokens[:5])), timeout=20
                )
                for (response, duration), (index, _) in zip(wave, load_tokens[:5], strict=True):
                    assert response.status_code == 200, response.text
                    assert response.json()["answer"] == f"Réponse fixture {index}"
                    assert response.json()["sources"][0]["title"] == f"Source fixture {index}"
                    wave_seconds.append(duration)
            ordered = sorted(wave_seconds)
            print("CAPACITY_REPEAT completed=30 errors=0 "
                  f"median_seconds={statistics.median(ordered):.3f} "
                  f"p95_seconds={ordered[28]:.3f}")
            # Disable A while a response is being generated. The provider has
            # already received the synthetic request, but its result must not
            # be published after the disabling update commits.
            from sqlalchemy import func

            from app.api.v1.public_chat import _public_delivery_guard
            from app.models.conversation import Message
            from app.models.enums import MessageDirection
            # A configuration update cannot commit while a response is in its
            # final guarded publication section; release both before testing
            # the inverse order (disable while generation is in progress).
            async with _public_delivery_guard(context):
                update = asyncio.create_task(client.patch(f"/api/v1/tenants/{tenant_ids[0]}/demo-publication", headers=headers,
                    json={"enabled": False}))
                await asyncio.sleep(0.2)
                assert not update.done()
            assert (await asyncio.wait_for(update, timeout=10)).status_code == 200
            assert (await client.patch(f"/api/v1/tenants/{tenant_ids[0]}/demo-publication", headers=headers,
                json={"enabled": True})).status_code == 200
            # A source that becomes ineligible while the provider is running
            # must not support a delivered answer or appear as a citation.
            from app.models.enums import KBDocumentStatus
            source_turn = asyncio.create_task(public.post(f"/api/v1/public/{slugs[0]}/messages",
                json={"message": "Quelle est la source ? PAUSE_TEST", "language": "fr"}))
            try:
                await asyncio.wait_for(generation_started.wait(), timeout=10)
                async with context.db_session() as session:
                    source = await session.scalar(select(KBDocument).where(KBDocument.title == "Source fixture 0"))
                    assert source is not None
                    source.status = KBDocumentStatus.expired
            finally:
                finish_generation.set()
            stale = await asyncio.wait_for(source_turn, timeout=10)
            assert stale.status_code == 200
            assert stale.json()["answer"] != "Réponse fixture 0"
            assert stale.json()["sources"] == []
            async with context.db_session() as session:
                source = await session.scalar(select(KBDocument).where(KBDocument.title == "Source fixture 0"))
                source.status = KBDocumentStatus.indexed
            generation_started.clear()
            finish_generation.clear()
            metadata_turn = asyncio.create_task(public.post(f"/api/v1/public/{slugs[0]}/messages",
                json={"message": "Quelle est la source ? PAUSE_TEST", "language": "fr"}))
            try:
                await asyncio.wait_for(generation_started.wait(), timeout=10)
                async with context.db_session() as session:
                    source = await session.scalar(select(KBDocument).where(KBDocument.title == "Source fixture 0"))
                    old_url = source.source_url
                    source.source_url = "https://example.com/updated-source"
            finally:
                finish_generation.set()
            changed = await asyncio.wait_for(metadata_turn, timeout=10)
            assert changed.status_code == 200
            assert changed.json()["answer"] != "Réponse fixture 0"
            assert changed.json()["sources"] == []
            async with context.db_session() as session:
                source = await session.scalar(select(KBDocument).where(KBDocument.title == "Source fixture 0"))
                source.source_url = old_url
            # The provider is paused after reading the original passage. A
            # concurrent same-version text update must invalidate delivery.
            from app.models.kb import KBChunk
            generation_started.clear()
            finish_generation.clear()
            content_turn = asyncio.create_task(public.post(f"/api/v1/public/{slugs[0]}/messages",
                json={"message": "Quelle est la source ? PAUSE_TEST", "language": "fr"}))
            try:
                await asyncio.wait_for(generation_started.wait(), timeout=10)
                async with context.db_session() as session:
                    chunk = await session.scalar(select(KBChunk).join(KBDocument).where(KBDocument.title == "Source fixture 0"))
                    original_content = chunk.content
                    chunk.content = "Contenu fictif modifié pendant la génération."
            finally:
                finish_generation.set()
            changed_content = await asyncio.wait_for(content_turn, timeout=10)
            assert changed_content.status_code == 200
            assert changed_content.json()["answer"] != "Réponse fixture 0"
            assert changed_content.json()["sources"] == []
            async with context.db_session() as session:
                chunk = await session.scalar(select(KBChunk).join(KBDocument).where(KBDocument.title == "Source fixture 0"))
                chunk.content = original_content
            # A concurrent metadata update cannot commit after the final
            # source check but before the delivery decision is complete.
            from app.api.v1.public_chat import _public_source_guard
            found = await retrieval.retrieve(context, "question", language="fr")
            guarded_result = {"chunk_ids": [chunk.chunk_id for chunk in found.chunks],
                              "sources": GenerationService._build_sources(found.chunks),
                              "source_content_hashes": {chunk.chunk_id: hashlib.sha256(chunk.content.encode()).hexdigest() for chunk in found.chunks}}
            from app.services.rag.delivery_guard import source_delivery_guard
            async with source_delivery_guard(context, guarded_result) as valid:
                assert valid
            altered_page = {**guarded_result, "sources": [{**guarded_result["sources"][0], "page_numbers": [999]}]}
            async with source_delivery_guard(context, altered_page) as valid:
                assert not valid
            altered_section = {**guarded_result, "sources": [{**guarded_result["sources"][0], "section_path": ["Inventée"]}]}
            async with source_delivery_guard(context, altered_section) as valid:
                assert not valid
            duplicate_source = {**guarded_result, "sources": guarded_result["sources"] * 2}
            async with source_delivery_guard(context, duplicate_source) as valid:
                assert not valid
            duplicate_chunk = {**guarded_result, "chunk_ids": guarded_result["chunk_ids"] * 2}
            async with source_delivery_guard(context, duplicate_chunk) as valid:
                assert not valid
            # A single answer may cite two documents and several passages from
            # the second. An omitted citation or misleading combined page or
            # section must fail even though all passages individually exist.
            from datetime import datetime, timezone
            from app.schemas.rag import RetrievedChunk
            second_id, point_a, point_b = uuid.uuid4(), str(uuid.uuid4()), str(uuid.uuid4())
            now = datetime.now(timezone.utc)
            async with context.db_session() as session:
                session.add(KBDocument(id=second_id, title="Seconde source fictive", status=KBDocumentStatus.indexed,
                    language="fr", source_authority="Fixture", source_reference="Ref 2", source_version="v1",
                    source_url="https://example.com/second", validated_at=now, validated_by=uuid.uuid4(), active_index_version=1))
                await session.flush()
                session.add(KBDocumentAIGrant(document_id=second_id, file_sha256="a" * 64, provider="gemini",
                    allow_embedding=True, allow_generation=True, reviewed_by=uuid.uuid4(), reviewed_at=now, index_version=1))
                for index, point, page in ((0, point_a, 2), (1, point_b, 3)):
                    session.add(KBChunk(document_id=second_id, index_version=1, chunk_index=index,
                        content=f"passage fictif {index}", qdrant_point_id=point,
                        metadata_={"page_numbers": [page], "section_path": ["Titre", f"Partie {index}"]}))
            meta = {"title": "Seconde source fictive", "source_authority": "Fixture", "source_reference": "Ref 2",
                    "source_version": "v1", "source_url": "https://example.com/second", "language": "fr"}
            extra = [RetrievedChunk(chunk_id=point, document_id=str(second_id), content=f"passage fictif {index}", score=0.8,
                                    metadata={**meta, "page_numbers": [page], "section_path": ["Titre", f"Partie {index}"]})
                     for index, point, page in ((0, point_a, 2), (1, point_b, 3))]
            combined_chunks = found.chunks + extra
            combined = {"chunk_ids": [chunk.chunk_id for chunk in combined_chunks],
                        "sources": GenerationService._build_sources(combined_chunks),
                        "source_content_hashes": {chunk.chunk_id: hashlib.sha256(chunk.content.encode()).hexdigest() for chunk in combined_chunks}}
            assert combined["sources"][1]["page_numbers"] == [2, 3]
            assert combined["sources"][1]["section_path"] == ["Titre"]
            async with source_delivery_guard(context, combined) as valid:
                assert valid
            async with source_delivery_guard(context, {**combined, "sources": combined["sources"][:1]}) as valid:
                assert not valid
            forged = [combined["sources"][0], {**combined["sources"][1], "page_numbers": [2]}]
            async with source_delivery_guard(context, {**combined, "sources": forged}) as valid:
                assert not valid
            async with context.db_session() as session:
                changed_chunk = await session.scalar(select(KBChunk).where(KBChunk.qdrant_point_id == point_a))
                changed_chunk.content = "contenu modifié sans changer la version"
            async with source_delivery_guard(context, combined) as valid:
                assert not valid
            # The supervised-learning proposal uses the same authorization
            # lock: revocation must wait for the in-flight provider call and
            # any later proposal must refuse the now-revoked source.
            from types import SimpleNamespace
            from app.core.exceptions import ValidationError
            from app.models.feedback import UnansweredQuestion
            from app.models.enums import UnansweredStatus
            from app.services.learning.service import SupervisedLearningService
            from app.services.rag.ai_authorization import revoke_document_ai_grant
            question_id = uuid.uuid4()
            async with context.db_session() as session:
                session.add(UnansweredQuestion(id=question_id, question="Question fictive", language="fr",
                                               status=UnansweredStatus.pending))
            proposal_started, proposal_release = asyncio.Event(), asyncio.Event()
            async def make_proposal(**_kwargs):
                proposal_started.set()
                await asyncio.wait_for(proposal_release.wait(), timeout=10)
                return "Proposition fictive"
            fake_gemini = SimpleNamespace(generate_simple=AsyncMock(side_effect=make_proposal))
            fake_retrieval = SimpleNamespace(retrieve=AsyncMock(return_value=SimpleNamespace(chunks=found.chunks)))
            learning = SupervisedLearningService(MagicMock(), fake_gemini, fake_retrieval, MagicMock(),
                                                  SimpleNamespace(log_action=AsyncMock()))
            proposal_task = asyncio.create_task(learning.generate_ai_proposal(context, question_id))
            try:
                await asyncio.wait_for(proposal_started.wait(), timeout=10)
                revoke_proposal = asyncio.create_task(revoke_document_ai_grant(context, uuid.UUID(found.chunks[0].document_id), uuid.uuid4()))
                await asyncio.sleep(0.2)
                assert not revoke_proposal.done()
            finally:
                proposal_release.set()
            assert (await asyncio.wait_for(proposal_task, timeout=10)).proposed_answer == "Proposition fictive"
            assert await asyncio.wait_for(revoke_proposal, timeout=10)
            with pytest.raises(ValidationError):
                await learning.generate_ai_proposal(context, question_id)
            assert fake_gemini.generate_simple.await_count == 1
            async with context.db_session() as session:
                grant = await session.get(KBDocumentAIGrant, uuid.UUID(found.chunks[0].document_id))
                doc = await session.get(KBDocument, uuid.UUID(found.chunks[0].document_id))
                grant.revoked_at = None
                grant.index_version = doc.active_index_version
            async def change_metadata():
                async with context.db_session() as session:
                    row = await session.scalar(select(KBDocument).where(KBDocument.title == "Source fixture 0"))
                    row.source_url = "https://example.com/locked-update"
            async with _public_delivery_guard(context) as (_, delivery_session):
                async with _public_source_guard(context, guarded_result, delivery_session) as valid:
                    assert valid
                    update_source = asyncio.create_task(change_metadata())
                    await asyncio.sleep(0.2)
                    assert not update_source.done()
                assert not update_source.done()  # Lock lasts until delivery transaction exits.
            await asyncio.wait_for(update_source, timeout=10)
            async with context.db_session() as session:
                row = await session.scalar(select(KBDocument).where(KBDocument.title == "Source fixture 0"))
                row.source_url = old_url
            # A revocation either precedes the delivery check or waits for
            # an already-started delivery; never allow a stale citation after it.
            from app.services.rag.ai_authorization import revoke_document_ai_grant
            source_id = uuid.UUID(found.chunks[0].document_id)
            async with source_delivery_guard(context, guarded_result) as valid:
                assert valid
                revoke = asyncio.create_task(revoke_document_ai_grant(context, source_id, uuid.uuid4()))
                await asyncio.sleep(0.2)
                assert not revoke.done()
            assert await asyncio.wait_for(revoke, timeout=10)
            async with source_delivery_guard(context, guarded_result) as valid:
                assert not valid
            async with context.db_session() as session:
                grant = await session.get(KBDocumentAIGrant, source_id)
                doc = await session.get(KBDocument, source_id)
                grant.revoked_at = None
                grant.index_version = doc.active_index_version
            generation_started.clear()
            finish_generation.clear()
            async with context.db_session() as session:
                outbound_before = await session.scalar(select(func.count()).select_from(Message).where(Message.direction == MessageDirection.outbound))
            pending = asyncio.create_task(public.post(f"/api/v1/public/{slugs[0]}/messages",
                json={"message": "Quelle est la source ? PAUSE_TEST", "language": "fr"}))
            try:
                await asyncio.wait_for(generation_started.wait(), timeout=10)
                disabled = await client.patch(f"/api/v1/tenants/{tenant_ids[0]}/demo-publication", headers=headers,
                    json={"enabled": False})
                assert disabled.status_code == 200
            finally:
                finish_generation.set()
            inflight = await asyncio.wait_for(pending, timeout=10)
            assert inflight.status_code == 404
            async with context.db_session() as session:
                outbound_after = await session.scalar(select(func.count()).select_from(Message).where(Message.direction == MessageDirection.outbound))
            assert outbound_after == outbound_before
            calls = provider.generate.await_count
            assert (await public.post(f"/api/v1/public/{slugs[0]}/session")).status_code == 404
            assert (await public.post(f"/api/v1/public/{slugs[0]}/messages",
                json={"message": "Quelle est la source ?", "language": "fr"})).status_code == 404
            assert provider.generate.await_count == calls
            unaffected = await public.post(f"/api/v1/public/{slugs[1]}/messages",
                json={"message": "Quelle est la source ?", "language": "fr"})
            assert unaffected.status_code == 200 and unaffected.json()["answer"] == "Réponse fixture 1"
    sender.send_buttons.assert_not_awaited()
    unused_agent.handle.assert_not_awaited()


async def _check_account_limits(client, factory, headers, tenant_ids, created_admin_ids, suffix):
    limited, larger = tenant_ids
    response = await client.patch(f"/api/v1/tenants/{limited}", headers=headers, json={"max_admins": 2})
    assert response.status_code == 200
    def payload(email):
        return {"email": email, "password": "Fixture-Password-42!", "full_name": "Fixture",
                "role": "viewer", "tenant_id": str(limited)}
    with patch("app.api.v1.admins.AuthService.hash_password", return_value="fixture-hash"):
        results = await asyncio.gather(*[
            client.post("/api/v1/auth/admins", headers=headers, json=payload(f"race{suffix}{i}@example.com"))
            for i in (0, 1)
        ])
        assert sorted(result.status_code for result in results) == [201, 422]
        too_low = await client.patch(f"/api/v1/tenants/{limited}", headers=headers, json={"max_admins": 1})
        assert too_low.status_code == 422
        null_limit = await client.patch(f"/api/v1/tenants/{limited}", headers=headers, json={"max_admins": None})
        assert null_limit.status_code == 422
        first_id = next(result.json()["id"] for result in results if result.status_code == 201)
        assert (await client.patch(f"/api/v1/auth/admins/{first_id}", headers=headers, json={"is_active": False})).status_code == 200
        replacement = await client.post("/api/v1/auth/admins", headers=headers,
                                        json=payload(f"replacement{suffix}@example.com"))
        assert replacement.status_code == 201
        assert (await client.patch(f"/api/v1/auth/admins/{first_id}", headers=headers, json={"is_active": True})).status_code == 422
        assert (await client.patch(f"/api/v1/auth/admins/{created_admin_ids[1]}", headers=headers,
                                   json={"tenant_id": str(limited)})).status_code == 422
        assert (await client.patch(f"/api/v1/auth/admins/{created_admin_ids[0]}", headers=headers,
                                   json={"full_name": "Updated fixture"})).status_code == 200
        # A configured limit above ten must be respected as well.
        assert (await client.patch(f"/api/v1/tenants/{larger}", headers=headers, json={"max_admins": 11})).status_code == 200
        async with factory() as session:
            session.add_all([Admin(id=uuid.uuid4(), email=f"seed{suffix}{i}@example.com", password_hash="fixture",
                                   full_name="Fixture", role=AdminRole.viewer, tenant_id=larger, is_active=True)
                             for i in range(9)])
            await session.commit()
        extra = payload(f"eleventh{suffix}@example.com")
        extra["tenant_id"] = str(larger)
        assert (await client.post("/api/v1/auth/admins", headers=headers, json=extra)).status_code == 201
