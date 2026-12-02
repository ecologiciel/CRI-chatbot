"""Evaluation-case authorization against two disposable PostgreSQL schemas."""

import os
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.rag_evaluations import create_case
from app.schemas.rag_evaluation import RAGEvaluationCaseCreate

DB_URL = os.getenv("TEST_EVAL_DB_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="requires disposable PostgreSQL")


@pytest.mark.asyncio
async def test_only_validated_current_documents_from_same_tenant_can_be_expected():
    url = make_url(DB_URL)
    if not url.database or not url.database.startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    engine = create_async_engine(DB_URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    schemas = ["evaltest_" + uuid.uuid4().hex for _ in range(2)]
    doc_a, doc_b, stale = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    class Tenant:
        def __init__(self, schema):
            self.schema = schema

        @asynccontextmanager
        async def db_session(self):
            async with sessions() as session:
                async with session.begin():
                    await session.execute(text(f'SET LOCAL search_path TO "{self.schema}", public'))
                    yield session

    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TYPE public.kbdocumentstatus AS ENUM ('indexed')"))
            for schema in schemas:
                await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
                await conn.execute(
                    text(f"""CREATE TABLE "{schema}".kb_documents (
                    id uuid PRIMARY KEY, status public.kbdocumentstatus NOT NULL, validated_at timestamptz,
                    validated_by uuid, active_index_version integer, expires_at date
                )""")
                )
                await conn.execute(
                    text(f"""CREATE TABLE "{schema}".rag_evaluation_cases (
                    id uuid PRIMARY KEY, query text NOT NULL, language varchar(5) NOT NULL,
                    expected_document_ids jsonb NOT NULL, expects_abstention boolean NOT NULL,
                    is_active boolean NOT NULL DEFAULT true, human_faithfulness boolean,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now()
                )""")
                )
            for schema, ident in zip(schemas, (doc_a, doc_b), strict=True):
                await conn.execute(
                    text(f"""INSERT INTO "{schema}".kb_documents
                    VALUES (:id, 'indexed', now(), :validator, 1, NULL)"""),
                    {"id": ident, "validator": uuid.uuid4()},
                )
            await conn.execute(
                text(f"""INSERT INTO "{schemas[0]}".kb_documents
                VALUES (:id, 'indexed', now(), :validator, 1, CURRENT_DATE - 1)"""),
                {"id": stale, "validator": uuid.uuid4()},
            )

        tenant = Tenant(schemas[0])
        for ident in (doc_b, stale, uuid.uuid4()):
            with pytest.raises(HTTPException) as error:
                await create_case(
                    RAGEvaluationCaseCreate(query="Question", expected_document_ids=[ident]),
                    tenant,
                    SimpleNamespace(),
                )
            assert error.value.status_code == 422
        case = await create_case(
            RAGEvaluationCaseCreate(query="  Question  ", expected_document_ids=[doc_a]),
            tenant,
            SimpleNamespace(),
        )
        assert case.query == "Question" and case.expected_document_ids == [str(doc_a)]
    finally:
        async with engine.begin() as conn:
            for schema in schemas:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await conn.execute(text("DROP TYPE IF EXISTS public.kbdocumentstatus"))
        await engine.dispose()
