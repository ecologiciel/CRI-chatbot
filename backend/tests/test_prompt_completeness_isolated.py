"""Verify candidate prompt selection without a provider or database."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest


@pytest.fixture
def prompts(monkeypatch):
    schema = ModuleType("app.schemas.rag")
    schema.ConversationTurn = object
    schema.RetrievedChunk = object
    monkeypatch.setitem(sys.modules, "app.schemas.rag", schema)
    path = Path(__file__).parents[1] / "app/services/rag/prompts.py"
    spec = importlib.util.spec_from_file_location("isolated_candidate_prompts", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.PromptTemplates


@pytest.mark.parametrize(("language", "evidence_word", "missing_word"), [
    ("fr", "chaque partie", "non précisés"),
    ("ar", "كل جزء", "لم توضحه"),
    ("en", "each part", "do not specify"),
])
def test_prompt_asks_for_answer_completeness_and_scoped_missing_information(
    prompts, language, evidence_word, missing_word,
):
    prompt = prompts.get_system_prompt(language)
    assert evidence_word in prompt and missing_word in prompt
    assert prompts.get_system_prompt("unknown") == prompts.get_system_prompt("fr")


def test_prompt_instructions_do_not_replace_existing_confidentiality_rules(prompts):
    for language in ("fr", "ar", "en"):
        text = prompts.get_system_prompt(language)
        assert "[EMAIL_1]" in text and "10." in text


@pytest.mark.parametrize(("language", "phrase"), [
    ("fr", "service, lieu ou contrôle"),
    ("ar", "مصلحة أو مكان أو مراقبة"),
    ("en", "service, location or control"),
])
def test_prompt_requests_precise_name_only_when_present_in_evidence(prompts, language, phrase):
    assert phrase in prompts.get_system_prompt(language)


@pytest.mark.parametrize(("language", "avoid_assumption", "sensitive_data"), [
    ("fr", "Ne suppose pas", "données personnelles"),
    ("ar", "لا تفترض", "بيانات شخصية"),
    ("en", "Do not assume", "personal data"),
])
def test_prompt_does_not_assume_unspecified_context_or_request_personal_data(
    prompts, language, avoid_assumption, sensitive_data,
):
    prompt = prompts.get_system_prompt(language)
    assert avoid_assumption in prompt and sensitive_data in prompt
