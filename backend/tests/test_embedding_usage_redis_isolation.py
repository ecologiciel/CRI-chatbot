"""Accounting persists a completed batch across later errors, in isolated Redis."""

import os
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import pytest
import redis.asyncio as redis_async

from app.core.exceptions import EmbeddingError
from app.core.tenant import TenantContext
from app.schemas.ai import EmbeddingRequest
from app.services.ai.embeddings import EmbeddingService

URL = os.getenv("TEST_EMBEDDING_REDIS_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires explicitly disposable Redis")


@pytest.mark.asyncio
async def test_batches_recorded_on_partial_failure_and_separated_by_tenant():
    if urlsplit(URL).hostname != "fixture-redis":
        raise RuntimeError("Refusing Redis host other than disposable fixture-redis")
    redis = redis_async.from_url(URL, decode_responses=True)
    suffix = uuid.uuid4().hex[:12]
    tenants = [
        TenantContext(uuid.uuid4(), f"synthetic{x}{suffix}", "Fixture", "active", None)
        for x in ("a", "b")
    ]
    keys = [f"{tenant.redis_prefix}:ai:costs:{datetime.now(UTC):%Y-%m}" for tenant in tenants]
    settings = SimpleNamespace(
        gemini_api_key="synthetic",
        embedding_model="fixture-model",
        embedding_dimension=2,
        embedding_batch_size=2,
    )

    def response(n):
        return SimpleNamespace(
            embeddings=[SimpleNamespace(values=[0.1, 0.2]) for _ in range(n)], usage_metadata=None
        )

    try:
        with (
            patch("app.services.ai.embeddings.genai.Client"),
            patch("app.services.ai.embeddings.get_redis", return_value=redis),
        ):
            service = EmbeddingService(settings)
            service._client.aio.models.embed_content = AsyncMock(
                side_effect=[response(2), RuntimeError("synthetic")]
            )
            with pytest.raises(EmbeddingError):
                await service.embed(EmbeddingRequest(texts=["one", "two", "three"]), tenants[0])
            a = await redis.hgetall(keys[0])
            assert a["embedding_tokens"] == "2" and a["request_count"] == "1"
            assert await redis.exists(keys[1]) == 0
            service._client.aio.models.embed_content = AsyncMock(
                side_effect=[response(2), response(1)]
            )
            result = await service.embed(EmbeddingRequest(texts=["a", "b", "c"]), tenants[1])
            b = await redis.hgetall(keys[1])
            assert result.total_tokens == 3
            assert b["embedding_tokens"] == "3" and b["request_count"] == "2"
            assert await redis.hgetall(keys[0]) == a
            assert 0 < await redis.ttl(keys[0]) <= 90 * 86400
    finally:
        await redis.delete(*keys)
        await redis.aclose()
