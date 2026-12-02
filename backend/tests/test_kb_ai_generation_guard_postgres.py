"""Actual source and revocation checks against disposable PostgreSQL."""

import asyncio
import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.exceptions import ValidationError
from app.core.tenant import TenantContext
from app.models.audit import AuditLog
from app.models.enums import KBDocumentStatus
from app.models.kb import KBChunk, KBDocument, KBDocumentAIGrant
from app.schemas.rag import RetrievedChunk
from app.services.rag.ai_authorization import (
    authorized_chunks_for_generation,
    revoke_document_ai_grant,
)


@pytest.mark.asyncio
async def test_generation_guard_rechecks_content_and_serializes_revocation():
    url = os.getenv("TEST_KB_GRANT_SERVICE_DB_URL")
    if not url:
        pytest.skip("requires disposable PostgreSQL")
    parsed = make_url(url)
    if parsed.host != "fixture-db" or parsed.database != "ragtest_grant_service":
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:10]
    alpha = TenantContext(uuid.uuid4(), f"a{suffix}", "A", "active", None)
    beta = TenantContext(uuid.uuid4(), f"b{suffix}", "B", "active", None)
    doc_id, actor = uuid.uuid4(), uuid.uuid4()
    point = str(uuid.uuid4())
    metadata = {"title": "Fixture", "source_authority": "Office", "source_reference": "Ref",
                "source_version": "v1", "published_at": None, "source_url": None,
                "language": "fr", "table_header": None, "page_numbers": [], "section_path": []}
    chunk = RetrievedChunk(chunk_id=point, document_id=str(doc_id), content="approved text", score=0.8, metadata=metadata)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda c: AuditLog.__table__.create(c, checkfirst=True))
            for tenant in (alpha, beta):
                await conn.execute(text(f"CREATE SCHEMA {tenant.db_schema}"))
                await conn.execute(text(f"SET LOCAL search_path TO {tenant.db_schema}, public"))
                for table in (KBDocument.__table__, KBDocumentAIGrant.__table__, KBChunk.__table__):
                    await conn.run_sync(lambda c, t=table: t.create(c, checkfirst=True))
        with patch("app.core.tenant.get_session_factory", return_value=factory):
            for tenant in (alpha, beta):
                async with tenant.db_session() as session:
                    session.add(KBDocument(id=doc_id, title="Fixture", language="fr", status=KBDocumentStatus.indexed,
                        active_index_version=1, validated_at=datetime.now(UTC), validated_by=actor,
                        source_authority="Office", source_reference="Ref", source_version="v1"))
                    await session.flush()
                    session.add(KBChunk(document_id=doc_id, chunk_index=0, index_version=1,
                                        qdrant_point_id=point, content="approved text", metadata_={}))
                    if tenant == alpha:
                        session.add(KBDocumentAIGrant(document_id=doc_id, file_sha256="a" * 64, provider="gemini",
                            allow_embedding=True, allow_generation=True, reviewed_by=actor,
                            reviewed_at=datetime.now(UTC), index_version=1))
            for bad in (replace(chunk, content="altered"), replace(chunk, metadata={**metadata, "title": "altered"}),
                        replace(chunk, metadata={**metadata, "table_header": "injected"})):
                with pytest.raises(ValidationError):
                    async with authorized_chunks_for_generation(alpha, [bad]):
                        pytest.fail("untrusted content must be refused")
            with pytest.raises(ValidationError):
                async with authorized_chunks_for_generation(beta, [chunk]):
                    pytest.fail("other tenant cannot use this grant")
            entered, release = asyncio.Event(), asyncio.Event()
            async def second_generation():
                async with authorized_chunks_for_generation(alpha, [chunk]):
                    entered.set()
                    await release.wait()
            async with authorized_chunks_for_generation(alpha, [chunk]):
                concurrent_generation = asyncio.create_task(second_generation())
                await asyncio.wait_for(entered.wait(), 5)
                revocation = asyncio.create_task(revoke_document_ai_grant(alpha, doc_id, actor))
                await asyncio.sleep(0.1)
                assert not revocation.done()
                release.set()
                await asyncio.wait_for(concurrent_generation, 5)
            assert await asyncio.wait_for(revocation, 5)
            with pytest.raises(ValidationError):
                async with authorized_chunks_for_generation(alpha, [chunk]):
                    pytest.fail("revoked content must be refused")
    finally:
        async with engine.begin() as conn:
            for tenant in (alpha, beta):
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {tenant.db_schema} CASCADE"))
        await engine.dispose()
