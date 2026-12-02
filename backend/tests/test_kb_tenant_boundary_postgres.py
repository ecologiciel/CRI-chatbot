"""Real PostgreSQL document scoping; JWT and object store are tested separately."""

import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.kb import (
    delete_document,
    download_document_file,
    get_document,
    list_document_categories,
    list_documents,
    reindex_document,
    validate_document,
)
from app.core.exceptions import ResourceNotFoundError
from app.core.tenant import TenantContext
from app.models.enums import KBDocumentStatus
from app.models.kb import KBChunk, KBDocument
from app.schemas.kb import KBDocumentValidationRequest

URL = os.getenv("TEST_KB_BOUNDARY_DB_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires disposable PostgreSQL")


@pytest.mark.asyncio
async def test_document_operations_do_not_cross_tenant_schema():
    if not make_url(URL).database.startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    engine = create_async_engine(URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:12]
    alpha = TenantContext(uuid.uuid4(), f"alpha{suffix}", "Alpha", "active", None)
    beta = TenantContext(uuid.uuid4(), f"beta{suffix}", "Beta", "active", None)
    alpha_id, beta_id = uuid.uuid4(), uuid.uuid4()
    actor = SimpleNamespace(sub=str(uuid.uuid4()))
    queue = AsyncMock()
    minio = MagicMock()
    try:
        async with engine.begin() as conn:
            for tenant in (alpha, beta):
                await conn.execute(text(f"CREATE SCHEMA {tenant.db_schema}"))
                await conn.execute(text(f"SET LOCAL search_path TO {tenant.db_schema}, public"))
                await conn.run_sync(lambda c: KBDocument.__table__.create(c, checkfirst=True))
                await conn.run_sync(lambda c: KBChunk.__table__.create(c, checkfirst=True))
        with (
            patch("app.core.tenant.get_session_factory", return_value=factory),
            patch("app.api.v1.kb._enqueue_ingestion", queue),
            patch("app.api.v1.kb.get_minio", return_value=minio),
        ):
            async with alpha.db_session() as session:
                session.add(
                    KBDocument(
                        id=alpha_id,
                        title="Document alpha",
                        category="alpha-only",
                        language="fr",
                        file_path="kb/alpha.txt",
                        status=KBDocumentStatus.pending_validation,
                    )
                )
            async with beta.db_session() as session:
                session.add(
                    KBDocument(
                        id=beta_id,
                        title="Document beta",
                        category="beta-only",
                        language="fr",
                        file_path="kb/beta.txt",
                        status=KBDocumentStatus.pending_validation,
                    )
                )
            listing = await list_documents(
                beta, actor, page=1, page_size=20, status=None, category=None, search=None
            )
            assert [doc.id for doc in listing.items] == [beta_id]
            assert await list_document_categories(beta, actor) == ["beta-only"]
            assert (await get_document(beta_id, beta, actor)).id == beta_id
            evidence = KBDocumentValidationRequest(
                source_authority="Fixture",
                source_reference="Ref",
                source_version="v1",
                external_ai_authorized=True,
            )
            for operation in (
                lambda: get_document(alpha_id, beta, actor),
                lambda: download_document_file(alpha_id, beta, actor),
                lambda: validate_document(alpha_id, evidence, beta, actor),
                lambda: reindex_document(alpha_id, beta, actor),
                lambda: delete_document(alpha_id, beta, actor),
            ):
                with pytest.raises(ResourceNotFoundError):
                    await operation()
            queue.assert_not_awaited()
            minio.assert_not_called()
            assert (await get_document(alpha_id, alpha, actor)).id == alpha_id
        async with engine.connect() as conn:
            for tenant, doc_id in ((alpha, alpha_id), (beta, beta_id)):
                row = (
                    await conn.execute(
                        text(
                            f"SELECT status::text, validated_at FROM {tenant.db_schema}.kb_documents WHERE id=:id"
                        ),
                        {"id": doc_id},
                    )
                ).one()
                assert row == ("pending_validation", None)
    finally:
        async with engine.begin() as conn:
            for tenant in (alpha, beta):
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {tenant.db_schema} CASCADE"))
        await engine.dispose()
