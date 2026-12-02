"""Exercise grant/audit transactions against disposable PostgreSQL."""

import asyncio
import hashlib
import os
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.exceptions import ValidationError
from app.core.minio import ObjectSizeLimitError
from app.core.tenant import TenantContext
from app.models.audit import AuditLog
from app.models.enums import KBDocumentStatus
from app.models.kb import KBDocument, KBDocumentAIGrant
from app.services.rag.ai_authorization import (
    authorized_document_for_ingestion,
    require_ingestion_authorization,
    review_document_ai_grant,
    revoke_document_ai_grant,
)


@pytest.mark.asyncio
async def test_grant_and_revocation_are_audited_and_serialized():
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
    document_id, actor = uuid.uuid4(), uuid.uuid4()
    digest = hashlib.sha256(b"reviewed file").hexdigest()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda c: AuditLog.__table__.create(c, checkfirst=True))
            for tenant in (alpha, beta):
                await conn.execute(text(f"CREATE SCHEMA {tenant.db_schema}"))
                await conn.execute(text(f"SET LOCAL search_path TO {tenant.db_schema}, public"))
                await conn.run_sync(lambda c: KBDocument.__table__.create(c, checkfirst=True))
                await conn.run_sync(lambda c: KBDocumentAIGrant.__table__.create(c, checkfirst=True))
        with patch("app.core.tenant.get_session_factory", return_value=factory), \
             patch("app.services.rag.ai_authorization.get_object_bytes_limited", AsyncMock(return_value=b"reviewed file")) as storage:
            for tenant in (alpha, beta):
                async with tenant.db_session() as session:
                    session.add(KBDocument(id=document_id, title="fixture", language="fr", file_path="kb/fixture",
                                           status=KBDocumentStatus.indexed, validated_at=datetime.now(UTC),
                                           validated_by=actor, source_authority="Fixture", source_reference="Ref", source_version="v1"))
            storage.side_effect = ObjectSizeLimitError()
            with pytest.raises(ValidationError):
                await review_document_ai_grant(alpha, document_id, actor, digest, "gemini", frozenset({"embedding"}))
            storage.side_effect = RuntimeError("synthetic-private-error")
            with pytest.raises(HTTPException) as unavailable:
                await review_document_ai_grant(alpha, document_id, actor, digest, "gemini", frozenset({"embedding"}))
            assert unavailable.value.status_code == 503
            assert "synthetic-private-error" not in str(unavailable.value.detail)
            storage.side_effect = None
            with pytest.raises(ValidationError):
                await review_document_ai_grant(alpha, document_id, actor, "a" * 64, "gemini", frozenset({"embedding"}))
            async with engine.connect() as conn:
                assert await conn.scalar(text(f"SELECT count(*) FROM {alpha.db_schema}.kb_document_ai_grants")) == 0
            async with engine.begin() as conn:
                await conn.execute(text("ALTER TABLE public.audit_logs ADD CONSTRAINT deny_grants CHECK (action <> 'kb_ai_grant')"))
            with pytest.raises(IntegrityError):
                await review_document_ai_grant(alpha, document_id, actor, digest, "gemini", frozenset({"embedding"}))
            async with engine.begin() as conn:
                assert await conn.scalar(text(f"SELECT count(*) FROM {alpha.db_schema}.kb_document_ai_grants")) == 0
                await conn.execute(text("ALTER TABLE public.audit_logs DROP CONSTRAINT deny_grants"))

            entered, release = asyncio.Event(), asyncio.Event()
            async def hold_read(bucket, path, *, max_bytes):
                assert bucket == alpha.minio_bucket and path == "kb/fixture"
                assert max_bytes > len(b"reviewed file")
                entered.set()
                await release.wait()
                return b"reviewed file"
            storage.side_effect = hold_read
            review = asyncio.create_task(review_document_ai_grant(alpha, document_id, actor, digest, "gemini", frozenset({"embedding", "generation"})))
            await asyncio.wait_for(entered.wait(), 5)
            revoke = asyncio.create_task(revoke_document_ai_grant(alpha, document_id, actor))
            await asyncio.sleep(0.1)
            assert not revoke.done()
            release.set()
            await asyncio.wait_for(review, 5)
            assert await asyncio.wait_for(revoke, 5) is True
            assert not await revoke_document_ai_grant(alpha, document_id, actor)
            assert not await revoke_document_ai_grant(beta, document_id, actor)
            async with engine.connect() as conn:
                row = (await conn.execute(text(f"SELECT revoked_at, index_version FROM {alpha.db_schema}.kb_document_ai_grants"))).one()
                assert row.revoked_at is not None and row.index_version is None
                assert await conn.scalar(text(f"SELECT count(*) FROM {beta.db_schema}.kb_document_ai_grants")) == 0
                actions = (await conn.execute(text("SELECT action FROM public.audit_logs ORDER BY created_at, action"))).scalars().all()
                assert sorted(actions) == ["kb_ai_grant", "kb_ai_revoke"]
            with pytest.raises(ValidationError):
                async with authorized_document_for_ingestion(alpha, document_id):
                    pytest.fail("revoked document cannot be used")
            storage.side_effect = None
            await review_document_ai_grant(alpha, document_id, actor, digest, "gemini", frozenset({"embedding", "generation"}))
            storage.return_value = b"changed file"
            with pytest.raises(ValidationError):
                async with authorized_document_for_ingestion(alpha, document_id):
                    pytest.fail("modified document cannot be used")
            storage.return_value = b"reviewed file"
            with pytest.raises(ValidationError):
                async with authorized_document_for_ingestion(beta, document_id):
                    pytest.fail("other institution cannot use this grant")
            async with authorized_document_for_ingestion(alpha, document_id) as (document, data):
                assert document.id == document_id and data == b"reviewed file"
                require_ingestion_authorization(alpha, document_id)
                with pytest.raises(ValidationError):
                    require_ingestion_authorization(beta, document_id)
                concurrent_revoke = asyncio.create_task(revoke_document_ai_grant(alpha, document_id, actor))
                await asyncio.sleep(0.1)
                assert not concurrent_revoke.done()
            assert await asyncio.wait_for(concurrent_revoke, 5) is True
            with pytest.raises(ValidationError):
                require_ingestion_authorization(alpha, document_id)
            with pytest.raises(ValidationError):
                async with authorized_document_for_ingestion(alpha, document_id):
                    pytest.fail("revoked document cannot be used")
    finally:
        async with engine.begin() as conn:
            for tenant in (alpha, beta):
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {tenant.db_schema} CASCADE"))
        await engine.dispose()
