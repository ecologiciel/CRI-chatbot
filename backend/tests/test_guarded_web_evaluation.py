"""No provider calls: verify the web graph adapter with a fake callable."""

import asyncio

import pytest

from app.core import evaluation_telemetry
from app.services.rag.guarded_web_evaluation import run_guarded_web_evaluation


async def capture():
    return {"schema_version": 1, "point_count": 1,
            "chunks_sha256": "a" * 64, "points_sha256": "b" * 64}


def test_web_graph_receives_explicit_context_and_sources_are_preserved():
    calls = []
    tenant = object()

    async def graph(actual_tenant, **kwargs):
        calls.append((actual_tenant, kwargs))
        return {"error": None, "response": "fixture response", "sources": [{"document_id": "fixture"}]}

    result = asyncio.run(run_guarded_web_evaluation(
        [{"id": "a", "question": "Synthetic question?"}], tenant, capture,
        condition="baseline", graph=graph))
    assert calls[0][0] is tenant
    assert calls[0][1]["channel"] == "web" and calls[0][1]["tracking_available"] is False
    row = result["results"][0]
    assert row["error"] is None and row["response"] == "fixture response"
    assert row["sources"] == [{"document_id": "fixture"}]


@pytest.mark.parametrize("failure", ["error", "exception", "missing_error", "empty_response"])
def test_error_or_unknown_stops_subsequent_provider_calls(failure):
    calls = []

    async def graph(*args, **kwargs):
        calls.append(1)
        if failure == "exception":
            raise RuntimeError("private provider detail")
        if failure == "error":
            return {"error": "private provider detail", "response": "fallback"}
        if failure == "missing_error":
            return {"response": "unknown"}
        return {"error": None, "response": ""}

    result = asyncio.run(run_guarded_web_evaluation(
        [{"id": "a", "question": "one"}, {"id": "b", "question": "two"}],
        object(), capture, condition="candidate", graph=graph))
    assert len(calls) == 1
    first, second = result["results"]
    assert second["not_attempted"] is True
    assert "private provider detail" not in str(result)
    if failure in {"missing_error", "empty_response"}:
        assert "error" not in first
    else:
        assert first["error"] in {"graph_error", "graph_exception"}


@pytest.mark.parametrize("cases", [[], [{"id": "a", "question": " "}],
                                   [{"id": str(i), "question": "x"} for i in range(11)]])
def test_invalid_batches_never_call_graph(cases):
    async def forbidden(*args, **kwargs):
        raise AssertionError("graph must not be called")

    with pytest.raises(ValueError):
        asyncio.run(run_guarded_web_evaluation(cases, object(), capture, condition="baseline", graph=forbidden))


def test_graph_cancellation_is_not_recorded_as_an_error():
    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_guarded_web_evaluation([{"id": "a", "question": "one"}], object(), capture,
                                               condition="baseline", graph=cancelled))


def test_attempt_records_sanitized_provider_status_and_stops():
    async def graph(*args, **kwargs):
        evaluation_telemetry.processor(None, "error", {"event": "gemini_error", "provider_status": 429,
                                                       "error": "private provider detail"})
        return {"error": "private provider detail", "response": "fallback"}

    result = asyncio.run(run_guarded_web_evaluation(
        [{"id": "a", "question": "one"}, {"id": "b", "question": "two"}],
        object(), capture, condition="baseline", graph=graph))
    assert result["results"][0]["telemetry"]["provider_statuses"] == {"429": 1}
    assert result["results"][1]["not_attempted"] is True
    assert "private provider detail" not in str(result)
