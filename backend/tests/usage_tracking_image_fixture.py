"""Exercise AI usage accounting with synthetic clients in an offline image."""

import asyncio
import sys
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from app.core.exceptions import EmbeddingError, GeminiError
from app.core.tenant import TenantContext
from app.schemas.ai import EmbeddingRequest, GeminiRequest


async def main():
    mode = sys.argv[1]
    if mode not in ("api", "worker"):
        raise RuntimeError("unknown fixture mode")
    tenant = TenantContext(uuid.uuid4(), "fixture", "Fixture", "active", None)
    settings = MagicMock(
        gemini_api_key="synthetic",
        embedding_model="fixture-embedding",
        embedding_dimension=768,
        embedding_batch_size=100,
        gemini_model="fixture",
        gemini_fallback_model="",
        gemini_max_output_tokens=128,
        gemini_temperature=0.3,
        gemini_timeout=5.0,
    )
    client = MagicMock()
    response = MagicMock()
    response.embeddings = [MagicMock(values=[0.1] * 768)]
    response.usage_metadata = None
    client.aio.models.embed_content = AsyncMock(return_value=response)
    pipe = MagicMock()
    pipe.execute = AsyncMock(side_effect=RuntimeError("synthetic-secret"))
    redis = MagicMock()
    redis.pipeline.return_value = pipe
    with (
        patch("app.services.ai.embeddings.genai.Client", return_value=client),
        patch("app.services.ai.embeddings.get_redis", return_value=redis),
    ):
        from app.services.ai.embeddings import EmbeddingService

        service = EmbeddingService(settings)
        try:
            await service.embed(EmbeddingRequest(texts=["fixture"]), tenant)
            raise AssertionError("missing accounting error")
        except EmbeddingError as exc:
            assert "usage accounting unavailable" in str(exc) and "synthetic-secret" not in str(exc)
        assert client.aio.models.embed_content.await_count == 1
        pipe.execute.side_effect = None
        pipe.execute.return_value = [1, 1, True]
        successful = await service.embed(EmbeddingRequest(texts=["fixture"]), tenant)
        assert len(successful.embeddings) == 1
    if mode == "api":
        content = MagicMock(text="synthetic answer", usage_metadata=None)
        content.candidates = [MagicMock(finish_reason=MagicMock(name="STOP"))]
        content.candidates[0].finish_reason.name = "STOP"
        client.aio.models.generate_content = AsyncMock(return_value=content)
        pipe.execute.side_effect = RuntimeError("synthetic-secret")
        with (
            patch("app.services.ai.gemini.genai.Client", return_value=client),
            patch("app.services.ai.gemini.get_redis", return_value=redis),
        ):
            from app.services.ai.gemini import GeminiService

            service = GeminiService(settings)
            try:
                await service.generate(GeminiRequest(contents="fixture"), tenant)
                raise AssertionError("missing accounting error")
            except GeminiError as exc:
                assert "usage accounting unavailable" in str(exc) and "synthetic-secret" not in str(
                    exc
                )
            assert client.aio.models.generate_content.await_count == 1
            pipe.execute.side_effect = None
            answer = await service.generate(GeminiRequest(contents="fixture"), tenant)
            assert answer.text == "synthetic answer"
    print(f"PASS: {mode} synthetic accounting errors are distinct and not retried")


if __name__ == "__main__":
    asyncio.run(main())
