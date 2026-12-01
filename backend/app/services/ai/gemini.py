"""GeminiService — async Gemini 2.5 Flash client with retry, cost tracking, and metrics.

Usage:
    service = get_gemini_service()
    response = await service.generate(request, tenant)
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime

import httpx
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
from app.core.exceptions import GeminiError
from app.core.redis import get_redis
from app.core.tenant import TenantContext
from app.schemas.ai import CostSnapshot, GeminiRequest, GeminiResponse
from app.services.ai.usage_tracking import USAGE_TRACKING_TIMEOUT_SECONDS, UsageAccountingError

logger = structlog.get_logger()

# ---------------------------------------------------------------------------
# Prometheus metrics
# ---------------------------------------------------------------------------
GEMINI_REQUESTS = Counter(
    "cri_gemini_requests_total",
    "Total Gemini API requests",
    ["tenant", "model", "status"],
)
GEMINI_TOKENS = Counter(
    "cri_gemini_tokens_total",
    "Total tokens consumed by Gemini",
    ["tenant", "model", "direction"],
)
GEMINI_LATENCY = Histogram(
    "cri_gemini_latency_seconds",
    "Gemini API call latency in seconds",
    ["tenant", "model"],
    buckets=[0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0],
)

# ---------------------------------------------------------------------------
# Retryable exceptions from the Google API
# ---------------------------------------------------------------------------
_RETRYABLE_EXCEPTIONS: tuple[type[Exception], ...] = ()
_RATE_LIMIT_EXCEPTIONS: tuple[type[Exception], ...] = ()
try:
    from google.api_core.exceptions import (
        DeadlineExceeded,
        InternalServerError,
        ResourceExhausted,
        ServiceUnavailable,
    )

    _RETRYABLE_EXCEPTIONS = (
        ResourceExhausted,
        ServiceUnavailable,
        DeadlineExceeded,
        InternalServerError,
    )
    _RATE_LIMIT_EXCEPTIONS = (ResourceExhausted,)
except ImportError:
    # The GenAI SDK errors are handled separately below.
    pass


def _is_retryable(exc: BaseException) -> bool:
    """Retry transient SDK errors, not invalid requests or credentials."""
    if isinstance(exc, genai_errors.APIError):
        return exc.code in {408, 429, 500, 502, 503, 504}
    return isinstance(exc, (*_RETRYABLE_EXCEPTIONS, httpx.TransportError))


# The context belongs to one async request, including its wait_for task.
# Never mutate the shared tenacity policy for concurrent tenants.
_primary_has_fallback: ContextVar[bool] = ContextVar("primary_has_fallback", default=False)


def _is_rate_limited(exc: BaseException) -> bool:
    return (isinstance(exc, genai_errors.APIError) and exc.code == 429) or isinstance(
        exc, _RATE_LIMIT_EXCEPTIONS
    )


def _daily_request_quota_exhausted(exc: BaseException) -> bool:
    """Recognize an explicit provider QuotaFailure, never free-text messages."""
    if not isinstance(exc, genai_errors.APIError) or exc.code != 429:
        return False
    details = exc.details
    if not isinstance(details, dict):
        return False
    error = details.get("error", details)
    if not isinstance(error, dict) or not isinstance(error.get("details"), list):
        return False
    for item in error["details"]:
        if (
            not isinstance(item, dict)
            or item.get("@type") != "type.googleapis.com/google.rpc.QuotaFailure"
        ):
            continue
        violations = item.get("violations")
        if not isinstance(violations, list):
            continue
        for violation in violations:
            if not isinstance(violation, dict):
                continue
            quota_id = violation.get("quotaId")
            if isinstance(quota_id, str):
                identifier = quota_id.casefold()
                if "requests" in identifier and "perday" in identifier:
                    return True
    return False


def _retry_current_model(exc: BaseException) -> bool:
    """Keep backoff except for a rate-limited primary with a fallback available."""
    if _daily_request_quota_exhausted(exc):
        return False
    if _is_rate_limited(exc) and _primary_has_fallback.get():
        return False
    return _is_retryable(exc)


def _log_retry(retry_state: object) -> None:
    """Log retry attempts via structlog."""
    logger.warning(
        "gemini_retry",
        attempt=getattr(retry_state, "attempt_number", "?"),
    )


class GeminiService:
    """Async Gemini 2.5 Flash client with retry, cost tracking, and metrics.

    Thread-safe, async-only. Created once at startup, shared across requests.
    All calls are tenant-scoped for cost tracking.
    """

    def __init__(self, settings: Settings) -> None:
        self._client = genai.Client(api_key=settings.gemini_api_key)
        self._model = settings.gemini_model
        self._fallback_model = settings.gemini_fallback_model
        self._max_output_tokens = settings.gemini_max_output_tokens
        self._temperature = settings.gemini_temperature
        self._timeout = settings.gemini_timeout
        self._logger = logger.bind(service="gemini")

    async def generate(
        self,
        request: GeminiRequest,
        tenant: TenantContext,
    ) -> GeminiResponse:
        """Generate text using Gemini 2.5 Flash.

        Args:
            request: Generation request (contents must be pre-anonymized).
            tenant: Current tenant context for cost tracking.

        Returns:
            GeminiResponse with generated text, token counts, and latency.

        Raises:
            GeminiError: If all retries are exhausted.
        """
        trace_id = request.trace_id or str(uuid.uuid4())
        start_time = time.monotonic()

        try:
            fallback = self._fallback_model and self._fallback_model != self._model
            primary_timeout = self._timeout / 2 if fallback else self._timeout

            async def call_primary() -> GeminiResponse:
                token = _primary_has_fallback.set(bool(fallback))
                try:
                    return await self._generate_with_retry(
                        request, tenant, trace_id, start_time, self._model
                    )
                finally:
                    _primary_has_fallback.reset(token)

            try:
                return await asyncio.wait_for(
                    call_primary(),
                    timeout=primary_timeout,
                )
            except Exception as exc:
                if not fallback or not (isinstance(exc, TimeoutError) or _is_retryable(exc)):
                    raise
                remaining = self._timeout - (time.monotonic() - start_time)
                if remaining <= 0:
                    raise TimeoutError("generation deadline exceeded") from exc
                self._logger.warning(
                    "gemini_fallback",
                    tenant=tenant.slug,
                    trace_id=trace_id,
                    model=self._fallback_model,
                    cause=type(exc).__name__,
                )
                try:
                    return await asyncio.wait_for(
                        self._generate_with_retry(
                            request, tenant, trace_id, start_time, self._fallback_model
                        ),
                        timeout=remaining,
                    )
                except Exception as fallback_exc:
                    # The two models can have independent rate limits. If both
                    # were limited, the fallback's backoff provided time for
                    # the primary limit to recover. Try it with normal backoff
                    # only within the original deadline, and never loop.
                    if not (_is_rate_limited(exc) and _is_rate_limited(fallback_exc)):
                        raise
                    if _daily_request_quota_exhausted(exc) and _daily_request_quota_exhausted(
                        fallback_exc
                    ):
                        raise
                    remaining = self._timeout - (time.monotonic() - start_time)
                    if remaining <= 0:
                        raise TimeoutError("generation deadline exceeded") from fallback_exc
                    self._logger.warning(
                        "gemini_return_to_primary", tenant=tenant.slug, trace_id=trace_id
                    )
                    return await asyncio.wait_for(
                        self._generate_with_retry(
                            request, tenant, trace_id, start_time, self._model
                        ),
                        timeout=remaining,
                    )
        except GeminiError:
            raise
        except Exception as exc:
            latency_ms = (time.monotonic() - start_time) * 1000
            GEMINI_REQUESTS.labels(tenant=tenant.slug, model=self._model, status="error").inc()
            self._logger.error(
                "gemini_error",
                trace_id=trace_id,
                error_type=type(exc).__name__,
                provider_status=exc.code
                if isinstance(exc, genai_errors.APIError) and isinstance(exc.code, int)
                else None,
                quota_scope="daily_requests"
                if _daily_request_quota_exhausted(exc)
                else "other_or_unknown",
                latency_ms=round(latency_ms, 1),
                tenant=tenant.slug,
            )
            reason = (
                "usage accounting unavailable"
                if isinstance(exc, UsageAccountingError)
                else "request timed out"
                if isinstance(exc, TimeoutError)
                else "provider unavailable"
            )
            raise GeminiError(
                message=f"Gemini generation failed: {reason}",
                details={"model": self._model, "trace_id": trace_id},
            ) from None

    @retry(
        retry=retry_if_exception(_retry_current_model),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        before_sleep=_log_retry,
        reraise=True,
    )
    async def _generate_with_retry(
        self,
        request: GeminiRequest,
        tenant: TenantContext,
        trace_id: str,
        start_time: float,
        model: str,
    ) -> GeminiResponse:
        """Internal method with tenacity retry. Raises raw SDK exceptions."""
        output_limit = request.max_output_tokens or self._max_output_tokens
        # Apply the pattern-based mask at the provider boundary as a final
        # safeguard, including calls that do not go through RAG generation.
        # Pattern matching is not complete anonymisation.
        from app.services.guardrails.pii_masker import get_pii_masker

        masker = get_pii_masker()
        safe_contents = masker.mask(request.contents).masked_text
        safe_instruction = (
            masker.mask(request.system_instruction).masked_text
            if request.system_instruction is not None
            else None
        )
        # Gemini 3 Flash Preview defaults to high thinking, which can consume
        # a small classification budget without leaving any answer tokens.
        preview_fallback = model == "gemini-3-flash-preview"
        config = types.GenerateContentConfig(
            system_instruction=safe_instruction,
            temperature=request.temperature
            if request.temperature is not None
            else self._temperature,
            max_output_tokens=max(output_limit, 128) if preview_fallback else output_limit,
            thinking_config=(
                types.ThinkingConfig(thinking_level="MINIMAL") if preview_fallback else None
            ),
        )

        response = await self._client.aio.models.generate_content(
            model=model,
            contents=safe_contents,
            config=config,
        )

        latency_ms = (time.monotonic() - start_time) * 1000

        # Extract token counts
        usage = response.usage_metadata
        input_tokens = (usage.prompt_token_count or 0) if usage else 0
        output_tokens = (usage.candidates_token_count or 0) if usage else 0
        candidate = response.candidates[0] if response.candidates else None
        finish_reason = getattr(candidate.finish_reason, "name", None) if candidate else None

        # Usage may be billable even if output was blocked or incomplete.
        GEMINI_TOKENS.labels(tenant=tenant.slug, model=model, direction="input").inc(input_tokens)
        GEMINI_TOKENS.labels(tenant=tenant.slug, model=model, direction="output").inc(output_tokens)
        GEMINI_LATENCY.labels(tenant=tenant.slug, model=model).observe(latency_ms / 1000)
        try:
            async with asyncio.timeout(USAGE_TRACKING_TIMEOUT_SECONDS):
                await self._track_cost(tenant, input_tokens, output_tokens)
        except Exception as exc:
            self._logger.error(
                "ai_usage_tracking_failed",
                tenant=tenant.slug,
                operation="generation",
                error_type=type(exc).__name__,
            )
            raise UsageAccountingError() from None

        # This is a non-streaming, text-only request. A missing or non-STOP
        # reason can indicate truncation, safety filtering, or other failures;
        # even non-empty text must not become an institutional answer.
        if finish_reason != "STOP":
            GEMINI_REQUESTS.labels(tenant=tenant.slug, model=model, status="incomplete").inc()
            safe_reason = (
                finish_reason
                if finish_reason in {"MAX_TOKENS", "SAFETY", "RECITATION", "SPII"}
                else "OTHER_OR_MISSING"
            )
            self._logger.warning(
                "gemini_incomplete",
                tenant=tenant.slug,
                trace_id=trace_id,
                model=model,
                finish_reason=safe_reason,
            )
            raise GeminiError(
                "Gemini generation did not finish normally", details={"trace_id": trace_id}
            )
        content = response.text or ""
        if not content.strip():
            GEMINI_REQUESTS.labels(tenant=tenant.slug, model=model, status="empty").inc()
            raise GeminiError("Gemini generation returned an empty response")
        GEMINI_REQUESTS.labels(tenant=tenant.slug, model=model, status="success").inc()

        # Structured log — NO PII, NO prompt content, NO response text
        self._logger.info(
            "gemini_generate",
            trace_id=trace_id,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=round(latency_ms, 1),
            finish_reason=finish_reason,
            tenant=tenant.slug,
        )

        return GeminiResponse(
            text=content,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            model=model,
            latency_ms=round(latency_ms, 1),
            finish_reason=finish_reason,
        )

    async def generate_simple(
        self,
        prompt: str,
        tenant: TenantContext,
        system_prompt: str | None = None,
    ) -> str:
        """Shortcut for simple single-turn generation. Returns text content only."""
        request = GeminiRequest(
            contents=prompt,
            system_instruction=system_prompt,
        )
        response = await self.generate(request, tenant)
        return response.text

    async def classify_intent(self, text: str, tenant: TenantContext) -> str:
        """Quick intent classification (~50 tokens). Returns lowercase intent label.

        Possible labels: faq, incitations, suivi_dossier, interne,
        escalade, hors_perimetre, salutation.
        """
        system = (
            "Tu es un classificateur d'intention pour l'institution "
            f"{json.dumps(tenant.name, ensure_ascii=False)}. "
            "Réponds UNIQUEMENT par un mot parmi: "
            "faq, incitations, suivi_dossier, interne, escalade, hors_perimetre, salutation. "
            "Choisis suivi_dossier uniquement pour consulter l'état d'un dossier existant. "
            "Une question générale sur la constitution ou le dépôt d'un dossier relève de faq."
            " Les questions sur les missions, services, certificats, frais et procédures "
            "de l'institution relèvent de faq, quelle que soit leur langue. "
            "En cas de doute entre faq et hors_perimetre, choisis faq."
        )
        request = GeminiRequest(
            contents=text,
            system_instruction=system,
            max_output_tokens=20,
            temperature=0.0,
        )
        response = await self.generate(request, tenant)
        return response.text.strip().lower()

    async def get_tenant_usage(
        self,
        tenant: TenantContext,
        month: str | None = None,
    ) -> CostSnapshot:
        """Get AI token usage for a tenant for a given month.

        Args:
            tenant: Tenant context.
            month: YYYY-MM string. Defaults to current month.

        Returns:
            CostSnapshot with token counts and request count.
        """
        month = month or datetime.now(UTC).strftime("%Y-%m")
        redis = get_redis()
        redis_key = f"{tenant.redis_prefix}:ai:costs:{month}"
        data = await redis.hgetall(redis_key)
        return CostSnapshot(
            tenant_slug=tenant.slug,
            month=month,
            input_tokens=int(data.get("input_tokens", 0)),
            output_tokens=int(data.get("output_tokens", 0)),
            embedding_tokens=int(data.get("embedding_tokens", 0)),
            request_count=int(data.get("request_count", 0)),
        )

    async def _track_cost(
        self,
        tenant: TenantContext,
        input_tokens: int,
        output_tokens: int,
    ) -> None:
        """Track token usage per tenant per month in Redis."""
        redis = get_redis()
        month_key = f"{tenant.redis_prefix}:ai:costs:{datetime.now(UTC).strftime('%Y-%m')}"
        pipe = redis.pipeline()
        pipe.hincrby(month_key, "input_tokens", input_tokens)
        pipe.hincrby(month_key, "output_tokens", output_tokens)
        pipe.hincrby(month_key, "request_count", 1)
        pipe.expire(month_key, 90 * 86400)  # 90-day TTL
        await pipe.execute()


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------
_gemini_service: GeminiService | None = None


def get_gemini_service() -> GeminiService:
    """Get or create the GeminiService singleton."""
    global _gemini_service  # noqa: PLW0603
    if _gemini_service is None:
        _gemini_service = GeminiService(get_settings())
    return _gemini_service
