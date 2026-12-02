"""EmbeddingService — text embedding via Google Gemini Embedding with batch support.

Usage:
    service = get_embedding_service()
    response = await service.embed(request, tenant)
    vector = await service.embed_single("query text", tenant)
"""

from __future__ import annotations

import asyncio
import math
import time
from numbers import Real

import structlog
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from prometheus_client import Counter, Histogram
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from app.core.config import Settings, get_settings
from app.core.exceptions import EmbeddingError
from app.core.redis import get_redis
from app.core.tenant import TenantContext
from app.schemas.ai import EmbeddingRequest, EmbeddingResponse
from app.services.ai.provider_retry import _daily_request_quota_exhausted, _is_retryable
from app.services.ai.usage_tracking import USAGE_TRACKING_TIMEOUT_SECONDS, UsageAccountingError

logger = structlog.get_logger()

# Bound each batch, including its retry backoff; large documents may use several batches.
EMBEDDING_BATCH_TIMEOUT_SECONDS = 30.0

# ---------------------------------------------------------------------------
# Prometheus metrics
# ---------------------------------------------------------------------------
EMBEDDING_REQUESTS = Counter(
    "cri_embedding_requests_total",
    "Total embedding API requests",
    ["tenant", "model", "status"],
)
EMBEDDING_TOKENS = Counter(
    "cri_embedding_tokens_total",
    "Total tokens processed for embeddings",
    ["tenant", "model"],
)
EMBEDDING_LATENCY = Histogram(
    "cri_embedding_latency_seconds",
    "Embedding API call latency in seconds",
    ["tenant", "model"],
    buckets=[0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0],
)


def _retry_embedding(exc: BaseException) -> bool:
    """Retry transient provider/transport errors, not permanent daily quotas."""
    return _is_retryable(exc) and not _daily_request_quota_exhausted(exc)


def _log_retry(retry_state: object) -> None:
    """Log retry attempts via structlog."""
    logger.warning(
        "embedding_retry",
        attempt=getattr(retry_state, "attempt_number", "?"),
    )


class InvalidEmbeddingBatchError(ValueError):
    """The provider returned a different number of vectors than requested."""


class InvalidEmbeddingVectorError(ValueError):
    """The provider returned a malformed vector."""


class EmbeddingService:
    """Generate embeddings via Google Gemini Embedding.

    Supports batched embedding with automatic chunking when the input
    exceeds the configured batch size.

    Thread-safe, async-only. Created once at startup, shared across requests.
    """

    # TODO Phase 2: Local fallback via sentence-transformers + multilingual-e5-large

    def __init__(self, settings: Settings) -> None:
        self._client = genai.Client(api_key=settings.gemini_api_key)
        self._model = settings.embedding_model
        self._dimension = settings.embedding_dimension
        self._batch_size = settings.embedding_batch_size
        self._logger = logger.bind(service="embeddings")

    @retry(
        retry=retry_if_exception(_retry_embedding),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=4),
        before_sleep=_log_retry,
        reraise=True,
    )
    async def _embed_batch_internal(
        self,
        texts: list[str],
        task_type: str,
    ) -> tuple[list[list[float]], int]:
        """Embed a single batch (≤ batch_size texts). Returns (vectors, token_count).

        This is the low-level method with retry logic. Callers should use
        embed() or embed_batch() instead.
        """
        # This is a final pattern-based safeguard, not complete anonymity.
        from app.services.guardrails.pii_masker import get_pii_masker

        masker = get_pii_masker()
        texts = [masker.mask(text).masked_text for text in texts]
        config = types.EmbedContentConfig(
            task_type=task_type,
            output_dimensionality=self._dimension,
        )

        result = await self._client.aio.models.embed_content(
            model=self._model,
            contents=texts,
            config=config,
        )

        # Validate each provider batch before it can be combined with another.
        # Checking only the final total could hide one missing vector followed
        # by an extra vector and associate embeddings with the wrong documents.
        embeddings = result.embeddings
        if not isinstance(embeddings, list) or len(embeddings) != len(texts):
            raise InvalidEmbeddingBatchError("Embedding provider returned an invalid batch count")
        vectors = []
        for embedding in embeddings:
            values = embedding.values
            if (
                not isinstance(values, list)
                or len(values) != self._dimension
                or not all(
                    isinstance(value, Real) and not isinstance(value, bool) and math.isfinite(value)
                    for value in values
                )
            ):
                raise InvalidEmbeddingVectorError("Embedding provider returned an invalid vector")
            vectors.append(values)

        # Token count: use API metadata if available, else approximate
        token_count = 0
        if hasattr(result, "usage_metadata") and result.usage_metadata:
            token_count = getattr(result.usage_metadata, "prompt_token_count", 0) or 0
        if token_count == 0:
            # Rough approximation: ~1.3 tokens per word
            token_count = sum(len(t.split()) for t in texts)

        return vectors, token_count

    async def embed(
        self,
        request: EmbeddingRequest,
        tenant: TenantContext,
    ) -> EmbeddingResponse:
        """Generate embeddings for a list of texts.

        Automatically splits into sub-batches if len(texts) > batch_size.

        Args:
            request: Embedding request with texts and task_type.
            tenant: Current tenant context for cost tracking.

        Returns:
            EmbeddingResponse with embedding vectors and metadata.

        Raises:
            EmbeddingError: If the embedding API call fails.
        """
        start_time = time.monotonic()
        all_vectors: list[list[float]] = []
        total_tokens = 0

        try:
            # Split into sub-batches
            for i in range(0, len(request.texts), self._batch_size):
                batch = request.texts[i : i + self._batch_size]
                vectors, tokens = await asyncio.wait_for(
                    self._embed_batch_internal(batch, request.task_type),
                    timeout=EMBEDDING_BATCH_TIMEOUT_SECONDS,
                )
                # Record each completed provider batch before starting another.
                # A later batch failure must not erase usage already incurred.
                # Token metadata may be absent, in which case tokens is only
                # an approximation; provider billing remains authoritative.
                try:
                    async with asyncio.timeout(USAGE_TRACKING_TIMEOUT_SECONDS):
                        await self._track_cost(tenant, tokens)
                except Exception as exc:
                    self._logger.error(
                        "ai_usage_tracking_failed",
                        tenant=tenant.slug,
                        operation="embedding",
                        error_type=type(exc).__name__,
                    )
                    raise UsageAccountingError() from None
                EMBEDDING_TOKENS.labels(tenant=tenant.slug, model=self._model).inc(tokens)
                all_vectors.extend(vectors)
                total_tokens += tokens

            latency_ms = (time.monotonic() - start_time) * 1000

            # Prometheus metrics
            EMBEDDING_LATENCY.labels(tenant=tenant.slug, model=self._model).observe(
                latency_ms / 1000
            )
            EMBEDDING_REQUESTS.labels(tenant=tenant.slug, model=self._model, status="success").inc()

            self._logger.info(
                "embeddings_generated",
                trace_id=request.trace_id,
                model=self._model,
                text_count=len(request.texts),
                total_tokens=total_tokens,
                latency_ms=round(latency_ms, 1),
                tenant=tenant.slug,
            )

            return EmbeddingResponse(
                embeddings=all_vectors,
                model=self._model,
                dimension=self._dimension,
                total_tokens=total_tokens,
                latency_ms=round(latency_ms, 1),
            )

        except EmbeddingError:
            raise
        except Exception as exc:
            latency_ms = (time.monotonic() - start_time) * 1000
            EMBEDDING_REQUESTS.labels(tenant=tenant.slug, model=self._model, status="error").inc()
            self._logger.error(
                "embedding_error",
                trace_id=request.trace_id,
                model=self._model,
                error_type=type(exc).__name__,
                provider_status=exc.code
                if isinstance(exc, genai_errors.APIError) and isinstance(exc.code, int)
                else None,
                latency_ms=round(latency_ms, 1),
                tenant=tenant.slug,
            )
            reason = (
                "usage accounting unavailable"
                if isinstance(exc, UsageAccountingError)
                else "request timed out"
                if isinstance(exc, TimeoutError)
                else "invalid batch count"
                if isinstance(exc, InvalidEmbeddingBatchError)
                else "invalid vector"
                if isinstance(exc, InvalidEmbeddingVectorError)
                else "provider failure"
            )
            raise EmbeddingError(
                message=f"Embedding generation failed: {reason}",
                details={"model": self._model},
            ) from None

    async def embed_single(
        self,
        text: str,
        tenant: TenantContext,
        task_type: str = "RETRIEVAL_QUERY",
    ) -> list[float]:
        """Embed a single text. Returns the embedding vector directly.

        Defaults to RETRIEVAL_QUERY task_type (optimized for search queries).
        """
        request = EmbeddingRequest(texts=[text], task_type=task_type)
        response = await self.embed(request, tenant)
        return response.embeddings[0]

    async def embed_batch(
        self,
        texts: list[str],
        tenant: TenantContext,
        task_type: str = "RETRIEVAL_DOCUMENT",
    ) -> list[list[float]]:
        """Embed a large collection of texts. Returns list of vectors.

        Handles automatic batching. Defaults to RETRIEVAL_DOCUMENT
        task_type (optimized for indexing).
        """
        request = EmbeddingRequest(texts=texts, task_type=task_type)
        response = await self.embed(request, tenant)
        return response.embeddings

    async def _track_cost(self, tenant: TenantContext, tokens: int) -> None:
        """Track one completed embedding provider batch for a tenant and month."""
        from datetime import UTC, datetime

        redis = get_redis()
        month_key = f"{tenant.redis_prefix}:ai:costs:{datetime.now(UTC).strftime('%Y-%m')}"
        pipe = redis.pipeline()
        pipe.hincrby(month_key, "embedding_tokens", tokens)
        pipe.hincrby(month_key, "request_count", 1)
        pipe.expire(month_key, 90 * 86400)  # 90-day TTL
        await pipe.execute()


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------
_embedding_service: EmbeddingService | None = None


def get_embedding_service() -> EmbeddingService:
    """Get or create the EmbeddingService singleton."""
    global _embedding_service  # noqa: PLW0603
    if _embedding_service is None:
        _embedding_service = EmbeddingService(get_settings())
    return _embedding_service
