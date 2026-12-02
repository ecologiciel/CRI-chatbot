"""Synthetic legacy documents remain visible but are not implicitly authorized."""

import importlib.util
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.models.enums import KBDocumentStatus
from app.models.kb import KBChunk, KBDocument, KBDocumentAIGrant
from app.services.rag.evaluation_documents import eligible_documents_query


@pytest.mark.asyncio
async def test_legacy_documents_require_explicit_separate_grants():
    url = os.getenv("TEST_LEGACY_GRANT_DB_URL")
    if not url:
        pytest.skip("requires disposable PostgreSQL")
    parsed = make_url(url)
    if parsed.host != "fixture-db" or parsed.database != "ragtest_legacy_grants":
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            assert await conn.scalar(text("SELECT to_regclass('public.tenants') IS NULL"))
            await conn.execute(text("CREATE TABLE public.tenants (slug text NOT NULL)"))
            await conn.execute(text("INSERT INTO public.tenants VALUES ('alpha'), ('beta')"))
            ids = {schema: uuid.uuid4() for schema in ("tenant_alpha", "tenant_beta")}
            for schema in ("tenant_template", *ids):
                await conn.execute(text(f"CREATE SCHEMA {schema}"))
                await conn.execute(text(f"SET LOCAL search_path TO {schema}, public"))
                await conn.run_sync(lambda c: KBDocument.__table__.create(c, checkfirst=True))
                await conn.run_sync(lambda c: KBChunk.__table__.create(c, checkfirst=True))
                if schema in ids:
                    await conn.execute(KBDocument.__table__.insert().values(
                        id=ids[schema], title=f"Synthetic {schema}", language="fr",
                        status=KBDocumentStatus.indexed, active_index_version=1, chunk_count=1,
                        source_authority="Fixture", source_reference="Fixture", source_version="v1",
                        validated_by=uuid.uuid4(), validated_at=datetime.now(UTC),
                    ))
                    await conn.execute(KBChunk.__table__.insert().values(
                        id=uuid.uuid4(), document_id=ids[schema], content="Synthetic content",
                        chunk_index=0, index_version=1, qdrant_point_id=str(uuid.uuid4()), token_count=3,
                    ))
            await conn.execute(text("SET LOCAL search_path TO public"))
            path = Path("/app/alembic/versions/2026_12_02_0020_kb_ai_grants.py")
            spec = importlib.util.spec_from_file_location("fixture_grant_migration", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            await conn.run_sync(lambda c: (setattr(module, "op", Operations(MigrationContext.configure(c))), module.upgrade()))
            for schema, document_id in ids.items():
                await conn.execute(text(f"SET LOCAL search_path TO {schema}, public"))
                assert (await conn.execute(select(KBDocument.id))).scalars().all() == [document_id]
                assert (await conn.execute(select(KBChunk.id))).scalar_one() is not None
                assert (await conn.execute(eligible_documents_query())).scalars().all() == []
            await conn.execute(text("SET LOCAL search_path TO tenant_alpha, public"))
            await conn.execute(KBDocumentAIGrant.__table__.insert().values(
                document_id=ids["tenant_alpha"], file_sha256="a" * 64, provider="gemini",
                allow_embedding=True, allow_generation=True, reviewed_by=uuid.uuid4(),
                reviewed_at=datetime.now(UTC), index_version=1,
            ))
            assert (await conn.execute(eligible_documents_query())).scalars().all() == [ids["tenant_alpha"]]
            for override in ({"allow_generation": False}, {"index_version": 2}, {"revoked_at": datetime.now(UTC)}):
                await conn.execute(update(KBDocumentAIGrant).where(
                    KBDocumentAIGrant.document_id == ids["tenant_alpha"]
                ).values(**override))
                assert (await conn.execute(eligible_documents_query())).scalars().all() == []
                await conn.execute(update(KBDocumentAIGrant).where(
                    KBDocumentAIGrant.document_id == ids["tenant_alpha"]
                ).values(allow_generation=True, index_version=1, revoked_at=None))
            await conn.execute(text("SET LOCAL search_path TO tenant_beta, public"))
            assert (await conn.execute(eligible_documents_query())).scalars().all() == []
    finally:
        await engine.dispose()
