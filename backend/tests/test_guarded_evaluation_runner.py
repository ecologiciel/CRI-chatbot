"""The experimental runner aborts incomplete or non-comparable series."""

import asyncio
import importlib.util
from pathlib import Path

import pytest

path = Path(__file__).parents[1] / "app/services/rag/guarded_evaluation_runner.py"
spec = importlib.util.spec_from_file_location("guarded_evaluation_runner", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def snapshot():
    return {"schema_version": 1, "point_count": 1,
            "chunks_sha256": "a" * 64, "points_sha256": "b" * 64}


def test_stable_run_records_all_cases_and_checks_each_boundary():
    observed, calls = [], []

    async def capture():
        calls.append(1)
        return snapshot()

    async def run_case(case):
        observed.append(case["id"])
        return {"status": "technical_error" if case["id"] == "b" else "no_error_reported"}

    result = asyncio.run(module.run_guarded_cases([{"id": "a"}, {"id": "b"}], capture, run_case))
    assert observed == ["a", "b"] and len(calls) == 3
    assert [item["result"]["status"] for item in result["results"]] == ["no_error_reported", "technical_error"]
    assert len(result["cases_sha256"]) == 64


def test_changed_index_stops_before_next_question():
    snapshots, observed = [snapshot(), {**snapshot(), "points_sha256": "c" * 64}], []

    async def capture():
        return snapshots.pop(0)

    async def run_case(case):
        observed.append(case["id"])
        return "synthetic"

    with pytest.raises(ValueError, match="changed during evaluation"):
        asyncio.run(module.run_guarded_cases([{"id": "a"}, {"id": "b"}], capture, run_case))
    assert observed == ["a"]


def test_changed_runtime_settings_stop_before_next_question():
    snapshots = [{**snapshot(), "runtime_sha256": "c" * 64},
                 {**snapshot(), "runtime_sha256": "d" * 64}]
    observed = []

    async def capture():
        return snapshots.pop(0)

    async def run_case(case):
        observed.append(case["id"])
        return "synthetic"

    with pytest.raises(ValueError, match="changed during evaluation"):
        asyncio.run(module.run_guarded_cases([{"id": "a"}, {"id": "b"}], capture, run_case))
    assert observed == ["a"]


def test_changed_source_fingerprint_stops_before_next_question():
    snapshots = [{**snapshot(), "implementation_sha256": "c" * 64},
                 {**snapshot(), "implementation_sha256": "d" * 64}]
    observed = []

    async def capture():
        return snapshots.pop(0)

    async def run_case(case):
        observed.append(case["id"])
        return "synthetic"

    with pytest.raises(ValueError, match="changed during evaluation"):
        asyncio.run(module.run_guarded_cases([{"id": "a"}, {"id": "b"}], capture, run_case))
    assert observed == ["a"]


def test_case_mutation_fails_closed():
    async def capture():
        return snapshot()

    async def mutate(case):
        case["question"] = "changed"

    original = [{"id": "a", "question": "original"}]
    with pytest.raises(ValueError, match="case changed"):
        asyncio.run(module.run_guarded_cases(original, capture, mutate))
    assert original[0]["question"] == "original"


@pytest.mark.parametrize("cases", [[], [{"id": "a"}, {"id": "a"}], [{"id": ""}]])
def test_invalid_cases_never_execute(cases):
    async def forbidden(*args):
        raise AssertionError("must not be called")

    with pytest.raises(ValueError):
        asyncio.run(module.run_guarded_cases(cases, forbidden, forbidden))


@pytest.mark.parametrize("bad", [{}, {**snapshot(), "point_count": 0},
                                  {**snapshot(), "chunks_sha256": "secret"}])
def test_invalid_snapshot_never_executes_case(bad):
    async def capture():
        return bad

    async def forbidden(_case):
        raise AssertionError("must not be called")

    with pytest.raises(ValueError, match="Invalid retrieval snapshot"):
        asyncio.run(module.run_guarded_cases([{"id": "a"}], capture, forbidden))


def test_cancellation_propagates_without_additional_capture():
    calls = []

    async def capture():
        calls.append(1)
        return snapshot()

    async def cancelled(_case):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(module.run_guarded_cases([{"id": "a"}], capture, cancelled))
    assert len(calls) == 1
