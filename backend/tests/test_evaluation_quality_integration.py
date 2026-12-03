"""Real generation/logger integration; model, tenant and evidence are fixtures."""

import pytest

from app.core import evaluation_telemetry as telemetry


@pytest.mark.asyncio
async def test_real_generation_records_masked_amount_guard_without_content():
    telemetry.install()
    from test_rag_generation import (
        TEST_TENANT,
        _make_gemini_response,
        _make_generation_service,
        _make_retrieval_result,
    )

    from app.schemas.rag import GenerationRequest, RetrievedChunk

    chunk = RetrievedChunk(chunk_id="fixture", document_id="fixture", content="Tarif 100 dirhams.",
                           score=0.9, metadata={"title": "Tarif", "language": "fr"})
    service, retrieval, model, _ = _make_generation_service()
    retrieval.retrieve.return_value = _make_retrieval_result(chunks=[chunk])
    model.generate.return_value = _make_gemini_response("La démarche est gratuite.")
    data, token = telemetry.start()
    try:
        answer = await service.generate(TEST_TENANT, GenerationRequest(query="Quel tarif ?", language="fr"))
    finally:
        captured = telemetry.stop(data, token)
    assert answer.confidence == 0
    assert captured["events"]["generation_masked_amount_abstention"] == 1
    assert captured["events"]["generation_claim_scope_abstention"] == 1
    assert "100 dirhams" not in str(captured)
    assert "gratuite" not in str(captured)
