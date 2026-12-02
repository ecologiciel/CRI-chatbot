"""Measured, tenant-scoped RAG retrieval monitoring without deployment gates."""

from __future__ import annotations

import asyncio
import hashlib
import math
import statistics
import time
import uuid
from datetime import UTC, datetime

from sqlalchemy import select, text, update

from app.core.exceptions import RetrievalError
from app.core.tenant import TenantContext
from app.models.rag_evaluation import RAGEvaluationCase, RAGEvaluationRun
from app.services.guardrails.pii_masker import get_pii_masker
from app.services.rag.evaluation_documents import eligible_documents_query
from app.services.rag.retrieval import get_retrieval_service

MAX_CONSECUTIVE_RETRIEVAL_FAILURES = 3
RETRIEVAL_TIMEOUT_SECONDS = 35.0
EVALUATION_BUDGET_SECONDS = 80.0
LOCK_CHECK_INTERVAL_SECONDS = 1.0
LOCK_CHECK_TIMEOUT_SECONDS = 2.0
MAX_LOCAL_EVALUATIONS = 4
CAPACITY_WAIT_SECONDS = 0.1
GLOBAL_EVALUATION_SLOTS = 4
# Two-integer advisory locks have a distinct PostgreSQL namespace from the
# single-bigint lock used for each tenant.
EVALUATION_SLOT_LOCK_NAMESPACE = 1129466194


class EvaluationInProgressError(Exception):
    """Another evaluation is already running for this institution."""


class EvaluationLockLostError(Exception):
    """The database session holding the evaluation lock became unavailable."""


class EvaluationCapacityError(Exception):
    """This API process has no free evaluation slot."""


class RAGEvaluationService:
    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(MAX_LOCAL_EVALUATIONS)

    async def run(self, tenant: TenantContext, triggered_by: uuid.UUID | None) -> RAGEvaluationRun:
        # Each evaluation needs a dedicated lock connection as well as other
        # database connections; bound concurrency before acquiring either.
        try:
            await asyncio.wait_for(self._slots.acquire(), timeout=CAPACITY_WAIT_SECONDS)
        except TimeoutError:
            raise EvaluationCapacityError() from None
        try:
            return await self._run_with_lock(tenant, triggered_by)
        finally:
            self._slots.release()

    async def _run_with_lock(
        self, tenant: TenantContext, triggered_by: uuid.UUID | None
    ) -> RAGEvaluationRun:
        # Transaction-scoped advisory lock: PostgreSQL releases it on session
        # failure or cancellation, including across multiple API processes.
        digest = hashlib.blake2b(
            str(tenant.id).encode(), digest_size=8, person=b"rag-eval-lock"
        ).digest()
        key = int.from_bytes(digest, "big", signed=True)
        async with tenant.db_session() as lock_session:
            acquired = await lock_session.scalar(
                text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key}
            )
            if not acquired:
                raise EvaluationInProgressError()
            global_slot = False
            for slot in range(GLOBAL_EVALUATION_SLOTS):
                global_slot = await lock_session.scalar(
                    text("SELECT pg_try_advisory_xact_lock(:namespace, :slot)"),
                    {"namespace": EVALUATION_SLOT_LOCK_NAMESPACE, "slot": slot},
                )
                if global_slot:
                    break
            if not global_slot:
                raise EvaluationCapacityError()
            worker = asyncio.create_task(self._run_locked(tenant, triggered_by))
            try:
                while True:
                    done, _ = await asyncio.wait({worker}, timeout=LOCK_CHECK_INTERVAL_SECONDS)
                    if worker in done:
                        return worker.result()
                    try:
                        async with asyncio.timeout(LOCK_CHECK_TIMEOUT_SECONDS):
                            await lock_session.execute(text("SELECT 1"))
                    except Exception:
                        raise EvaluationLockLostError() from None
            finally:
                if not worker.done():
                    worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    async def _run_locked(
        self, tenant: TenantContext, triggered_by: uuid.UUID | None
    ) -> RAGEvaluationRun:
        async with tenant.db_session() as session:
            result = await session.execute(
                select(RAGEvaluationCase)
                .where(RAGEvaluationCase.is_active.is_(True))
                .order_by(RAGEvaluationCase.created_at, RAGEvaluationCase.id)
            )
            cases = list(result.scalars())
            expected_by_case = {}
            all_expected = set()
            for case in cases:
                try:
                    expected = {
                        uuid.UUID(str(value)) for value in (case.expected_document_ids or [])
                    }
                except (ValueError, TypeError, AttributeError):
                    expected = None
                expected_by_case[case.id] = expected
                if expected:
                    all_expected.update(expected)
            eligible_ids = set()
            if all_expected:
                result = await session.execute(eligible_documents_query(all_expected))
                eligible_ids = set(result.scalars())

        # Commit the run before external calls so a cancelled request leaves
        # an explicit incomplete record instead of silently losing all work.
        run = RAGEvaluationRun(
            id=uuid.uuid4(),
            case_count=len(cases),
            triggered_by=triggered_by,
            metrics={
                "mode": "monitoring_non_blocking",
                "status": "running",
                "processed_cases": 0,
                "case_results": [],
            },
        )
        async with tenant.db_session() as session:
            session.add(run)
            await session.flush()
            await session.refresh(run)

        recall_at_3 = recall_at_5 = eligible_recall = citation_hits = abstention_hits = 0
        document_recall_at_3 = document_recall_at_5 = 0.0
        latencies: list[float] = []
        failed_latencies: list[float] = []
        consecutive_failures = 0
        not_attempted = 0
        invalid_labels = 0
        deadline = time.monotonic() + EVALUATION_BUDGET_SECONDS
        budget_exhausted = False
        case_results: list[dict] = []

        async def checkpoint() -> None:
            partial = {
                "mode": "monitoring_non_blocking",
                "status": "running",
                "processed_cases": len(case_results),
                "case_results": list(case_results),
            }
            async with tenant.db_session() as session:
                await session.execute(
                    update(RAGEvaluationRun)
                    .where(RAGEvaluationRun.id == run.id)
                    .values(metrics=partial)
                )

        for case in cases:
            expected = expected_by_case[case.id]
            if (
                expected is None
                or case.expects_abstention == bool(expected)
                or (expected and not expected.issubset(eligible_ids))
            ):
                invalid_labels += 1
                case_results.append(
                    {
                        "case_id": str(case.id),
                        "skipped_reason": "invalid_or_unavailable_labels",
                        "expected_document_rank": None,
                        "recall_evaluated": False,
                        "expects_abstention": case.expects_abstention,
                        "low_confidence": None,
                        "retrieved_document_ids": [],
                    }
                )
                await checkpoint()
                continue
            out_of_time = budget_exhausted or time.monotonic() >= deadline
            if consecutive_failures >= MAX_CONSECUTIVE_RETRIEVAL_FAILURES or out_of_time:
                not_attempted += 1
                case_results.append(
                    {
                        "case_id": str(case.id),
                        "skipped_reason": "evaluation_time_limit"
                        if out_of_time
                        else "retrieval_failure_limit",
                        "expected_document_rank": None,
                        "recall_evaluated": False,
                        "expects_abstention": case.expects_abstention,
                        "low_confidence": None,
                        "retrieved_document_ids": [],
                    }
                )
                await checkpoint()
                continue
            safe_query = get_pii_masker().mask(case.query).masked_text
            start = time.monotonic()
            remaining = max(0, deadline - start)
            budget_limits_request = remaining <= RETRIEVAL_TIMEOUT_SECONDS
            timeout_scope = asyncio.timeout(min(RETRIEVAL_TIMEOUT_SECONDS, remaining))
            try:
                async with timeout_scope:
                    retrieval = await get_retrieval_service().retrieve(
                        tenant,
                        safe_query,
                        language=case.language,
                        top_k=5,
                        allow_language_fallback=True,
                    )
            except (RetrievalError, TimeoutError) as exc:
                if (
                    isinstance(exc, TimeoutError)
                    and budget_limits_request
                    and timeout_scope.expired()
                ):
                    budget_exhausted = True
                consecutive_failures += 1
                elapsed = (time.monotonic() - start) * 1000
                failed_latencies.append(elapsed)
                case_results.append(
                    {
                        "case_id": str(case.id),
                        "skipped_reason": "retrieval_timeout"
                        if isinstance(exc, TimeoutError)
                        else "retrieval_error",
                        "retrieval_latency_ms": round(elapsed, 1),
                        "expected_document_rank": None,
                        "recall_evaluated": False,
                        "expects_abstention": case.expects_abstention,
                        "low_confidence": None,
                        "retrieved_document_ids": [],
                    }
                )
                await checkpoint()
                continue
            consecutive_failures = 0
            latencies.append((time.monotonic() - start) * 1000)
            expected_document_ids = {str(value) for value in expected}
            first_expected_rank = next(
                (
                    index
                    for index, chunk in enumerate(retrieval.chunks[:5], 1)
                    if chunk.document_id in expected_document_ids
                ),
                None,
            )
            matched_3: set[str] = set()
            matched_5: set[str] = set()
            if expected_document_ids and not case.expects_abstention:
                eligible_recall += 1
                matched_3 = expected_document_ids.intersection(
                    chunk.document_id for chunk in retrieval.chunks[:3]
                )
                matched_5 = expected_document_ids.intersection(
                    chunk.document_id for chunk in retrieval.chunks[:5]
                )
                recall_at_3 += int(bool(matched_3))
                recall_at_5 += int(bool(matched_5))
                document_recall_at_3 += len(matched_3) / len(expected_document_ids)
                document_recall_at_5 += len(matched_5) / len(expected_document_ids)
            citations = [
                chunk
                for chunk in retrieval.chunks
                if chunk.metadata.get("title")
                and chunk.metadata.get("source_reference")
                and chunk.metadata.get("source_version")
                and chunk.metadata.get("published_at")
            ]
            if citations:
                citation_hits += 1
            predicted_abstention = not retrieval.is_confident
            if predicted_abstention == case.expects_abstention:
                abstention_hits += 1
            case_results.append(
                {
                    "case_id": str(case.id),
                    "expected_document_rank": first_expected_rank,
                    "recall_evaluated": bool(expected_document_ids and not case.expects_abstention),
                    "expected_document_count": len(expected_document_ids),
                    "matched_expected_document_count_at_3": len(matched_3)
                    if expected_document_ids
                    else None,
                    "matched_expected_document_count_at_5": len(matched_5)
                    if expected_document_ids
                    else None,
                    "expects_abstention": case.expects_abstention,
                    "low_confidence": predicted_abstention,
                    "retrieved_document_ids": list(
                        dict.fromkeys(chunk.document_id for chunk in retrieval.chunks[:5])
                    ),
                }
            )
            await checkpoint()
        total = len(cases)
        evaluated = len(latencies)
        sorted_latencies = sorted(latencies)
        metrics = {
            "source_recall_at_3": round(recall_at_3 / eligible_recall, 4)
            if eligible_recall
            else None,
            "source_recall_at_5": round(recall_at_5 / eligible_recall, 4)
            if eligible_recall
            else None,
            # The historical keys above count cases with at least one hit.
            # These new keys distinguish that hit rate from macro recall of
            # all labelled documents; labels still require human review.
            "source_hit_rate_at_3": round(recall_at_3 / eligible_recall, 4)
            if eligible_recall
            else None,
            "source_hit_rate_at_5": round(recall_at_5 / eligible_recall, 4)
            if eligible_recall
            else None,
            "source_document_recall_at_3": round(document_recall_at_3 / eligible_recall, 4)
            if eligible_recall
            else None,
            "source_document_recall_at_5": round(document_recall_at_5 / eligible_recall, 4)
            if eligible_recall
            else None,
            "recall_evaluated_cases": eligible_recall,
            # This counts cases with at least one retrieved passage whose
            # provenance metadata is complete. It does not inspect answers.
            "citation_coverage": round(citation_hits / evaluated, 4) if evaluated else None,
            "answer_citation_accuracy": None,
            # This measures the confidence threshold only. Generation may
            # still answer with a warning, so it is not observed abstention.
            "confidence_abstention_proxy": round(abstention_hits / evaluated, 4)
            if evaluated
            else None,
            "evaluated_cases": evaluated,
            # Kept as all non-evaluated cases for compatibility with existing
            # consumers; the breakdown below distinguishes their causes.
            "skipped_cases": total - evaluated,
            "retrieval_failed_cases": len(failed_latencies),
            "invalid_label_cases": invalid_labels,
            "not_attempted_cases": not_attempted,
            "failed_retrieval_latency_p50_ms": round(statistics.median(failed_latencies), 1)
            if failed_latencies
            else None,
            # Retain the legacy key for consumers, but never report a proxy as
            # observed answer behaviour. This evaluator does not generate.
            "abstention_accuracy": None,
            "observed_abstention_cases": 0,
            "retrieval_latency_p50_ms": round(statistics.median(latencies), 1)
            if latencies
            else None,
            "retrieval_latency_p95_ms": (
                round(sorted_latencies[math.ceil(len(sorted_latencies) * 0.95) - 1], 1)
                if sorted_latencies
                else None
            ),
            "human_faithfulness_reviewed": sum(
                case.human_faithfulness is not None for case in cases
            ),
            "case_results": case_results,
            "mode": "monitoring_non_blocking",
            "status": "completed",
            "completed_at": datetime.now(UTC).isoformat(),
        }
        async with tenant.db_session() as session:
            await session.execute(
                update(RAGEvaluationRun)
                .where(RAGEvaluationRun.id == run.id)
                .values(metrics=metrics)
            )
        run.metrics = metrics
        return run


_service: RAGEvaluationService | None = None


def get_rag_evaluation_service() -> RAGEvaluationService:
    global _service
    if _service is None:
        _service = RAGEvaluationService()
    return _service
