"""Audit fake review rows without inventing human judgments."""

import importlib.util
import json
from pathlib import Path

import pytest

path = Path(__file__).with_name("audit-human-review.py")
spec = importlib.util.spec_from_file_location("audit_human_review", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def sample(**updates):
    row = {"id": "a", "condition": "baseline", "langue": "ar",
           "reponse_chatbot": "private answer", "sources_retournees": "[]",
           "erreur_technique": "provider detail", "decision_humaine": "",
           "relecteur": "", "date_validation": ""}
    row.update(updates)
    return row


def test_reports_error_response_and_pending_review_without_content():
    report = module.audit([sample()])
    assert report["rows"] == 1 and report["arabic_rows"] == 1
    assert report["technical_error_field_filled"] == report["error_field_and_answer_filled"] == 1
    assert report["no_human_decision"] == report["source_field_empty"] == 1
    assert report["all_review_fields_filled"] == 0
    assert "private answer" not in json.dumps(report)
    assert "provider detail" not in json.dumps(report)


def test_filled_fields_are_not_a_claim_of_correctness():
    report = module.audit([sample(erreur_technique="", decision_humaine="validé",
                                  relecteur="someone", date_validation="2026-01-01")])
    assert report["all_review_fields_filled"] == 1
    assert "do not prove correctness" in report["notice"]


def test_partial_reviews_duplicates_and_formula_like_cells_are_counted():
    report = module.audit([sample(decision_humaine="à revoir", reponse_chatbot=" =1+1"), sample()])
    assert report["duplicate_identifiers"] == 1
    assert report["review_fields_incomplete"] == 1
    assert report["formula_like_cells"] == 1


def test_missing_columns_or_identifiers_are_rejected():
    incomplete = sample()
    del incomplete["date_validation"]
    with pytest.raises(ValueError):
        module.audit([incomplete])
    with pytest.raises(ValueError):
        module.audit([sample(id=" ")])
