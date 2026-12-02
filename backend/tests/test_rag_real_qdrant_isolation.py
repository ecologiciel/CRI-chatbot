"""Tenant retrieval isolation using disposable PostgreSQL and real Qdrant.

Embeddings are synthetic and deliberately identical; no provider is called.
"""

import os
import uuid
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch
from urllib.parse import urlparse

import pytest
from qdrant_client import AsyncQdrantClient, models
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.exceptions import IngestionError
from app.core.tenant import TenantContext
from app.models.enums import KBDocumentStatus, TenantStatus
from app.models.kb import KBChunk, KBDocument
from app.models.tenant import Tenant
from app.services.rag.ingestion import IngestionService
from app.services.rag.retrieval import RetrievalService

DB_URL = os.getenv("TEST_RAG_ISOLATION_DB_URL")
QDRANT_URL = os.getenv("TEST_RAG_ISOLATION_QDRANT_URL")
pytestmark = pytest.mark.skipif(not DB_URL or not QDRANT_URL, reason="requires disposable services")


@pytest.mark.asyncio
async def test_real_qdrant_retrieval_is_bounded_by_tenant_and_published_db():
    database = make_url(DB_URL)
    if not database.database.startswith("ragtest_") or database.host != "fixture-db":
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    parsed = urlparse(QDRANT_URL)
    if parsed.scheme != "http" or parsed.hostname != "fixture-qdrant" or parsed.port != 6333:
        raise RuntimeError("Refusing non-fixture Qdrant")
    engine = create_async_engine(DB_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    qdrant = AsyncQdrantClient(url=QDRANT_URL)
    suffix = uuid.uuid4().hex[:12]
    a = TenantContext(uuid.uuid4(), f"a{suffix}", "Institution A", "active", None)
    b = TenantContext(uuid.uuid4(), f"b{suffix}", "Institution B", "active", None)
    doc_a, doc_b = uuid.uuid4(), uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda c: Tenant.__table__.create(c, checkfirst=True))
            for tenant in (a, b):
                await conn.execute(
                    Tenant.__table__.insert().values(
                        id=tenant.id,
                        name=tenant.name,
                        slug=tenant.slug,
                        region="fixture",
                        status=TenantStatus.active,
                    )
                )
                await conn.execute(text(f"CREATE SCHEMA {tenant.db_schema}"))
                await conn.execute(text(f"SET LOCAL search_path TO {tenant.db_schema}, public"))
                await conn.run_sync(lambda c: KBDocument.__table__.create(c, checkfirst=True))
                await conn.run_sync(lambda c: KBChunk.__table__.create(c, checkfirst=True))
        embedding = AsyncMock()
        embedding.embed_batch.side_effect = lambda texts, tenant: [[0.1] * 768 for _ in texts]
        embedding.embed_single.return_value = [0.1] * 768
        with (
            patch("app.core.tenant.get_session_factory", return_value=factory),
            patch("app.core.tenant_lifecycle.get_session_factory", return_value=factory),
            patch("app.services.rag.ingestion.get_qdrant", return_value=qdrant),
            patch("app.services.rag.ingestion.get_embedding_service", return_value=embedding),
            patch("app.services.rag.ingestion.get_gemini_service", return_value=AsyncMock()),
            patch("app.services.rag.retrieval.get_qdrant", return_value=qdrant),
            patch("app.services.rag.retrieval.get_embedding_service", return_value=embedding),
        ):
            for tenant, document_id in ((a, doc_a), (b, doc_b)):
                async with tenant.db_session() as session:
                    session.add(
                        KBDocument(
                            id=document_id,
                            title=tenant.name,
                            language="fr",
                            status=KBDocumentStatus.pending,
                            source_authority="Fixture",
                            source_reference="Guide",
                            source_version="v1",
                            validated_at=datetime.now(UTC),
                            validated_by=uuid.uuid4(),
                        )
                    )
                await qdrant.create_collection(
                    tenant.qdrant_collection,
                    vectors_config=models.VectorParams(size=768, distance=models.Distance.COSINE),
                )
            service = IngestionService()
            service._enrich_metadata = AsyncMock(return_value=[{}])
            await service.ingest_document(
                a, doc_a, "Contenu synthétique réservé à A.", "Institution A"
            )
            await service.ingest_document(
                b, doc_b, "Contenu synthétique réservé à B.", "Institution B"
            )
            service._enrich_metadata.reset_mock()
            embedding.embed_batch.reset_mock()
            invalid_cases = [
                {"validated_at": None},
                {"validated_by": None},
                {"expires_at": date.today() - timedelta(days=1)},
                {"source_version": "  "},
                {"status": KBDocumentStatus.pending_validation},
                {"status": KBDocumentStatus.rejected},
            ]
            for overrides in invalid_cases:
                invalid_id = uuid.uuid4()
                values = {
                    "id": invalid_id,
                    "title": "Invalid fixture",
                    "language": "fr",
                    "status": KBDocumentStatus.pending,
                    "source_authority": "Fixture",
                    "source_reference": "Guide",
                    "source_version": "v1",
                    "validated_at": datetime.now(UTC),
                    "validated_by": uuid.uuid4(),
                }
                values.update(overrides)
                async with a.db_session() as session:
                    session.add(KBDocument(**values))
                with pytest.raises(IngestionError, match="non autorisé"):
                    await service.ingest_document(
                        a, invalid_id, "Texte qui ne doit pas être envoyé.", "Invalid"
                    )
                async with a.db_session() as session:
                    original = await session.get(KBDocument, invalid_id)
                    assert original.status == values["status"]
            service._enrich_metadata.assert_not_awaited()
            embedding.embed_batch.assert_not_awaited()
            revoked_id = uuid.uuid4()
            async with a.db_session() as session:
                session.add(
                    KBDocument(
                        id=revoked_id,
                        title="Revoked fixture",
                        language="fr",
                        status=KBDocumentStatus.pending,
                        source_authority="Fixture",
                        source_reference="Guide",
                        source_version="v1",
                        validated_at=datetime.now(UTC),
                        validated_by=uuid.uuid4(),
                    )
                )

            async def revoke_during_enrichment(*args, **kwargs):
                async with a.db_session() as session:
                    document = await session.get(KBDocument, revoked_id)
                    document.status = KBDocumentStatus.rejected
                return [{}]

            service._enrich_metadata.side_effect = revoke_during_enrichment
            with pytest.raises(IngestionError, match="non autorisé"):
                await service.ingest_document(a, revoked_id, "Texte fictif révoqué.", "Revoked")
            embedding.embed_batch.assert_not_awaited()
            async with a.db_session() as session:
                revoked = await session.get(KBDocument, revoked_id)
                assert revoked.status == KBDocumentStatus.rejected
                assert revoked.active_index_version is None
            service._enrich_metadata.side_effect = None
            retrieval = RetrievalService()
            a_result = await retrieval.retrieve(a, "question", language="fr")
            b_result = await retrieval.retrieve(b, "question", language="fr")
            assert [x.document_id for x in a_result.chunks] == [str(doc_a)]
            assert [x.document_id for x in b_result.chunks] == [str(doc_b)]
            assert "réservé à A" in a_result.chunks[0].content
            assert "réservé à B" in b_result.chunks[0].content
            # Even a vector copied into B's collection must not cross the DB boundary.
            await qdrant.upsert(
                b.qdrant_collection,
                points=[
                    models.PointStruct(
                        id=a_result.chunks[0].chunk_id,
                        vector=[0.1] * 768,
                        payload={"language": "fr", "content": "forged A"},
                    )
                ],
                wait=True,
            )
            # A forged vector payload for B cannot override its authoritative DB text.
            await qdrant.set_payload(
                b.qdrant_collection,
                payload={"content": "forged A", "title": "forged"},
                points=[b_result.chunks[0].chunk_id],
                wait=True,
            )
            after = await retrieval.retrieve(b, "question", language="fr")
            assert [x.document_id for x in after.chunks] == [str(doc_b)]
            assert "réservé à B" in after.chunks[0].content
            assert after.chunks[0].metadata["title"] == "Institution B"
            # An approval must not make a document usable if its required
            # source evidence is later lost. Exercise all three read paths.
            point_id = a_result.chunks[0].chunk_id
            assert point_id in await retrieval._published_point_ids(a)
            assert point_id in await retrieval._lexical_point_ids(a, "Contenu", "fr", 5)
            assert point_id in await retrieval._load_published_chunks(a, [point_id])
            for field in ("source_authority", "source_reference", "source_version"):
                for invalid_value in (None, "", " \t\n"):
                    async with a.db_session() as session:
                        document = await session.get(KBDocument, doc_a)
                        setattr(document, field, invalid_value)
                    assert point_id not in await retrieval._published_point_ids(a)
                    assert point_id not in await retrieval._lexical_point_ids(a, "Contenu", "fr", 5)
                    assert await retrieval._load_published_chunks(a, [point_id]) == {}
                    assert (await retrieval.retrieve(a, "question", language="fr")).chunks == []
                    assert [
                        x.document_id
                        for x in (await retrieval.retrieve(b, "question", language="fr")).chunks
                    ] == [str(doc_b)]
                async with a.db_session() as session:
                    document = await session.get(KBDocument, doc_a)
                    setattr(document, field, "restored")
            assert [
                x.document_id
                for x in (await retrieval.retrieve(a, "question", language="fr")).chunks
            ] == [str(doc_a)]
            async with a.db_session() as session:
                document = await session.get(KBDocument, doc_a)
                document.expires_at = date.today() - timedelta(days=1)
            assert (await retrieval.retrieve(a, "question", language="fr")).chunks == []
            assert [
                x.document_id
                for x in (await retrieval.retrieve(b, "question", language="fr")).chunks
            ] == [str(doc_b)]
    finally:
        await qdrant.close()
        async with engine.begin() as conn:
            for tenant in (a, b):
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {tenant.db_schema} CASCADE"))
        await engine.dispose()
