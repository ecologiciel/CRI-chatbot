"""Document validation atomicity against explicitly disposable PostgreSQL."""

import asyncio
import hashlib
import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.kb import get_ai_authorization_evidence, validate_document
from app.core.exceptions import ResourceNotFoundError, ValidationError
from app.core.tenant import TenantContext
from app.models.audit import AuditLog
from app.models.enums import KBDocumentStatus
from app.models.kb import KBDocument, KBDocumentAIGrant
from app.schemas.kb import KBDocumentValidationRequest

URL = os.getenv("TEST_KB_AUDIT_DB_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires disposable PostgreSQL")


@pytest.mark.asyncio
async def test_approval_is_audited_atomically_serialized_and_tenant_scoped():
    if not make_url(URL).database.startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    engine = create_async_engine(URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:12]
    tenant = TenantContext(uuid.uuid4(), f"review{suffix}", "Fixture", "active", None)
    other = TenantContext(uuid.uuid4(), f"other{suffix}", "Other", "active", None)
    document_id, actor = uuid.uuid4(), uuid.uuid4()
    admin = SimpleNamespace(sub=str(actor))
    evidence = KBDocumentValidationRequest(
        source_authority="Fixture", source_reference="Guide", source_version="v1", external_ai_authorized=True, reviewed_file_sha256=hashlib.sha256(b"fixture").hexdigest()
    )
    queue = AsyncMock()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda c: AuditLog.__table__.create(c, checkfirst=True))
            for current in (tenant, other):
                await conn.execute(text(f"CREATE SCHEMA {current.db_schema}"))
                await conn.execute(text(f"SET LOCAL search_path TO {current.db_schema}, public"))
                await conn.run_sync(lambda c: KBDocument.__table__.create(c, checkfirst=True))
                await conn.run_sync(lambda c: KBDocumentAIGrant.__table__.create(c, checkfirst=True))
            await conn.execute(text("ALTER TABLE public.audit_logs ADD CONSTRAINT fixture_refuse "
                                    "CHECK (action <> 'kb_validate')"))
        with patch("app.core.tenant.get_session_factory", return_value=factory), \
             patch("app.api.v1.kb._enqueue_ingestion", queue), \
             patch("app.services.rag.ai_authorization.get_object_bytes_limited", AsyncMock(return_value=b"fixture")):
            async with tenant.db_session() as session:
                session.add(KBDocument(id=document_id, title="Synthetic", language="fr", file_path="kb/fixture.txt",
                                       status=KBDocumentStatus.pending_validation))
            assert await get_ai_authorization_evidence(document_id, tenant, admin) == {"audit_event_found": False}
            with pytest.raises(IntegrityError):
                await validate_document(document_id, evidence, tenant, admin)
            queue.assert_not_awaited()
            async with engine.begin() as conn:
                row = (await conn.execute(text(
                    f"SELECT status::text, validated_at, validated_by FROM {tenant.db_schema}.kb_documents WHERE id=:id"
                ), {"id": document_id})).one()
                assert row == ("pending_validation", None, None)
                assert await conn.scalar(text(f"SELECT count(*) FROM {tenant.db_schema}.kb_document_ai_grants")) == 0
                await conn.execute(text("ALTER TABLE public.audit_logs DROP CONSTRAINT fixture_refuse"))
            with pytest.raises(ResourceNotFoundError):
                await validate_document(document_id, evidence, other, admin)
            outcomes = await asyncio.gather(
                validate_document(document_id, evidence, tenant, admin),
                validate_document(document_id, evidence, tenant, admin),
                return_exceptions=True,
            )
            assert sum(isinstance(x, ValidationError) for x in outcomes) == 1
            assert sum(not isinstance(x, BaseException) for x in outcomes) == 1
            queue.assert_awaited_once_with(tenant, document_id, "ingest_document_task")
            assert await get_ai_authorization_evidence(document_id, tenant, admin) == {"audit_event_found": True}
            async with other.db_session() as session:
                session.add(KBDocument(id=document_id, title="Other tenant", language="fr",
                                       status=KBDocumentStatus.pending_validation))
            assert await get_ai_authorization_evidence(document_id, other, admin) == {"audit_event_found": False}
        async with engine.connect() as conn:
            audit = (await conn.execute(text(
                "SELECT tenant_slug,user_id,action,resource_id,details FROM public.audit_logs WHERE action='kb_validate'"
            ))).one()
            assert (audit.tenant_slug, audit.user_id, audit.action, audit.resource_id) == (
                tenant.slug, actor, "kb_validate", str(document_id)
            )
            assert audit.details == {"decision": "approved", "external_ai_authorized": True}
            assert await conn.scalar(text(f"SELECT count(*) FROM {tenant.db_schema}.kb_document_ai_grants")) == 1
    finally:
        async with engine.begin() as conn:
            for current in (tenant, other):
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {current.db_schema} CASCADE"))
        await engine.dispose()
