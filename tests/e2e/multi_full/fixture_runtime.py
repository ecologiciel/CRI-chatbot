"""Fixture-only provider and antivirus substitutes for the isolated E2E.

The Docker network must be internal. This module refuses the usual production
hosts and a non-fixture key; it is never imported by the application image.
"""
import os

if (
    os.environ.get("E2E_FIXTURE") != "1"
    or os.environ.get("POSTGRES_HOST") != "fixture-db"
    or os.environ.get("POSTGRES_DB") != "ragtest_multi_ui"
    or os.environ.get("REDIS_HOST") != "fixture-redis"
    or os.environ.get("MINIO_ENDPOINT") != "fixture-minio:9000"
    or os.environ.get("QDRANT_HOST") != "fixture-qdrant"
    or os.environ.get("GEMINI_API_KEY") != "fixture-key"
):
    raise RuntimeError("Refusing non-fixture environment")

from app.schemas.ai import GeminiResponse
import app.services.ai.gemini as gemini
import app.services.antivirus as antivirus
import app.services.guardrails.input_guard as guard
import app.services.orchestrator.intent as intent
import app.services.rag.generation as generation
import app.services.rag.ingestion as ingestion
import app.services.rag.retrieval as retrieval
import app.api.v1.kb as kb


class FixtureEmbeddings:
    async def embed_batch(self, texts, tenant):
        return [[0.1] * 768 for _ in texts]

    async def embed_single(self, text, tenant, **kwargs):
        return [0.1] * 768


class FixtureGemini:
    async def classify_intent(self, text, tenant):
        return "faq"

    async def generate_simple(self, prompt, tenant, system_prompt=None, **kwargs):
        return "fr"

    async def generate(self, request, tenant):
        text = "oui"
        if "POMME_ALPHA" in request.contents:
            text = "La réponse fictive est POMME_ALPHA."
        elif "POIRE_BETA" in request.contents:
            text = "La réponse fictive est POIRE_BETA."
        return GeminiResponse(text=text, input_tokens=1, output_tokens=1,
                              total_tokens=2, model="fixture", latency_ms=0)


async def fixture_scan(data):
    return None


async def fixture_enrich(self, texts, tenant):
    return [{} for _ in texts]


_embedding = FixtureEmbeddings()
_model = FixtureGemini()
gemini.get_gemini_service = lambda: _model
guard.get_gemini_service = lambda: _model
intent.get_gemini_service = lambda: _model
generation.get_gemini_service = lambda: _model
ingestion.get_gemini_service = lambda: _model
ingestion.get_embedding_service = lambda: _embedding
retrieval.get_embedding_service = lambda: _embedding
ingestion.IngestionService._enrich_metadata = fixture_enrich
antivirus.scan_document = fixture_scan
kb.scan_document = fixture_scan

from app.workers.ingestion import WorkerSettings as FixtureWorkerSettings

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000)
