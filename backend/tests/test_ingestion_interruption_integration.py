"""Simulated cancellation after persistent writes, using disposable storage."""

import asyncio
import os
import uuid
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
from app.services.rag.ingestion import IngestionService
from app.services.rag.retrieval import RetrievalService


@pytest.mark.asyncio
async def test_cancelled_candidate_remains_unpublished_and_retry_works():
    dsn = os.getenv("RAG_PIPELINE_TEST_DSN")
    if not dsn:
        pytest.skip("requires disposable PostgreSQL")
    engine = create_async_engine(dsn)
    qdrant = AsyncQdrantClient(":memory:")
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
            for phase in ("vector", "database"):
                before = (await RetrievalService().retrieve(tenant, "guide")).chunks[0].content
                original = qdrant.upsert if phase == "vector" else service._save_chunks_db

                async def interrupted(*args, **kwargs):
                    await original(*args, **kwargs)
                    raise asyncio.CancelledError()

                target = qdrant if phase == "vector" else service
                method = "upsert" if phase == "vector" else "_save_chunks_db"
                with patch.object(target, method, side_effect=interrupted):
                    with pytest.raises(asyncio.CancelledError):
                        await service.reindex_document(tenant, doc_id, f"Version interrompue {phase}.", "Guide")
                still_published = await RetrievalService().retrieve(tenant, "guide")
                assert len(still_published.chunks) == 1
                assert still_published.chunks[0].content == before
                await service.reindex_document(tenant, doc_id, f"Version reprise {phase}.", "Guide")
                result = await RetrievalService().retrieve(tenant, "guide")
                assert len(result.chunks) == 1
                assert result.chunks[0].content == f"Version reprise {phase}."
                async with tenant.db_session() as session:
                    document = (await session.execute(select(KBDocument).where(KBDocument.id == doc_id))).scalar_one()
                    active_rows = (await session.execute(select(KBChunk).where(
                        KBChunk.document_id == doc_id, KBChunk.index_version == document.active_index_version
                    ))).scalars().all()
                    assert len(active_rows) == 1
    finally:
        await qdrant.close()
        await engine.dispose()
