"""Synthetic PostgreSQL/Qdrant views; no live institution data."""

import asyncio
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

path = Path(__file__).parents[1] / "app/services/rag/evaluation_context_snapshot.py"
spec = importlib.util.spec_from_file_location("evaluation_context_snapshot", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class FakeRecord:
    def __init__(self, point_id, vector):
        self.point_id = point_id
        self.vector = vector

    def model_dump(self, *, mode):
        assert mode == "json"
        return {"id": self.point_id, "vector": self.vector, "payload": {"language": "fr"}}


class FakeRetrieval:
    def __init__(self):
        self.ids = ["b", "a"]
        self.content = {"a": {"content": "private alpha"}, "b": {"content": "private beta"}}

    async def _published_point_ids(self, tenant):
        return list(self.ids)

    async def _load_published_chunks(self, tenant, ids):
        return {key: self.content[key] for key in ids if key in self.content}


class FakeQdrant:
    def __init__(self):
        self.vectors = {"a": [0.2], "b": [0.1]}

    async def retrieve(self, *, collection_name, ids, with_payload, with_vectors):
        assert collection_name == "kb_fixture" and with_payload and with_vectors
        return [FakeRecord(key, self.vectors[key]) for key in reversed(ids) if key in self.vectors]


def capture(retrieval, qdrant):
    return asyncio.run(module.capture_retrieval_context(
        retrieval, SimpleNamespace(qdrant_collection="kb_fixture"), qdrant))


def test_stable_snapshot_does_not_expose_text_or_vectors():
    retrieval, qdrant = FakeRetrieval(), FakeQdrant()
    first = capture(retrieval, qdrant)
    retrieval.ids.reverse()
    assert first == capture(retrieval, qdrant)
    assert first["point_count"] == 2
    assert "private alpha" not in json.dumps(first)
    assert "0.2" not in json.dumps(first)
    qdrant.vectors["a"] = [0.3]
    changed = capture(retrieval, qdrant)
    assert first["chunks_sha256"] == changed["chunks_sha256"]
    assert first["points_sha256"] != changed["points_sha256"]


@pytest.mark.parametrize("fault", ["empty", "duplicate", "missing_chunk", "missing_point", "missing_vector"])
def test_fails_closed_on_incomplete_snapshot(fault):
    retrieval, qdrant = FakeRetrieval(), FakeQdrant()
    if fault == "empty":
        retrieval.ids = []
    elif fault == "duplicate":
        retrieval.ids = ["a", "a"]
    elif fault == "missing_chunk":
        del retrieval.content["a"]
    elif fault == "missing_point":
        del qdrant.vectors["a"]
    else:
        qdrant.vectors["a"] = None
    with pytest.raises(ValueError):
        capture(retrieval, qdrant)


def test_detects_mutation_between_reads():
    retrieval, qdrant = FakeRetrieval(), FakeQdrant()
    initial = qdrant.retrieve
    calls = 0

    async def changing(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            qdrant.vectors["a"] = [0.9]
        return await initial(**kwargs)

    qdrant.retrieve = changing
    with pytest.raises(ValueError, match="changed during capture"):
        capture(retrieval, qdrant)


@pytest.mark.skipif(os.environ.get("TEST_SNAPSHOT_QDRANT") != "1", reason="requires isolated Qdrant")
def test_snapshot_against_real_isolated_qdrant():
    from qdrant_client import AsyncQdrantClient, models

    async def run():
        client = AsyncQdrantClient(host="fixture-qdrant", port=6333, timeout=5)
        point_id = "34fcdcdc-1a4f-4e20-a742-341c85a75ec5"
        try:
            for attempt in range(30):
                try:
                    await client.get_collections()
                    break
                except Exception:
                    if attempt == 29:
                        raise
                    await asyncio.sleep(1)
            await client.create_collection("kb_fixture", vectors_config=models.VectorParams(
                size=2, distance=models.Distance.COSINE))
            await client.upsert("kb_fixture", points=[models.PointStruct(
                id=point_id, vector=[1.0, 0.0], payload={"label": "synthetic"})], wait=True)
            retrieval = FakeRetrieval()
            retrieval.ids = [point_id]
            retrieval.content = {point_id: {"content": "fixture secret"}}
            tenant = SimpleNamespace(qdrant_collection="kb_fixture")
            first = await module.capture_retrieval_context(retrieval, tenant, client)
            assert first["point_count"] == 1 and "fixture secret" not in json.dumps(first)
            await client.upsert("kb_fixture", points=[models.PointStruct(
                id=point_id, vector=[0.0, 1.0], payload={"label": "synthetic"})], wait=True)
            second = await module.capture_retrieval_context(retrieval, tenant, client)
            assert first["chunks_sha256"] == second["chunks_sha256"]
            assert first["points_sha256"] != second["points_sha256"]
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.skipif(os.environ.get("TEST_SNAPSHOT_DATABASE") != "1", reason="requires isolated databases")
def test_snapshot_with_real_published_postgres_rows_and_qdrant():
    from contextlib import asynccontextmanager

    from qdrant_client import AsyncQdrantClient, models
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.services.rag.retrieval import RetrievalService

    async def run():
        engine = create_async_engine("postgresql+asyncpg://fixture:fixture@fixture-postgres/snapshot_fixture")
        client = AsyncQdrantClient(host="fixture-qdrant", port=6333, timeout=5)
        point_id = "a78c5b85-5121-4b91-a915-f24792c0990e"
        try:
            for attempt in range(30):
                try:
                    async with engine.connect() as connection:
                        assert (await connection.execute(text("select current_database()"))).scalar() == "snapshot_fixture"
                    await client.get_collections()
                    break
                except Exception:
                    if attempt == 29:
                        raise
                    await asyncio.sleep(1)
            async with engine.begin() as connection:
                await connection.execute(text("CREATE SCHEMA tenant_fixture"))
                await connection.execute(text("CREATE TYPE public.kbdocumentstatus AS ENUM ('pending', 'pending_validation', 'indexing', 'indexed', 'rejected', 'expired', 'error')"))
                await connection.execute(text("""CREATE TABLE tenant_fixture.kb_documents (
                    id uuid PRIMARY KEY, title text NOT NULL, source_url text,
                    source_authority text, source_reference text, source_version text,
                    published_at date, validated_at timestamptz, validated_by uuid,
                    expires_at date, language text NOT NULL, status public.kbdocumentstatus NOT NULL,
                    active_index_version integer)"""))
                await connection.execute(text("""CREATE TABLE tenant_fixture.kb_chunks (
                    id uuid PRIMARY KEY, document_id uuid NOT NULL, content text NOT NULL,
                    chunk_index integer NOT NULL, index_version integer NOT NULL,
                    qdrant_point_id text, metadata jsonb)"""))
                await connection.execute(text("""INSERT INTO tenant_fixture.kb_documents VALUES
                  ('11111111-1111-4111-8111-111111111111', 'Synthetic guide', NULL,
                   'Synthetic authority', 'Synthetic ref', 'v1', CURRENT_DATE, now(),
                   'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', NULL, 'fr', 'indexed', 1),
                  ('22222222-2222-4222-8222-222222222222', 'Unapproved', NULL,
                   'Synthetic authority', 'Synthetic ref', 'v1', CURRENT_DATE, NULL,
                   NULL, NULL, 'fr', 'pending_validation', 1)"""))
                await connection.execute(text("""INSERT INTO tenant_fixture.kb_chunks VALUES
                  ('33333333-3333-4333-8333-333333333333', '11111111-1111-4111-8111-111111111111',
                   'Synthetic published passage', 0, 1, :point_id, '{}'),
                  ('44444444-4444-4444-8444-444444444444', '22222222-2222-4222-8222-222222222222',
                   'Unapproved passage', 0, 1, '7e56efce-09a5-4f3a-9913-a868755f461c', '{}')"""),
                  {"point_id": point_id})
            factory = async_sessionmaker(engine, expire_on_commit=False)

            class FixtureTenant:
                qdrant_collection = "kb_fixture_db"
                id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
                slug = "fixture"
                name = "Fixture"
                status = "active"

                @asynccontextmanager
                async def db_session(self):
                    async with factory() as session, session.begin():
                        await session.execute(text("SET LOCAL search_path TO tenant_fixture, public"))
                        yield session

            await client.create_collection("kb_fixture_db", vectors_config=models.VectorParams(
                size=2, distance=models.Distance.COSINE))
            await client.upsert("kb_fixture_db", points=[models.PointStruct(
                id=point_id, vector=[1.0, 0.0], payload={"label": "synthetic"})], wait=True)
            tenant = FixtureTenant()
            retrieval = RetrievalService.__new__(RetrievalService)
            before = await module.capture_retrieval_context(retrieval, tenant, client)
            assert before["point_count"] == 1
            assert "Synthetic published passage" not in json.dumps(before)
            async with engine.begin() as connection:
                await connection.execute(text("UPDATE tenant_fixture.kb_chunks SET content='Changed synthetic passage' WHERE qdrant_point_id=:point_id"), {"point_id": point_id})
            after = await module.capture_retrieval_context(retrieval, tenant, client)
            assert before["chunks_sha256"] != after["chunks_sha256"]
            assert before["points_sha256"] == after["points_sha256"]

            runner_path = Path(__file__).parents[1] / "app/services/rag/guarded_evaluation_runner.py"
            runner_spec = importlib.util.spec_from_file_location("guarded_evaluation_runner_fixture", runner_path)
            runner = importlib.util.module_from_spec(runner_spec)
            runner_spec.loader.exec_module(runner)
            observed = []

            async def capture():
                return await module.capture_retrieval_context(retrieval, tenant, client)

            async def stable_case(case):
                return {"status": "no_error_reported", "id": case["id"]}

            stable = await runner.run_guarded_cases([{"id": "a"}], capture, stable_case)
            assert len(stable["results"]) == 1

            async def mutate_during_case(case):
                observed.append(case["id"])
                await client.upsert("kb_fixture_db", points=[models.PointStruct(
                    id=point_id, vector=[0.0, 1.0], payload={"label": "synthetic"})], wait=True)
                return {"status": "synthetic"}

            with pytest.raises(ValueError, match="changed during evaluation"):
                await runner.run_guarded_cases([{"id": "a"}, {"id": "b"}], capture, mutate_during_case)
            assert observed == ["a"]

            from unittest.mock import patch

            from app.services.rag.guarded_web_evaluation import run_guarded_web_evaluation

            class FixtureGraph:
                async def ainvoke(self, state):
                    assert state["channel"] == "web" and state["query"] == "Synthetic question?"
                    state.update(response="Synthetic answer", sources=[{"document_id": "fixture"}], error=None)
                    return state

            with patch("app.services.orchestrator.graph.get_conversation_graph", return_value=FixtureGraph()):
                web_result = await run_guarded_web_evaluation(
                    [{"id": "a", "question": "Synthetic question?"}], tenant, capture,
                    condition="baseline")
            assert web_result["results"][0]["response"] == "Synthetic answer"
            assert web_result["results"][0]["sources"] == [{"document_id": "fixture"}]
        finally:
            await client.close()
            await engine.dispose()

    asyncio.run(run())
