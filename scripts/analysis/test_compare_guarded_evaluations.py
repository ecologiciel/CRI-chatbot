"""Only comparable, guarded, synthetic trials are summarized."""

import copy
import importlib.util
import json
from pathlib import Path

import pytest

path = Path(__file__).with_name("compare-guarded-evaluations.py")
spec = importlib.util.spec_from_file_location("compare_guarded_evaluations", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def run(condition):
    return {"condition": condition, "tenant": "fixture", "cases_sha256": "a" * 64,
            "retrieval_snapshot": {"schema_version": 1, "point_count": 1,
                                   "chunks_sha256": "b" * 64, "points_sha256": "c" * 64,
                                   "runtime_sha256": "d" * 64, "implementation_sha256": "e" * 64},
            "results": [{"id": "case-1", "condition": condition, "error": None,
                         "response": "private answer", "seconds": 1.5}]}


def test_matching_context_counts_only_without_claiming_code_or_accuracy():
    report = module.compare(run("baseline"), run("candidate"))
    assert report["implementation_files_match"] is True
    assert report["paired"]["present_in_both"] == 1
    assert "private answer" not in json.dumps(report)
    assert "do not prove loaded code" in report["notice"]


def test_different_implementation_is_reported_but_not_inferred_better():
    candidate = run("candidate")
    candidate["retrieval_snapshot"]["implementation_sha256"] = "f" * 64
    assert module.compare(run("baseline"), candidate)["implementation_files_match"] is False


@pytest.mark.parametrize("field", ["chunks_sha256", "points_sha256", "runtime_sha256"])
def test_changed_context_is_not_comparable(field):
    candidate = run("candidate")
    candidate["retrieval_snapshot"][field] = "f" * 64
    with pytest.raises(ValueError):
        module.compare(run("baseline"), candidate)


def test_missing_implementation_or_different_questions_refused():
    candidate = run("candidate")
    del candidate["retrieval_snapshot"]["implementation_sha256"]
    with pytest.raises(ValueError):
        module.compare(run("baseline"), candidate)
    candidate = run("candidate")
    candidate["cases_sha256"] = "f" * 64
    with pytest.raises(ValueError):
        module.compare(run("baseline"), candidate)


def test_missing_or_duplicate_cases_refused():
    candidate = run("candidate")
    candidate["results"][0]["id"] = "other"
    with pytest.raises(ValueError):
        module.compare(run("baseline"), candidate)
    candidate = run("candidate")
    candidate["results"].append(copy.deepcopy(candidate["results"][0]))
    with pytest.raises(ValueError):
        module.compare(run("baseline"), candidate)


def test_duplicate_json_keys_rejected(tmp_path):
    path = tmp_path / "result.json"
    path.write_text('{"tenant":"x", "tenant":"y"}', encoding="utf-8")
    with pytest.raises(ValueError):
        module._read(path)


def test_diagnostics_distinguish_missing_data_and_retries_without_free_text():
    baseline, candidate = run("baseline"), run("candidate")
    baseline["results"][0]["telemetry"] = {"events": {"gemini_retry": 2},
                                            "provider_statuses": {"429": 2},
                                            "private": "secret fixture"}
    report = module.compare(baseline, candidate)
    assert report["diagnostics"]["baseline"]["provider_status_events"] == {"429": 2}
    assert report["diagnostics"]["baseline"]["event_counts"] == {"gemini_retry": 2}
    assert report["diagnostics"]["candidate"]["attempts_without_telemetry"] == 1
    assert "secret fixture" not in json.dumps(report)


def test_quality_guard_events_can_overlap_without_returning_answers():
    baseline, candidate = run("baseline"), run("candidate")
    candidate["results"][0]["telemetry"] = {
        "events": {"generation_masked_amount_abstention": 1, "generation_claim_scope_abstention": 1},
        "provider_statuses": {},
    }
    report = module.compare(baseline, candidate)
    diagnostics = report["diagnostics"]["candidate"]
    assert diagnostics["event_counts"]["generation_masked_amount_abstention"] == 1
    assert "overlap" in diagnostics["notice"]
    assert "private answer" not in json.dumps(report)


@pytest.mark.parametrize("counts", [{"429": True}, {"429": -1}, {"secret": 1}])
def test_invalid_diagnostic_counters_are_rejected(counts):
    baseline = run("baseline")
    baseline["results"][0]["telemetry"] = {"events": {}, "provider_statuses": counts}
    with pytest.raises(ValueError):
        module.compare(baseline, run("candidate"))
