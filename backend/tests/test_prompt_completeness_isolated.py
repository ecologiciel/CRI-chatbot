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
