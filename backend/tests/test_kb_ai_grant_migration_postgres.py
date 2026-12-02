"""Run the grant migration only against an empty disposable PostgreSQL database."""

import importlib.util
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from alembic.migration import MigrationContext
from alembic.operations import Operations


@pytest.mark.asyncio
async def test_grant_migration_preserves_documents_and_enforces_schema_boundaries():
    url = os.getenv("TEST_KB_GRANT_MIGRATION_DB_URL")
    if not url:
        pytest.skip("requires disposable PostgreSQL")
    parsed = make_url(url)
    if parsed.host != "fixture-db" or parsed.database != "ragtest_grant_migration":
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            assert await conn.scalar(text("SELECT to_regclass('public.tenants') IS NULL"))
            await conn.execute(text("CREATE TABLE public.tenants (slug text NOT NULL)"))
            await conn.execute(text("INSERT INTO public.tenants VALUES ('alpha'), ('beta')"))
            doc_id = uuid.uuid4()
            for schema in ("tenant_template", "tenant_alpha", "tenant_beta"):
                await conn.execute(text(f"CREATE SCHEMA {schema}"))
                await conn.execute(text(f"CREATE TABLE {schema}.kb_documents (id uuid PRIMARY KEY)"))
            await conn.execute(text("INSERT INTO tenant_alpha.kb_documents VALUES (:id)"), {"id": doc_id})
            path = Path(__file__).resolve().parents[1] / "alembic/versions/2026_12_02_0020_kb_ai_grants.py"
            spec = importlib.util.spec_from_file_location("migration_grants", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            def upgrade(sync_conn):
                module.op = Operations(MigrationContext.configure(sync_conn))
                module.upgrade()

            await conn.run_sync(upgrade)
            for schema in ("tenant_template", "tenant_alpha", "tenant_beta"):
                assert await conn.scalar(text(f"SELECT count(*) FROM {schema}.kb_document_ai_grants")) == 0
            assert await conn.scalar(text("SELECT count(*) FROM tenant_alpha.kb_documents")) == 1

            statement = """INSERT INTO {schema}.kb_document_ai_grants
                (document_id, file_sha256, provider, allow_embedding, allow_generation, reviewed_by, reviewed_at)
                VALUES (:id, :digest, :provider, :embedding, :generation, :reviewer, now())"""
            values = {"id": doc_id, "digest": "a" * 64, "provider": "gemini", "embedding": True,
                      "generation": True, "reviewer": uuid.uuid4()}
            for schema, override in (("tenant_beta", {}), ("tenant_alpha", {"digest": "bad"}),
                                     ("tenant_alpha", {"embedding": False, "generation": False})):
                with pytest.raises(IntegrityError):
                    async with conn.begin_nested():
                        await conn.execute(text(statement.format(schema=schema)), {**values, **override})
            await conn.execute(text(statement.format(schema="tenant_alpha")), values)
            await conn.execute(text("DELETE FROM tenant_alpha.kb_documents WHERE id=:id"), {"id": doc_id})
            assert await conn.scalar(text("SELECT count(*) FROM tenant_alpha.kb_document_ai_grants")) == 0
    finally:
        await engine.dispose()
