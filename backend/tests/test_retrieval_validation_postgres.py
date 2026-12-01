"""Verify validation checks against isolated PostgreSQL."""

import os
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.services.rag.retrieval import RetrievalService

URL = os.getenv("TEST_WEB_CONTACT_DB_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires disposable PostgreSQL")


@pytest.mark.asyncio
async def test_only_currently_validated_documents_can_be_retrieved():
    if not make_url(URL).database.startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    engine = create_async_engine(URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    schema = "fixture_" + uuid.uuid4().hex[:10]
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TYPE public.kbdocumentstatus AS ENUM ('pending','pending_validation','indexing','indexed','rejected','expired','error')"
                )
            )
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
            await conn.execute(
                text(f"""CREATE TABLE {schema}.kb_documents (
                id uuid primary key, title text, status public.kbdocumentstatus,
                active_index_version integer, validated_at timestamptz, validated_by uuid,
                expires_at date, source_authority text, source_reference text,
                source_version text, published_at date, source_url text, language text
            )""")
            )
            await conn.execute(
                text(f"""CREATE TABLE {schema}.kb_chunks (
                id uuid primary key, document_id uuid, index_version integer,
                qdrant_point_id text, content text, chunk_index integer, metadata jsonb
            )""")
            )
            actor = uuid.uuid4()
            for index, (valid_at, valid_by) in enumerate(
                ((True, True), (False, True), (True, False))
            ):
                doc = uuid.uuid4()
                await conn.execute(
                    text(
                        f"INSERT INTO {schema}.kb_documents (id,title,status,active_index_version,validated_at,validated_by,language) VALUES (:id, 'Fixture', 'indexed', 1, CASE WHEN :va THEN now() ELSE NULL END, :vb, 'fr')"
                    ),
                    {"id": doc, "va": valid_at, "vb": actor if valid_by else None},
                )
                await conn.execute(
                    text(
                        f"INSERT INTO {schema}.kb_chunks (id,document_id,index_version,qdrant_point_id,content,chunk_index,metadata) VALUES (:id,:doc,1,:point,'preuve recherche',0,'{{}}')"
                    ),
                    {"id": uuid.uuid4(), "doc": doc, "point": f"point-{index}"},
                )

        @asynccontextmanager
        async def db_session():
            async with factory() as session:
                async with session.begin():
                    await session.execute(text(f"SET LOCAL search_path TO {schema}, public"))
                    yield session

        tenant = SimpleNamespace(db_session=db_session, slug="fixture")
        with (
            patch("app.services.rag.retrieval.get_embedding_service", return_value=AsyncMock()),
            patch("app.services.rag.retrieval.get_qdrant", return_value=AsyncMock()),
        ):
            service = RetrievalService()
        assert await service._published_point_ids(tenant) == ["point-0"]
        assert set(
            await service._load_published_chunks(tenant, ["point-0", "point-1", "point-2"])
        ) == {"point-0"}
        assert await service._lexical_point_ids(tenant, "preuve", "fr", 10) == ["point-0"]
        async with engine.begin() as conn:
            await conn.execute(text(f"UPDATE {schema}.kb_documents SET validated_at = NULL"))
        assert await service._published_point_ids(tenant) == []
        assert await service._load_published_chunks(tenant, ["point-0"]) == {}
        assert await service._lexical_point_ids(tenant, "preuve", "fr", 10) == []
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()
