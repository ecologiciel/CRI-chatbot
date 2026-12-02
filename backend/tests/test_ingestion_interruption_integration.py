"""Simulated cancellation after persistent writes, using disposable storage."""

import asyncio
import os
import signal
import sys
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from qdrant_client import AsyncQdrantClient, models
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.tenant import TenantContext
from app.models.enums import KBDocumentStatus, TenantStatus
from app.models.kb import KBChunk, KBDocument
from app.models.tenant import Tenant
from app.schemas.rag import ChunkResult
from app.services.rag.ingestion import IngestionService
from app.services.rag.retrieval import RetrievalService


@pytest.mark.asyncio
async def test_cancelled_candidate_remains_unpublished_and_retry_works():
    dsn = os.getenv("RAG_PIPELINE_TEST_DSN")
    if not dsn:
        pytest.skip("requires disposable PostgreSQL")
    engine = create_async_engine(dsn)
    # The URL, when supplied, must designate a disposable isolated service.
    qdrant_url = os.getenv("RAG_PIPELINE_TEST_QDRANT_URL")
    assert qdrant_url in (None, "http://fixture-qdrant:6333")
    qdrant = AsyncQdrantClient(url=qdrant_url) if qdrant_url else AsyncQdrantClient(":memory:")
    tenant = TenantContext(id=uuid.uuid4(), slug="onssa", name="Fixture", status="active", whatsapp_config=None)
    doc_id = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            assert (await conn.execute(text("SELECT current_database()"))).scalar_one() == "rag_pipeline_test"
            assert (await conn.execute(text("SELECT to_regnamespace('tenant_onssa') IS NULL"))).scalar_one()
            await conn.execute(text("CREATE SCHEMA tenant_onssa"))
            await conn.run_sync(lambda c: Tenant.__table__.create(c, checkfirst=True))
            await conn.execute(Tenant.__table__.insert().values(id=tenant.id, name=tenant.name, slug=tenant.slug,
                                                               region="Fixture", status=TenantStatus.active))
            await conn.execute(text("SET search_path TO tenant_onssa, public"))
            await conn.run_sync(lambda c: KBDocument.__table__.create(c, checkfirst=True))
            await conn.run_sync(lambda c: KBChunk.__table__.create(c, checkfirst=True))
        factory = async_sessionmaker(engine, expire_on_commit=False)
        embedder = AsyncMock()
        embedder.embed_batch.return_value = [[0.1] * 768]
        embedder.embed_single.return_value = [0.1] * 768
        with (patch("app.core.tenant.get_session_factory", return_value=factory),
              patch("app.core.tenant_lifecycle.get_session_factory", return_value=factory),
              patch("app.services.rag.ingestion.get_qdrant", return_value=qdrant),
              patch("app.services.rag.ingestion.get_embedding_service", return_value=embedder),
              patch("app.services.rag.ingestion.get_gemini_service", return_value=AsyncMock()),
              patch("app.services.rag.retrieval.get_qdrant", return_value=qdrant),
              patch("app.services.rag.retrieval.get_embedding_service", return_value=embedder)):
            async with tenant.db_session() as session:
                session.add(KBDocument(id=doc_id, title="Guide", language="fr", status=KBDocumentStatus.pending,
                                       source_authority="Fixture", source_reference="Guide", source_version="v1",
                                       validated_at=datetime.now(UTC), validated_by=uuid.uuid4()))
            await qdrant.create_collection("kb_onssa", vectors_config=models.VectorParams(size=768, distance=models.Distance.COSINE))
            service = IngestionService()
            service._enrich_metadata = AsyncMock(return_value=[{}])
            await service.ingest_document(tenant, doc_id, "Version initiale du guide.", "Guide")
            other_id = uuid.uuid4()
            other_point = str(uuid.uuid4())
            await qdrant.upsert("kb_onssa", points=[models.PointStruct(
                id=other_point, vector=[0.1] * 768,
                payload={"document_id": str(other_id), "index_version": 2},
            )])
            for phase in ("vector", "database"):
                before = (await RetrievalService().retrieve(tenant, "guide")).chunks[0].content
                original = qdrant.upsert if phase == "vector" else service._save_chunks_db

                async def interrupted(*args, **kwargs):
                    await original(*args, **kwargs)
                    raise asyncio.CancelledError()

                target = qdrant if phase == "vector" else service
                method = "upsert" if phase == "vector" else "_save_chunks_db"
                with ExitStack() as stack:
                    stack.enter_context(patch.object(target, method, side_effect=interrupted))
                    if phase == "vector":
                        # An interrupted attempt with more chunks than its retry
                        # can leave vector IDs with no corresponding DB row.
                        chunks = [ChunkResult(content=f"Partie {i}", chunk_index=i, token_count=2,
                                              start_char=0, end_char=8) for i in range(2)]
                        stack.enter_context(patch.object(service._chunker, "chunk_text", return_value=chunks))
                        stack.enter_context(patch.object(embedder, "embed_batch", AsyncMock(return_value=[[0.1] * 768] * 2)))
                    with pytest.raises(asyncio.CancelledError):
                        await service.reindex_document(tenant, doc_id, f"Version interrompue {phase}.", "Guide")
                still_published = await RetrievalService().retrieve(tenant, "guide")
                assert len(still_published.chunks) == 1
                assert still_published.chunks[0].content == before
                await service.reindex_document(tenant, doc_id, f"Version reprise {phase}.", "Guide")
                result = await RetrievalService().retrieve(tenant, "guide")
                assert len(result.chunks) == 1
                assert result.chunks[0].content == f"Version reprise {phase}."
                if phase == "vector":
                    points, _ = await qdrant.scroll("kb_onssa", limit=100, scroll_filter=models.Filter(
                        must=[models.FieldCondition(key="document_id", match=models.MatchValue(value=str(doc_id)))]
                    ))
                    async with tenant.db_session() as session:
                        db_ids = {str(value) for value in (await session.execute(
                            select(KBChunk.qdrant_point_id).where(KBChunk.document_id == doc_id)
                        )).scalars().all() if value}
                    orphan_ids = {str(point.id) for point in points} - db_ids
                    assert orphan_ids == set()
                    assert len(await qdrant.retrieve("kb_onssa", ids=[other_point])) == 1
                async with tenant.db_session() as session:
                    document = (await session.execute(select(KBDocument).where(KBDocument.id == doc_id))).scalar_one()
                    active_rows = (await session.execute(select(KBChunk).where(
                        KBChunk.document_id == doc_id, KBChunk.index_version == document.active_index_version
                    ))).scalars().all()
                    assert len(active_rows) == 1
            with patch.object(qdrant, "delete", side_effect=RuntimeError("fixture cleanup failure")):
                await service.reindex_document(tenant, doc_id, "Version malgré une panne de nettoyage.", "Guide")
            result = await RetrievalService().retrieve(tenant, "guide")
            assert result.chunks[0].content == "Version malgré une panne de nettoyage."
            for interrupt_after_delete in (False, True):
                content = f"Version publiée avant interruption {interrupt_after_delete}."
                original_delete = qdrant.delete

                async def interrupted_delete(*args, **kwargs):
                    if interrupt_after_delete:
                        await original_delete(*args, **kwargs)
                    raise asyncio.CancelledError()

                with patch.object(qdrant, "delete", side_effect=interrupted_delete):
                    with pytest.raises(asyncio.CancelledError):
                        await service.reindex_document(tenant, doc_id, content, "Guide")
                visible = await RetrievalService().retrieve(tenant, "guide")
                assert len(visible.chunks) == 1 and visible.chunks[0].content == content
                await service.reindex_document(tenant, doc_id, content, "Guide")
                retried = await RetrievalService().retrieve(tenant, "guide")
                assert len(retried.chunks) == 1 and retried.chunks[0].content == content
            if qdrant_url:
                # A separate process performs a real SIGKILL immediately after
                # Qdrant confirms the deletion. Both stores outlive the process.
                env = {**os.environ, "FIXTURE_TENANT_ID": str(tenant.id), "FIXTURE_DOCUMENT_ID": str(doc_id)}
                child = await asyncio.create_subprocess_exec(sys.executable, __file__, "--kill-after-delete", env=env)
                assert await asyncio.wait_for(child.wait(), timeout=30) == -signal.SIGKILL
                visible = await RetrievalService().retrieve(tenant, "guide")
                assert len(visible.chunks) == 1 and visible.chunks[0].content == "Version publiée avant panne réelle."
                await service.reindex_document(tenant, doc_id, "Version reprise après panne réelle.", "Guide")
                retried = await RetrievalService().retrieve(tenant, "guide")
                assert len(retried.chunks) == 1 and retried.chunks[0].content == "Version reprise après panne réelle."
    finally:
        await qdrant.close()
        await engine.dispose()


async def _child_killed_after_delete():
    assert os.environ.get("RAG_PIPELINE_TEST_QDRANT_URL") == "http://fixture-qdrant:6333"
    engine = create_async_engine(os.environ["RAG_PIPELINE_TEST_DSN"])
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT current_database()"))).scalar_one() == "rag_pipeline_test"
    qdrant = AsyncQdrantClient(url="http://fixture-qdrant:6333")
    tenant = TenantContext(id=uuid.UUID(os.environ["FIXTURE_TENANT_ID"]), slug="onssa", name="Fixture", status="active", whatsapp_config=None)
    doc_id = uuid.UUID(os.environ["FIXTURE_DOCUMENT_ID"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    embedder = AsyncMock()
    embedder.embed_batch.return_value = [[0.1] * 768]
    original_delete = qdrant.delete

    async def kill_after_delete(*args, **kwargs):
        await original_delete(*args, **kwargs)
        os.kill(os.getpid(), signal.SIGKILL)

    with (patch("app.core.tenant.get_session_factory", return_value=factory),
          patch("app.core.tenant_lifecycle.get_session_factory", return_value=factory),
          patch("app.services.rag.ingestion.get_qdrant", return_value=qdrant),
          patch("app.services.rag.ingestion.get_embedding_service", return_value=embedder),
          patch("app.services.rag.ingestion.get_gemini_service", return_value=AsyncMock()),
          patch.object(qdrant, "delete", side_effect=kill_after_delete)):
        service = IngestionService()
        service._enrich_metadata = AsyncMock(return_value=[{}])
        await service.reindex_document(tenant, doc_id, "Version publiée avant panne réelle.", "Guide")
        raise AssertionError("Expected process to be killed")


if __name__ == "__main__" and sys.argv[1:] == ["--kill-after-delete"]:
    asyncio.run(_child_killed_after_delete())
