"""Guarded pairs reject changes and never include response text in reports."""

import copy
import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("guarded_pairs", Path(__file__).with_name("compare-guarded-pairs.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def pair(number):
    def run(condition):
        return {"condition": condition, "tenant": "fixture", "cases_sha256": str(number) * 64,
                "retrieval_snapshot": {"schema_version": 1, "point_count": 1,
                                       "chunks_sha256": "b" * 64, "points_sha256": "c" * 64,
                                       "runtime_sha256": "d" * 64,
                                       "implementation_sha256": ("e" if condition == "baseline" else "f") * 64},
                "results": [{"id": f"fixture-{number}", "condition": condition, "error": None,
                             "response": "private fixture answer", "seconds": number}]}
    return run("baseline"), run("candidate")


def test_aggregates_pairs_without_sensitive_content_or_accuracy_claims():
    result = module.compare_pairs([pair(1), pair(2)])
    assert result["paired"]["present_in_both"] == 2
    assert result["paired"]["paired_no_error_timings"]["count"] == 2
    assert not result["implementation_files_match"]
    assert "private fixture answer" not in json.dumps(result)
    assert "No answer accuracy" in result["notice"]


@pytest.mark.parametrize("field", ["chunks_sha256", "points_sha256", "runtime_sha256", "implementation_sha256"])
def test_different_context_across_pairs_is_rejected(field):
    second = pair(2)
    second[0]["retrieval_snapshot"][field] = "a" * 64
    if field != "implementation_sha256":
        second[1]["retrieval_snapshot"][field] = "a" * 64
    with pytest.raises(ValueError):
        module.compare_pairs([pair(1), second])


def test_duplicate_and_mismatched_cases_are_rejected():
    first = pair(1)
    with pytest.raises(ValueError):
        module.compare_pairs([first, copy.deepcopy(first)])
    changed = pair(2)
    changed[1]["cases_sha256"] = "3" * 64
    with pytest.raises(ValueError):
        module.compare_pairs([first, changed])


def test_technical_errors_remain_errors_and_no_answer_is_exposed():
    first = pair(1)
    first[1]["results"][0].update(error="private error", response="private fallback")
    result = module.compare_pairs([first])
    assert result["paired"]["outcome_matrix"]["no_error_reported"]["technical_error"] == 1
    assert "private" not in json.dumps(result)


def test_invalid_pair_counts_rejected():
    with pytest.raises(ValueError):
        module.compare_pairs([])
    with pytest.raises(ValueError):
        module.compare_pairs([pair(1)] * 41)
