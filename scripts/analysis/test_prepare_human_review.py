"""Synthetic review rows: no implicit validation and no sensitive text copied."""

import copy
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("human_review_index", Path(__file__).with_name("prepare-human-review.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def row(case="fr01", **overrides):
    result = {"id": case, "condition": "baseline", "langue": "fr", "sources_retournees": "source privée",
              "erreur_technique": "", "reference_a_verifier": "référence privée", "decision_humaine": "",
              "relecteur": "", "date_validation": "", "question": "question privée", "reponse_chatbot": "réponse privée"}
    return result | overrides


def test_prioritizes_missing_sources_and_excludes_technical_failures_from_factual_review():
    rows = [row(), row("v12", sources_retournees=""), row("ar01", langue="ar", erreur_technique="error")]
    result = module.build_index(rows)
    assert [item["ligne_grille"] for item in result] == [3, 2, 4]
    assert result[0]["source_absente"] == "oui" and result[0]["cas_signale"] == "oui"
    assert result[-1]["etat"] == "relancer" and result[-1]["relecture_arabophone"] == "oui"
    assert "privée" not in str(result)


def test_existing_decision_is_flagged_not_declared_valid():
    result = module.build_index([row(decision_humaine="À corriger")])
    assert result[0]["decision_presente"] == "oui" and result[0]["etat"] == "relecture_a_faire"


@pytest.mark.parametrize("change", [{"id": "=formula"}, {"condition": "=formula"}, {"langue": "=formula"}])
def test_invalid_metadata_and_formula_inputs_rejected(change):
    with pytest.raises(ValueError):
        module.build_index([row(**change)])


def test_duplicate_rows_and_missing_fields_rejected():
    item = row()
    with pytest.raises(ValueError):
        module.build_index([item, copy.deepcopy(item)])
    del item["erreur_technique"]
    with pytest.raises(ValueError):
        module.build_index([item])
