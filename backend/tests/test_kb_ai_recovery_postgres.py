"""Recovery excludes stale jobs without a valid AI grant in disposable PostgreSQL."""

import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.tenant import TenantContext
from app.models.enums import KBDocumentStatus
from app.models.kb import KBDocument, KBDocumentAIGrant
from app.workers.ingestion import _recover_tenant_documents


@pytest.mark.asyncio
async def test_recovery_queues_only_current_authorized_documents():
    url = os.getenv("TEST_KB_GRANT_SERVICE_DB_URL")
    if not url:
        pytest.skip("requires disposable PostgreSQL")
    parsed = make_url(url)
    if parsed.host != "fixture-db" or parsed.database != "ragtest_grant_service":
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant = TenantContext(uuid.uuid4(), "r" + uuid.uuid4().hex[:10], "Fixture", "active", None)
    actor = uuid.uuid4()
    good, revoked, missing, partial = [uuid.uuid4() for _ in range(4)]
    now = datetime.now(UTC)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {tenant.db_schema}"))
            await conn.execute(text(f"SET LOCAL search_path TO {tenant.db_schema}, public"))
            await conn.run_sync(lambda c: KBDocument.__table__.create(c, checkfirst=True))
            await conn.run_sync(lambda c: KBDocumentAIGrant.__table__.create(c, checkfirst=True))
        with patch("app.core.tenant.get_session_factory", return_value=factory):
            async with tenant.db_session() as session:
                for doc_id in (good, revoked, missing, partial):
                    session.add(KBDocument(id=doc_id, title="fixture", language="fr", file_path="kb/file.txt",
                        status=KBDocumentStatus.pending, validated_at=now, validated_by=actor,
                        updated_at=now - timedelta(hours=2)))
                await session.flush()
                for doc_id in (good, revoked, partial):
                    session.add(KBDocumentAIGrant(document_id=doc_id, file_sha256="a" * 64,
                        provider="gemini", allow_embedding=True, allow_generation=doc_id != partial,
                        reviewed_by=actor, reviewed_at=now, revoked_at=now if doc_id == revoked else None))
            queue = MagicMock(enqueue_job=AsyncMock(return_value=object()))
            assert await _recover_tenant_documents({"redis": queue}, tenant, now - timedelta(hours=1)) == 1
            assert queue.enqueue_job.await_args.args == ("ingest_document_task", tenant.slug, str(good))
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {tenant.db_schema} CASCADE"))
        await engine.dispose()
