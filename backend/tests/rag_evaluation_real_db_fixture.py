"""Run a synthetic evaluation against disposable PostgreSQL, without an AI provider."""

import asyncio
import os
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.exceptions import RetrievalError
from app.core.tenant import TenantContext
from app.services.rag.evaluation import (
    EVALUATION_SLOT_LOCK_NAMESPACE,
    EvaluationCapacityError,
    EvaluationInProgressError,
    EvaluationLockLostError,
    RAGEvaluationService,
)


async def main():
    url = os.environ["TEST_RAG_EVAL_DB_URL"]
    target = make_url(url)
    if target.host != "fixture-db" or target.database != "ragtest_evaluation":
        raise RuntimeError("Refusing non-fixture database")
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            for schema in ("tenant_alpha", "tenant_bravo"):
                await conn.execute(text(f"CREATE SCHEMA {schema}"))
                await conn.execute(
                    text(f"""CREATE TABLE {schema}.rag_evaluation_cases (
                    id uuid PRIMARY KEY, query text NOT NULL, language varchar(5) NOT NULL,
                    expected_document_ids jsonb NOT NULL, expects_abstention boolean NOT NULL,
                    is_active boolean NOT NULL, human_faithfulness boolean,
                    created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL)""")
                )
                await conn.execute(
                    text(f"""CREATE TABLE {schema}.rag_evaluation_runs (
                    id uuid PRIMARY KEY, case_count integer NOT NULL, metrics jsonb NOT NULL,
                    triggered_by uuid, created_at timestamptz NOT NULL DEFAULT now())""")
                )
                for i in range(5):
                    await conn.execute(
                        text(f"""INSERT INTO {schema}.rag_evaluation_cases
                        VALUES (:id, :query, 'fr', '[]'::jsonb, true, true, NULL,
                                now() + make_interval(secs => :i), now())"""),
                        {"id": uuid.uuid4(), "query": f"synthetic {i}", "i": i},
                    )

        @asynccontextmanager
        async def scoped(tenant):
            async with factory() as session:
                await session.execute(text(f"SET LOCAL search_path TO {tenant.db_schema}"))
                yield session
                await session.commit()

        alpha = TenantContext(uuid.uuid4(), "alpha", "Synthetic", "active", None)
        bravo = TenantContext(uuid.uuid4(), "bravo", "Synthetic", "active", None)
        started = asyncio.Event()
        blocked = True

        async def hold(tenant, _admin):
            if tenant.id == alpha.id and blocked:
                started.set()
                await asyncio.sleep(60)
            return tenant.slug

        service = RAGEvaluationService()
        with (
            patch.object(TenantContext, "db_session", scoped),
            patch.object(service, "_run_locked", side_effect=hold),
        ):
            first = asyncio.create_task(service.run(alpha, None))
            await asyncio.wait_for(started.wait(), timeout=5)
            try:
                await service.run(alpha, None)
                raise AssertionError("Concurrent run for same tenant was allowed")
            except EvaluationInProgressError:
                pass
            assert await service.run(bravo, None) == "bravo"
            first.cancel()
            try:
                await first
            except asyncio.CancelledError:
                pass
            blocked = False
            assert await service.run(alpha, None) == "alpha"
        print("PASS: concurrent run blocked per tenant; cancellation releases PostgreSQL lock")

        async with AsyncExitStack() as stack:
            held = []
            for slot in range(4):
                conn = await stack.enter_async_context(engine.connect())
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(:namespace, :slot)"),
                    {"namespace": EVALUATION_SLOT_LOCK_NAMESPACE, "slot": slot},
                )
                held.append(conn)
            with (
                patch.object(TenantContext, "db_session", scoped),
                patch.object(service, "_run_locked", new=AsyncMock(return_value="allowed")),
            ):
                try:
                    await service.run(alpha, None)
                    raise AssertionError("Global capacity was not enforced")
                except EvaluationCapacityError:
                    pass
                await held[0].rollback()
                assert await service.run(alpha, None) == "allowed"
        print("PASS: shared PostgreSQL slots reject and release global capacity")

        lock_lost_started = asyncio.Event()
        worker_cancelled = asyncio.Event()

        async def hold_until_connection_dies(tenant, _admin):
            lock_lost_started.set()
            try:
                await asyncio.sleep(60)
            finally:
                worker_cancelled.set()

        with (
            patch.object(TenantContext, "db_session", scoped),
            patch.object(service, "_run_locked", side_effect=hold_until_connection_dies),
            patch("app.services.rag.evaluation.LOCK_CHECK_INTERVAL_SECONDS", 0.05),
        ):
            first = asyncio.create_task(service.run(alpha, None))
            await asyncio.wait_for(lock_lost_started.wait(), timeout=5)
            async with engine.begin() as conn:
                pid = (
                    await conn.execute(
                        text("""SELECT pid FROM pg_locks
                    WHERE locktype='advisory' AND objsubid=1 AND granted AND database=(SELECT oid FROM pg_database
                    WHERE datname=current_database())""")
                    )
                ).scalar_one()
                await conn.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
            try:
                await asyncio.wait_for(first, timeout=5)
                raise AssertionError("Lost lock was not detected")
            except EvaluationLockLostError:
                pass
            assert worker_cancelled.is_set()
        print("PASS: terminated PostgreSQL lock session cancels the local evaluation")

        retriever = MagicMock()
        retriever.retrieve = AsyncMock(side_effect=RetrievalError("synthetic-private-error"))
        tenant = TenantContext(uuid.uuid4(), "alpha", "Synthetic", "active", None)
        with (
            patch.object(TenantContext, "db_session", scoped),
            patch("app.services.rag.evaluation.get_retrieval_service", return_value=retriever),
        ):
            run = await RAGEvaluationService().run(tenant, uuid.uuid4())
        assert retriever.retrieve.await_count == 3
        assert run.metrics["retrieval_failed_cases"] == 3
        assert run.metrics["not_attempted_cases"] == 2
        async with engine.connect() as conn:
            saved = (
                await conn.execute(text("SELECT metrics FROM tenant_alpha.rag_evaluation_runs"))
            ).scalar_one()
            other = (
                await conn.execute(text("SELECT count(*) FROM tenant_bravo.rag_evaluation_runs"))
            ).scalar_one()
        assert saved["retrieval_failed_cases"] == 3 and saved["not_attempted_cases"] == 2
        assert "synthetic-private-error" not in str(saved)
        assert other == 0

        async def blocked(*args, **kwargs):
            await asyncio.sleep(60)

        retriever.retrieve = AsyncMock(side_effect=blocked)
        with (
            patch.object(TenantContext, "db_session", scoped),
            patch("app.services.rag.evaluation.get_retrieval_service", return_value=retriever),
            patch("app.services.rag.evaluation.EVALUATION_BUDGET_SECONDS", 0.05),
        ):
            timed = await RAGEvaluationService().run(tenant, uuid.uuid4())
        assert retriever.retrieve.await_count == 1
        assert timed.metrics["case_results"][0]["skipped_reason"] == "retrieval_timeout"
        assert timed.metrics["not_attempted_cases"] == 4
        async with engine.connect() as conn:
            saved_timeout = (
                await conn.execute(
                    text("SELECT metrics FROM tenant_alpha.rag_evaluation_runs WHERE id=:id"),
                    {"id": timed.id},
                )
            ).scalar_one()
        assert saved_timeout["case_results"][1]["skipped_reason"] == "evaluation_time_limit"
        print("PASS: deadline timeout and unattempted cases persisted")
        second_started = asyncio.Event()

        async def interrupted(*args, **kwargs):
            if retriever.retrieve.await_count == 1:
                return SimpleNamespace(chunks=[], is_confident=False)
            second_started.set()
            await asyncio.sleep(60)

        retriever.retrieve = AsyncMock(side_effect=interrupted)
        with (
            patch.object(TenantContext, "db_session", scoped),
            patch("app.services.rag.evaluation.get_retrieval_service", return_value=retriever),
        ):
            task = asyncio.create_task(RAGEvaluationService().run(tenant, uuid.uuid4()))
            await asyncio.wait_for(second_started.wait(), timeout=5)
            task.cancel()
            try:
                await task
                raise AssertionError("Cancellation did not propagate")
            except asyncio.CancelledError:
                pass
        async with engine.connect() as conn:
            partial = (
                await conn.execute(
                    text("""SELECT metrics FROM tenant_alpha.rag_evaluation_runs
                WHERE metrics->>'status' = 'running'""")
                )
            ).scalar_one()
        assert partial["processed_cases"] == 1 and len(partial["case_results"]) == 1
        print("PASS: cancellation retained one committed result with incomplete status")
        # Exercise the real HTTP routes and response serialization while
        # explicitly replacing authentication and tenant resolution.
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient

        from app.api.v1.rag_evaluations import router
        from app.core.rbac import get_current_admin
        from app.core.tenant import get_current_tenant
        from app.schemas.auth import AdminTokenPayload

        http_app = FastAPI()
        http_app.include_router(router)
        identity = AdminTokenPayload(
            sub=str(uuid.uuid4()),
            role="admin_tenant",
            tenant_id=str(tenant.id),
            exp=9999999999,
            iat=0,
            jti="fixture",
            type="access",
        )
        http_app.dependency_overrides[get_current_admin] = lambda: identity
        http_app.dependency_overrides[get_current_tenant] = lambda: tenant
        retriever.retrieve = AsyncMock(side_effect=RetrievalError("fixture error"))
        with (
            patch.object(TenantContext, "db_session", scoped),
            patch("app.services.rag.evaluation.get_retrieval_service", return_value=retriever),
        ):
            async with AsyncClient(
                transport=ASGITransport(app=http_app), base_url="http://fixture"
            ) as client:
                response = await client.post("/kb/evaluations/runs")
                assert response.status_code == 201, response.text
                assert response.json()["metrics"]["retrieval_failed_cases"] == 3
                listed = await client.get("/kb/evaluations/runs")
                assert listed.status_code == 200
                assert any(item["metrics"].get("status") == "running" for item in listed.json())
                assert any(item["id"] == response.json()["id"] for item in listed.json())
                http_started = asyncio.Event()

                async def wait_for_cancel(*args, **kwargs):
                    http_started.set()
                    await asyncio.sleep(60)

                retriever.retrieve = AsyncMock(side_effect=wait_for_cancel)
                first_http = asyncio.create_task(client.post("/kb/evaluations/runs"))
                await asyncio.wait_for(http_started.wait(), timeout=5)
                conflict = await client.post("/kb/evaluations/runs")
                assert conflict.status_code == 409
                first_http.cancel()
                try:
                    await first_http
                except asyncio.CancelledError:
                    pass
        print("PASS: HTTP run and listing serialize partial outcomes; authentication overridden")
        print(
            "PASS: PostgreSQL persisted partial results in the correct tenant; provider simulated"
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
