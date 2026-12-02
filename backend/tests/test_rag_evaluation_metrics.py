"""Evaluation metrics must distinguish answerable and abstention cases."""

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.schemas.rag_evaluation import RAGEvaluationRunResponse
from app.services.rag.evaluation import RAGEvaluationService


@pytest.mark.asyncio
async def test_local_capacity_rejects_excess_and_releases_cancelled_slot():
    from app.services.rag.evaluation import EvaluationCapacityError

    service = RAGEvaluationService()
    entered = 0
    all_entered = asyncio.Event()

    async def hold(*args):
        nonlocal entered
        entered += 1
        if entered == 4:
            all_entered.set()
        await asyncio.sleep(60)

    with (
        patch.object(service, "_run_with_lock", side_effect=hold),
        patch("app.services.rag.evaluation.CAPACITY_WAIT_SECONDS", 0.02),
    ):
        tasks = [asyncio.create_task(service.run(MagicMock(), None)) for _ in range(4)]
        try:
            await asyncio.wait_for(all_entered.wait(), 2)
            with pytest.raises(EvaluationCapacityError):
                await service.run(MagicMock(), None)
            tasks[0].cancel()
            await asyncio.gather(tasks[0], return_exceptions=True)
            replacement = asyncio.create_task(service.run(MagicMock(), None))
            tasks.append(replacement)
            for _ in range(20):
                if entered == 5:
                    break
                await asyncio.sleep(0.01)
            assert entered == 5
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_silent_lock_connection_timeout_cancels_local_work():
    from app.services.rag.evaluation import EvaluationLockLostError

    lock_session = AsyncMock()
    lock_session.__aenter__.return_value = lock_session
    lock_session.scalar.return_value = True

    async def stuck(*args, **kwargs):
        await asyncio.sleep(60)

    lock_session.execute.side_effect = stuck
    tenant = MagicMock()
    tenant.id = uuid.uuid4()
    tenant.db_session.return_value = lock_session
    cancelled = asyncio.Event()

    async def work(*args):
        try:
            await asyncio.sleep(60)
        finally:
            cancelled.set()

    service = RAGEvaluationService()
    with (
        patch.object(service, "_run_locked", side_effect=work),
        patch("app.services.rag.evaluation.LOCK_CHECK_INTERVAL_SECONDS", 0.01),
        patch("app.services.rag.evaluation.LOCK_CHECK_TIMEOUT_SECONDS", 0.02),
    ):
        with pytest.raises(EvaluationLockLostError):
            await service.run(tenant, None)
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_early_provider_timeout_does_not_exhaust_remaining_budget():
    cases = [
        SimpleNamespace(
            id=uuid.uuid4(),
            query=f"question {i}",
            language="fr",
            expected_document_ids=[],
            expects_abstention=True,
            human_faithfulness=None,
        )
        for i in range(2)
    ]
    result = MagicMock()
    result.scalars.return_value = cases
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.execute.return_value = result
    session.add = MagicMock()
    tenant = MagicMock()
    tenant.db_session.return_value = session
    retriever = MagicMock()
    retriever.retrieve = AsyncMock(
        side_effect=[
            TimeoutError("provider timeout"),
            SimpleNamespace(chunks=[], is_confident=False),
        ]
    )
    with (
        patch("app.services.rag.evaluation.get_retrieval_service", return_value=retriever),
        patch("app.services.rag.evaluation.EVALUATION_BUDGET_SECONDS", 1),
    ):
        run = await RAGEvaluationService().run(tenant, uuid.uuid4())
    assert retriever.retrieve.await_count == 2
    assert run.metrics["retrieval_failed_cases"] == 1
    assert run.metrics["evaluated_cases"] == 1
    assert run.metrics["not_attempted_cases"] == 0


@pytest.mark.asyncio
async def test_evaluation_deadline_records_timeout_and_does_not_try_remaining_cases():
    cases = [
        SimpleNamespace(
            id=uuid.uuid4(),
            query=f"question {i}",
            language="fr",
            expected_document_ids=[],
            expects_abstention=True,
            human_faithfulness=None,
        )
        for i in range(2)
    ]
    result = MagicMock()
    result.scalars.return_value = cases
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.execute.return_value = result
    session.add = MagicMock()
    tenant = MagicMock()
    tenant.db_session.return_value = session
    retriever = MagicMock()

    async def blocked(*args, **kwargs):
        await asyncio.sleep(60)

    retriever.retrieve = AsyncMock(side_effect=blocked)
    with (
        patch("app.services.rag.evaluation.get_retrieval_service", return_value=retriever),
        patch("app.services.rag.evaluation.EVALUATION_BUDGET_SECONDS", 0.02),
    ):
        run = await RAGEvaluationService().run(tenant, uuid.uuid4())
    assert retriever.retrieve.await_count == 1
    assert run.metrics["retrieval_failed_cases"] == 1
    assert run.metrics["not_attempted_cases"] == 1
    assert run.metrics["evaluated_cases"] == 0
    assert run.metrics["case_results"][0]["skipped_reason"] == "retrieval_timeout"
    assert run.metrics["case_results"][1]["skipped_reason"] == "evaluation_time_limit"


@pytest.mark.asyncio
async def test_external_cancellation_is_not_reported_as_retrieval_failure():
    case = SimpleNamespace(
        id=uuid.uuid4(),
        query="question",
        language="fr",
        expected_document_ids=[],
        expects_abstention=True,
        human_faithfulness=None,
    )
    result = MagicMock()
    result.scalars.return_value = [case]
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.execute.return_value = result
    session.add = MagicMock()
    tenant = MagicMock()
    tenant.db_session.return_value = session
    retriever = MagicMock()
    retriever.retrieve = AsyncMock(side_effect=asyncio.CancelledError())
    with patch("app.services.rag.evaluation.get_retrieval_service", return_value=retriever):
        with pytest.raises(asyncio.CancelledError):
            await RAGEvaluationService().run(tenant, uuid.uuid4())
    saved = session.add.call_args.args[0]
    assert saved.metrics["status"] == "running"
    assert saved.metrics["case_results"] == []


@pytest.mark.asyncio
async def test_evaluation_stops_after_three_consecutive_retrieval_errors():
    from app.core.exceptions import RetrievalError

    cases = [
        SimpleNamespace(
            id=uuid.uuid4(),
            query=f"question {i}",
            language="fr",
            expected_document_ids=[],
            expects_abstention=True,
            human_faithfulness=None,
        )
        for i in range(8)
    ]
    result = MagicMock()
    result.scalars.return_value = cases
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.execute.return_value = result
    session.add = MagicMock()
    tenant = MagicMock()
    tenant.db_session.return_value = session
    retriever = MagicMock()
    retriever.retrieve = AsyncMock(
        side_effect=[
            RetrievalError("first"),
            RetrievalError("second"),
            SimpleNamespace(chunks=[], is_confident=False),
            RetrievalError("third"),
            RetrievalError("fourth"),
            RetrievalError("fifth"),
        ]
    )
    with patch("app.services.rag.evaluation.get_retrieval_service", return_value=retriever):
        run = await RAGEvaluationService().run(tenant, uuid.uuid4())
    assert retriever.retrieve.await_count == 6
    assert run.metrics["evaluated_cases"] == 1
    assert run.metrics["retrieval_failed_cases"] == 5
    assert run.metrics["not_attempted_cases"] == 2
    assert run.metrics["invalid_label_cases"] == 0
    assert run.metrics["skipped_cases"] == 7
    assert [x["skipped_reason"] for x in run.metrics["case_results"][-2:]] == [
        "retrieval_failure_limit",
        "retrieval_failure_limit",
    ]


@pytest.mark.asyncio
async def test_retrieval_failure_is_recorded_and_does_not_count_as_wrong_answer():
    from app.core.exceptions import RetrievalError

    cases = [
        SimpleNamespace(
            id=uuid.uuid4(),
            query=f"question {i}",
            language="fr",
            expected_document_ids=[],
            expects_abstention=True,
            human_faithfulness=None,
        )
        for i in range(2)
    ]
    invalid = SimpleNamespace(
        id=uuid.uuid4(),
        query="invalid",
        language="fr",
        expected_document_ids=[],
        expects_abstention=False,
        human_faithfulness=None,
    )
    result = MagicMock()
    result.scalars.return_value = cases + [invalid]
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.execute.return_value = result
    session.add = MagicMock()
    tenant = MagicMock()
    tenant.db_session.return_value = session
    retriever = MagicMock()
    retriever.retrieve = AsyncMock(
        side_effect=[
            RetrievalError("sensitive error must not be stored"),
            SimpleNamespace(chunks=[], is_confident=False),
        ]
    )
    with patch("app.services.rag.evaluation.get_retrieval_service", return_value=retriever):
        run = await RAGEvaluationService().run(tenant, uuid.uuid4())
    assert run.case_count == 3
    assert run.metrics["evaluated_cases"] == 1
    assert run.metrics["retrieval_failed_cases"] == 1
    assert run.metrics["invalid_label_cases"] == 1
    assert run.metrics["skipped_cases"] == 2
    assert run.metrics["confidence_abstention_proxy"] == 1.0
    assert run.metrics["case_results"][0]["skipped_reason"] == "retrieval_error"
    assert run.metrics["failed_retrieval_latency_p50_ms"] >= 0
    assert "sensitive error" not in repr(run.metrics)
    assert retriever.retrieve.await_count == 2


def test_historical_retrieval_proxy_is_not_reported_as_observed_abstention():
    legacy = {
        "mode": "monitoring_non_blocking",
        "abstention_accuracy": 0.9,
        "confidence_abstention_proxy": 0.9,
    }
    run = RAGEvaluationRunResponse.model_validate(
        {
            "id": uuid.uuid4(),
            "case_count": 10,
            "metrics": legacy,
            "triggered_by": None,
            "created_at": datetime.now(UTC),
        }
    )
    assert run.metrics["abstention_accuracy"] is None
    assert run.metrics["confidence_abstention_proxy"] == 0.9
    assert run.metrics["observed_abstention_cases"] == 0
    assert run.metrics["answer_citation_accuracy"] is None
    assert legacy["abstention_accuracy"] == 0.9


@pytest.mark.asyncio
async def test_new_evaluation_cases_require_consistent_labels_and_tenant_documents():
    from fastapi import HTTPException

    from app.api.v1.rag_evaluations import create_case
    from app.schemas.rag_evaluation import RAGEvaluationCaseCreate

    doc_id = uuid.uuid4()
    tenant = MagicMock()
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.add = MagicMock()
    tenant.db_session.return_value = session

    for data in (
        RAGEvaluationCaseCreate(query="question"),
        RAGEvaluationCaseCreate(
            query="question", expects_abstention=True, expected_document_ids=[doc_id]
        ),
        RAGEvaluationCaseCreate(query="  ", expects_abstention=True),
        RAGEvaluationCaseCreate(query="question", expected_document_ids=[doc_id, doc_id]),
    ):
        with pytest.raises(HTTPException) as error:
            await create_case(data, tenant, MagicMock())
        assert error.value.status_code == 422
    session.add.assert_not_called()

    result = MagicMock()
    result.scalars.return_value = []
    session.execute.return_value = result
    data = RAGEvaluationCaseCreate(query="question", expected_document_ids=[doc_id])
    with pytest.raises(HTTPException) as error:
        await create_case(data, tenant, MagicMock())
    assert error.value.status_code == 422
    session.add.assert_not_called()

    result.scalars.return_value = [doc_id]
    case = await create_case(data, tenant, MagicMock())
    assert case.expected_document_ids == [str(doc_id)]
    session.add.assert_called_once_with(case)


@pytest.mark.asyncio
async def test_recall_denominator_excludes_abstentions_and_missing_labels():
    target = str(uuid.uuid4())
    cases = [
        SimpleNamespace(
            id=uuid.uuid4(),
            query="question 1",
            language="fr",
            expected_document_ids=[target],
            expects_abstention=False,
            human_faithfulness=True,
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            query="question 2",
            language="fr",
            expected_document_ids=[target],
            expects_abstention=False,
            human_faithfulness=None,
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            query="sans réponse",
            language="fr",
            expected_document_ids=[],
            expects_abstention=True,
            human_faithfulness=None,
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            query="sans étiquette",
            language="fr",
            expected_document_ids=[],
            expects_abstention=False,
            human_faithfulness=None,
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            query="document supprimé",
            language="fr",
            expected_document_ids=[str(uuid.uuid4())],
            expects_abstention=False,
            human_faithfulness=None,
        ),
    ]

    def chunk(doc_id, metadata=None):
        return SimpleNamespace(document_id=doc_id, metadata=metadata or {})

    provenance = {
        "title": "Guide",
        "source_reference": "ref",
        "source_version": "1",
        "published_at": "2026-01-01",
    }
    retriever = MagicMock()
    retriever.retrieve = AsyncMock(
        side_effect=[
            SimpleNamespace(
                chunks=[chunk("a"), chunk("b"), chunk("c"), chunk(target, provenance)],
                is_confident=True,
            ),
            SimpleNamespace(chunks=[chunk("other")], is_confident=False),
            SimpleNamespace(chunks=[], is_confident=False),
            SimpleNamespace(chunks=[], is_confident=False),
        ]
    )
    result = MagicMock()
    result.scalars.return_value = cases
    eligible = MagicMock()
    eligible.scalars.return_value = [uuid.UUID(target)]
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.execute.side_effect = [result, eligible] + [MagicMock()] * (len(cases) + 1)
    session.add = MagicMock()
    tenant = MagicMock()
    tenant.db_session.return_value = session
    with patch("app.services.rag.evaluation.get_retrieval_service", return_value=retriever):
        run = await RAGEvaluationService().run(tenant, uuid.uuid4())
    assert run.case_count == 5
    assert run.metrics["recall_evaluated_cases"] == 2
    assert run.metrics["source_recall_at_3"] == 0
    assert run.metrics["source_recall_at_5"] == 0.5
    assert run.metrics["abstention_accuracy"] is None
    assert run.metrics["observed_abstention_cases"] == 0
    assert run.metrics["answer_citation_accuracy"] is None
    assert run.metrics["confidence_abstention_proxy"] == 0.6667
    assert run.metrics["citation_coverage"] == 0.3333
    assert run.metrics["evaluated_cases"] == 3
    assert run.metrics["skipped_cases"] == 2
    assert run.metrics["human_faithfulness_reviewed"] == 1
    results = run.metrics["case_results"]
    assert results[0]["expected_document_rank"] == 4
    assert results[0]["case_id"] == str(cases[0].id)
    assert results[0]["retrieved_document_ids"] == ["a", "b", "c", target]
    assert results[1]["recall_evaluated"] is True
    assert results[1]["expected_document_rank"] is None
    assert results[2]["recall_evaluated"] is False
    assert results[2]["expects_abstention"] is True
    assert results[3]["recall_evaluated"] is False
    assert results[3]["skipped_reason"] == "invalid_or_unavailable_labels"
    assert results[4]["skipped_reason"] == "invalid_or_unavailable_labels"
    assert retriever.retrieve.await_count == 3
    assert run.metrics["retrieval_latency_p95_ms"] >= run.metrics["retrieval_latency_p50_ms"] >= 0
    assert all(call.kwargs["top_k"] == 5 for call in retriever.retrieve.await_args_list)


@pytest.mark.asyncio
async def test_delete_case_uses_tenant_session_and_handles_missing_case():
    from fastapi import HTTPException

    from app.api.v1.rag_evaluations import delete_case

    case = SimpleNamespace(id=uuid.uuid4())
    result = MagicMock()
    result.scalar_one_or_none.return_value = case
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.execute.return_value = result
    tenant = MagicMock()
    tenant.db_session.return_value = session

    response = await delete_case(case.id, tenant, MagicMock())
    assert response.status_code == 204
    session.delete.assert_awaited_once_with(case)

    result.scalar_one_or_none.return_value = None
    with pytest.raises(HTTPException) as exc:
        await delete_case(uuid.uuid4(), tenant, MagicMock())
    assert exc.value.status_code == 404
    session.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_hit_rate_distinguishes_partial_document_recall_and_deduplicates_chunks():
    first, second, third = (uuid.uuid4() for _ in range(3))
    cases = [
        SimpleNamespace(
            id=uuid.uuid4(),
            query="two sources",
            language="fr",
            expected_document_ids=[first, second],
            expects_abstention=False,
            human_faithfulness=None,
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            query="one source",
            language="fr",
            expected_document_ids=[third],
            expects_abstention=False,
            human_faithfulness=None,
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            query="no source",
            language="fr",
            expected_document_ids=[],
            expects_abstention=True,
            human_faithfulness=None,
        ),
    ]

    def chunk(doc):
        return SimpleNamespace(document_id=str(doc), metadata={})

    retriever = MagicMock()
    retriever.retrieve = AsyncMock(
        side_effect=[
            SimpleNamespace(
                chunks=[
                    chunk(first),
                    chunk(first),
                    chunk("other"),
                    chunk("another"),
                    chunk("other"),
                ],
                is_confident=True,
            ),
            SimpleNamespace(
                chunks=[chunk("other"), chunk("other"), chunk("other"), chunk(third)],
                is_confident=True,
            ),
            SimpleNamespace(chunks=[], is_confident=False),
        ]
    )
    case_result = MagicMock()
    case_result.scalars.return_value = cases
    eligible_result = MagicMock()
    eligible_result.scalars.return_value = [first, second, third]
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.execute.side_effect = [case_result, eligible_result] + [MagicMock()] * 4
    session.add = MagicMock()
    tenant = MagicMock()
    tenant.db_session.return_value = session
    with patch("app.services.rag.evaluation.get_retrieval_service", return_value=retriever):
        run = await RAGEvaluationService().run(tenant, uuid.uuid4())
    assert run.metrics["recall_evaluated_cases"] == 2
    assert run.metrics["source_hit_rate_at_3"] == 0.5
    assert run.metrics["source_hit_rate_at_5"] == 1.0
    assert run.metrics["source_recall_at_5"] == 1.0  # historical hit-rate key
    assert run.metrics["source_document_recall_at_3"] == 0.25
    assert run.metrics["source_document_recall_at_5"] == 0.75
    first_result, _, abstention_result = run.metrics["case_results"]
    assert first_result["expected_document_count"] == 2
    assert first_result["matched_expected_document_count_at_5"] == 1
    assert abstention_result["matched_expected_document_count_at_5"] is None
