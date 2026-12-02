"""Validate aggregation of partial, failed and unclassified experiments."""

import importlib.util
import json
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).with_name("summarize-response-evaluation.py")
spec = importlib.util.spec_from_file_location(
    "response_evaluation_summary", MODULE_PATH
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_partial_results_do_not_become_successes_or_leak_error_text():
    rows = [
        {
            "id": "a",
            "condition": "baseline",
            "error": None,
            "response": "answer",
            "seconds": 1,
        },
        {
            "id": "b",
            "condition": "baseline",
            "error": "intent_detector: private-text",
            "seconds": 4,
        },
        {"id": "c", "condition": "baseline", "exception": "SecretException"},
        {"id": "d", "condition": "baseline", "response": "unconfirmed"},
        {"id": "e", "condition": "baseline", "error": None, "response": ""},
        {"id": "f", "condition": "baseline", "skipped_reason": "budget"},
    ]
    summary = module.summarize(rows)["baseline"]
    assert summary["outcomes"] == {
        "no_error_reported": 1,
        "technical_error": 2,
        "outcome_unknown": 2,
        "not_attempted": 1,
    }
    assert summary["error_components"] == {"intent_detector": 1, "exception": 1}
    assert summary["missing_durations"]["technical_error"] == 1
    assert summary["duration_samples"]["technical_error"]["median_seconds"] == 4
    assert "private-text" not in json.dumps(summary)
    assert "SecretException" not in json.dumps(summary)
    assert "answer" not in json.dumps(summary)


def test_separate_conditions_and_nearest_rank_p95():
    rows = [
        {"id": str(i), "condition": "a", "error": None, "answer": "ok", "seconds": i}
        for i in range(1, 21)
    ]
    rows.append(
        {"id": "1", "condition": "b", "error": None, "answer": "ok", "seconds": 2}
    )
    result = module.summarize(rows)
    assert (
        result["a"]["duration_samples"]["no_error_reported"]["median_seconds"] == 10.5
    )
    assert result["a"]["duration_samples"]["no_error_reported"]["p95_seconds"] == 19
    assert result["b"]["cases"] == 1


@pytest.mark.parametrize("seconds", [-1, float("nan"), float("inf"), "10", True])
def test_invalid_duration_rejected(seconds):
    with pytest.raises(ValueError, match="duration"):
        module.summarize(
            [
                {
                    "id": "a",
                    "condition": "x",
                    "error": None,
                    "answer": "ok",
                    "seconds": seconds,
                }
            ]
        )


def test_duplicate_case_condition_rejected():
    row = {"id": "a", "condition": "x", "error": None, "answer": "ok"}
    with pytest.raises(ValueError, match="Duplicate"):
        module.summarize([row, row])
