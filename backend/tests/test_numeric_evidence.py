import json
from fractions import Fraction
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.schemas.ai import GeminiResponse
from app.schemas.rag import GenerationRequest, RetrievedChunk
from app.services.rag.generation import GenerationService
from app.services.rag.numeric_evidence import format_rounded, validate_numeric_answer


def _chunk(text, number=1):
    return RetrievedChunk(
        f"point-{number}",
        f"document-{number}",
        text,
        0.8,
        {"title": "Exemple chiffré 2024", "page_numbers": [number]},
    )


def _operand(value, unit, excerpt, passage=1):
    return {"passage": passage, "excerpt": excerpt, "value": value, "unit": unit}


def _plan(operation, *operands):
    return json.dumps({"operation": operation, "operands": operands})


def test_compute_exact_percentage_from_two_documents():
    first = "Total refusé : 12,5 tonnes."
    second = "Total contrôlé : 400 tonnes."
    result = validate_numeric_answer(
        _plan("percent", _operand("12,5", "tonnes", first), _operand("400", "tonnes", second, 2)),
        "Quel pourcentage des tonnages a été refusé en 2024 ? Arrondis à deux décimales.",
        [_chunk(first), _chunk(second, 2)],
    )
    assert result.text.endswith("= 3,13 %.")
    assert [c.chunk_id for c in result.chunks] == ["point-1", "point-2"]
    assert result.passages["document-2"][0]["page_numbers"] == [2]
    assert format_rounded(Fraction(-1, 8), 2) == "-0,13"


def test_excerpt_preserves_the_fact_when_the_model_only_quotes_the_number_and_unit():
    first = "Suspension de l’agrément de 69 établissements"
    second = "Retrait de l’agrément de 88 établissements"
    result = validate_numeric_answer(
        _plan(
            "difference",
            _operand("69", "établissements", "69 établissements"),
            _operand("88", "établissements", "88 établissements"),
        ),
        "Quel écart entre les établissements suspendus et les retraits ?",
        [_chunk(f"Quelques faits : ✓ {first} ; ✓ {second}.")],
    )
    assert result.text == "|69 établissements [1] − 88 établissements [2]| = 19 établissements."
    assert [p["excerpt"] for p in result.passages["document-1"]] == [f"{first} ;", f"{second}."]


@pytest.mark.parametrize(
    ("query", "value", "unit", "excerpt"),
    [
        ("Combien de lots ont été refusés ?", "5 760", "tonnes", "5 760 tonnes"),
        ("Combien de tonnes ont été refusées ?", "760", "tonnes", "760 tonnes"),
        ("Combien de tonnes ont été refusées en 2025 ?", "5 760", "tonnes", "5 760 tonnes"),
        ("Combien de tonnes ont été refusées ?", "5 761", "tonnes", "5 761 tonnes"),
        ("Calcule l’écart entre les tonnages.", "5 760", "tonnes", "5 760 tonnes"),
    ],
)
def test_wrong_unit_truncated_number_period_and_quote_are_rejected(query, value, unit, excerpt):
    assert (
        validate_numeric_answer(
            _plan("read", _operand(value, unit, excerpt)),
            query,
            [_chunk("Le bilan indique 5 760 tonnes.")],
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [True, False])
async def test_generation_returns_only_verified_evidence(valid):
    quote = "Le bilan indique 234 certificats."
    answer = _plan("read", _operand("234", "certificats", quote)) if valid else "99 certificats"
    response = GeminiResponse(
        text=answer,
        model="test",
        input_tokens=1,
        output_tokens=1,
        total_tokens=2,
        latency_ms=1,
    )
    with (
        patch("app.services.rag.generation.get_gemini_service") as get_gemini,
        patch("app.services.rag.generation.get_retrieval_service"),
        patch("app.services.rag.generation.get_language_service"),
    ):
        get_gemini.return_value.generate = AsyncMock(return_value=response)
        service = GenerationService()
        result = await service.generate(
            SimpleNamespace(slug="onssa"),
            GenerationRequest(
                query="Combien de certificats ont été délivrés ?",
                language="fr",
                chunks=[_chunk(quote), _chunk("Documentation générale", 2)],
                verify_numbers=True,
            ),
        )
        request = get_gemini.return_value.generate.await_args.args[0]
        assert "Passage 1" in request.contents
    if valid:
        assert result.answer == "234 certificats [1]."
        assert result.chunk_ids == ["point-1"]
        [source] = result.sources
        assert source["passages"][0]["excerpt"] == quote
    else:
        assert "Je ne trouve pas de donnée vérifiable" in result.answer
        assert result.sources == []
