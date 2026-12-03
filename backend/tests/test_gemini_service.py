"""Tests for GeminiService — all mocked, no real API calls."""

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core.exceptions import GeminiError
from app.core.tenant import TenantContext
from app.schemas.ai import GeminiRequest, GeminiResponse

# --- Fixtures ---

TEST_TENANT = TenantContext(
    id=uuid.uuid4(),
    slug="rabat",
    name="CRI Rabat",
    status="active",
    whatsapp_config=None,
)


def _make_settings(**overrides):
    """Create a mock Settings object with AI defaults."""
    settings = MagicMock()
    settings.gemini_api_key = "test-api-key"
    settings.gemini_model = "gemini-2.5-flash"
    settings.gemini_fallback_model = ""
    settings.gemini_max_output_tokens = 2048
    settings.gemini_temperature = 0.3
    settings.gemini_timeout = 30.0
    for k, v in overrides.items():
        setattr(settings, k, v)
    return settings


def _make_mock_response(
    text="Hello world", input_tokens=10, output_tokens=5, finish_reason_name="STOP"
):
    """Create a mock Gemini API response."""
    usage = MagicMock()
    usage.prompt_token_count = input_tokens
    usage.candidates_token_count = output_tokens

    finish_reason = MagicMock()
    finish_reason.name = finish_reason_name

    candidate = MagicMock()
    candidate.finish_reason = finish_reason

    response = MagicMock()
    response.text = text
    response.usage_metadata = usage
    response.candidates = [candidate]
    return response


@pytest.fixture
def mock_redis():
    """Mock Redis client with pipeline support."""
    pipe = AsyncMock()
    pipe.hincrby = MagicMock(return_value=pipe)
    pipe.expire = MagicMock(return_value=pipe)
    pipe.execute = AsyncMock(return_value=[1, 1, 1, True])

    redis = AsyncMock()
    redis.pipeline = MagicMock(return_value=pipe)
    redis.hgetall = AsyncMock(return_value={})
    return redis, pipe


@pytest.fixture
def gemini_service(mock_redis):
    """Create a GeminiService with mocked client and Redis."""
    redis_mock, _ = mock_redis

    with (
        patch("app.services.ai.gemini.genai") as mock_genai,
        patch("app.services.ai.gemini.get_redis", return_value=redis_mock),
    ):
        mock_client = MagicMock()
        mock_genai.Client.return_value = mock_client

        from app.services.ai.gemini import GeminiService

        service = GeminiService(_make_settings())
        # Replace the client with our mock
        service._client = mock_client
        yield service, mock_client


# --- Tests ---

def test_retry_log_records_metadata_without_exception_message():
    from app.services.ai.gemini import _log_retry

    outcome = MagicMock()
    outcome.exception.return_value = httpx.ConnectError("synthetic-secret")
    state = SimpleNamespace(
        outcome=outcome,
        args=(None, None, TEST_TENANT, "trace-123", 0.0, "model-test"),
        attempt_number=2,
        seconds_since_start=1.25,
        upcoming_sleep=2.0,
    )
    with patch("app.services.ai.gemini.logger") as mock_logger:
        _log_retry(state)
    args, fields = mock_logger.warning.call_args
    assert args == ("gemini_retry",)
    assert fields == {
        "attempt": 2,
        "tenant": "rabat",
        "trace_id": "trace-123",
        "model": "model-test",
        "error_type": "ConnectError",
        "provider_status": None,
        "elapsed_ms": 1250.0,
        "next_wait_ms": 2000.0,
    }
    assert "synthetic-secret" not in str(mock_logger.warning.call_args)


@pytest.mark.asyncio
async def test_real_retry_logs_status_and_recovers(gemini_service):
    from google.genai.errors import ServerError

    service, client = gemini_service
    service._track_cost = AsyncMock()
    client.aio.models.generate_content = AsyncMock(side_effect=[
        ServerError(503, {"error": {"message": "synthetic-secret"}}),
        _make_mock_response("recovered"),
    ])
    with patch("app.services.ai.gemini.logger") as mock_logger:
        response = await service.generate(
            GeminiRequest(contents="question", trace_id="trace-123"), TEST_TENANT
        )
    assert response.text == "recovered"
    retry = next(call for call in mock_logger.warning.call_args_list if call.args == ("gemini_retry",))
    assert retry.kwargs["tenant"] == "rabat"
    assert retry.kwargs["trace_id"] == "trace-123"
    assert retry.kwargs["model"] == service._model
    assert retry.kwargs["provider_status"] == 503
    assert "synthetic-secret" not in str(retry)


@pytest.mark.asyncio
async def test_usage_tracking_failure_is_not_reported_as_provider_failure(gemini_service, mock_redis):
    service, client = gemini_service
    client.aio.models.generate_content = AsyncMock(return_value=_make_mock_response())
    mock_redis[1].execute.side_effect = RuntimeError("synthetic-secret")
    with pytest.raises(GeminiError, match="usage accounting unavailable") as error:
        await service.generate(GeminiRequest(contents="test"), TEST_TENANT)
    assert "synthetic-secret" not in str(error.value)
    assert client.aio.models.generate_content.await_count == 1


@pytest.mark.asyncio
async def test_usage_tracking_timeout_is_bounded_without_retry(gemini_service):
    service, client = gemini_service
    client.aio.models.generate_content = AsyncMock(return_value=_make_mock_response())
    async def stuck(*args):
        await asyncio.sleep(60)
    with patch.object(service, "_track_cost", side_effect=stuck), \
         patch("app.services.ai.gemini.USAGE_TRACKING_TIMEOUT_SECONDS", 0.02):
        with pytest.raises(GeminiError, match="usage accounting unavailable"):
            await service.generate(GeminiRequest(contents="test"), TEST_TENANT)
    assert client.aio.models.generate_content.await_count == 1


@pytest.mark.asyncio
async def test_generate_success(gemini_service, mock_redis):
    """generate() returns a valid GeminiResponse with correct fields."""
    service, mock_client = gemini_service

    mock_response = _make_mock_response(text="Bienvenue au CRI", input_tokens=15, output_tokens=8)
    mock_client.aio.models.generate_content = AsyncMock(return_value=mock_response)

    request = GeminiRequest(contents="Bonjour, comment investir?")
    response = await service.generate(request, TEST_TENANT)

    assert isinstance(response, GeminiResponse)
    assert response.text == "Bienvenue au CRI"
    assert response.input_tokens == 15
    assert response.output_tokens == 8
    assert response.total_tokens == 23
    assert response.model == "gemini-2.5-flash"
    assert response.latency_ms >= 0
    assert response.finish_reason == "STOP"


@pytest.mark.asyncio
async def test_generate_with_overrides(gemini_service, mock_redis):
    """Custom temperature and max_output_tokens are passed to the SDK config."""
    service, mock_client = gemini_service

    mock_client.aio.models.generate_content = AsyncMock(return_value=_make_mock_response())

    request = GeminiRequest(
        contents="Test prompt",
        temperature=0.9,
        max_output_tokens=512,
        system_instruction="Be creative",
    )
    await service.generate(request, TEST_TENANT)

    # Verify the config passed to the SDK
    call_kwargs = mock_client.aio.models.generate_content.call_args
    config = call_kwargs.kwargs.get("config") or call_kwargs[1].get("config")
    assert config.temperature == 0.9
    assert config.max_output_tokens == 512
    assert config.system_instruction == "Be creative"


@pytest.mark.asyncio
async def test_provider_masks_patterns_in_prompt_and_system_instruction(gemini_service, mock_redis):
    service, mock_client = gemini_service
    mock_client.aio.models.generate_content = AsyncMock(return_value=_make_mock_response())
    request = GeminiRequest(
        contents="Contact test.person@example.com, CIN AB123456, téléphone 0612345678, رقم ٠٦١٢٣٤٥٦٧٨ والمبلغ ٥٠٠ درهم",
        system_instruction="Référence dossier DOS-123456 et test.system@example.com",
    )

    await service.generate(request, TEST_TENANT)

    kwargs = mock_client.aio.models.generate_content.await_args.kwargs
    transmitted = kwargs["contents"] + kwargs["config"].system_instruction
    for original in (
        "test.person@example.com",
        "AB123456",
        "0612345678",
        "٠٦١٢٣٤٥٦٧٨",
        "٥٠٠ درهم",
        "DOS-123456",
        "test.system@example.com",
    ):
        assert original not in transmitted
    assert "[EMAIL_1]" in transmitted


@pytest.mark.asyncio
async def test_intent_classifier_uses_current_institution_context(gemini_service, mock_redis):
    service, mock_client = gemini_service
    mock_client.aio.models.generate_content = AsyncMock(return_value=_make_mock_response("faq"))

    assert await service.classify_intent("ما رسوم الشهادة؟", TEST_TENANT) == "faq"

    config = mock_client.aio.models.generate_content.await_args.kwargs["config"]
    assert TEST_TENANT.name in config.system_instruction
    assert "quelle que soit leur langue" in config.system_instruction


@pytest.mark.asyncio
async def test_generate_retries_on_rate_limit(gemini_service, mock_redis):
    """ResourceExhausted 2x then success → retry works."""
    service, mock_client = gemini_service

    from google.api_core.exceptions import ResourceExhausted

    error = ResourceExhausted("Rate limited")

    mock_client.aio.models.generate_content = AsyncMock(
        side_effect=[error, error, _make_mock_response(text="OK after retry")]
    )

    # Disable retry wait for test speed
    from tenacity import wait_none

    service._generate_with_retry.retry.wait = wait_none()

    request = GeminiRequest(contents="Test retry")
    response = await service.generate(request, TEST_TENANT)
    assert response.text == "OK after retry"
    assert mock_client.aio.models.generate_content.call_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("sdk_error", [False, True])
async def test_rate_limited_primary_uses_fallback_without_repeating_primary(gemini_service, sdk_error):
    from google.api_core.exceptions import ResourceExhausted
    from google.genai.errors import ClientError

    service, client = gemini_service
    service._fallback_model = "gemini-fallback"
    service._track_cost = AsyncMock()

    async def generate_content(*, model, **kwargs):
        if model == service._model:
            if sdk_error:
                raise ClientError(429, {"error": {"message": "quota"}})
            raise ResourceExhausted("quota")
        return _make_mock_response("fallback response")

    client.aio.models.generate_content = AsyncMock(side_effect=generate_content)
    result = await service.generate(GeminiRequest(contents="question"), TEST_TENANT)
    assert result.text == "fallback response"
    models = [call.kwargs["model"] for call in client.aio.models.generate_content.await_args_list]
    assert models == [service._model, service._fallback_model]


@pytest.mark.asyncio
async def test_fallback_diagnostics_capture_safe_cause_without_provider_message(gemini_service):
    from google.genai.errors import ClientError

    service, client = gemini_service
    service._fallback_model = "gemini-fallback"
    service._track_cost = AsyncMock()
    service._logger = MagicMock()
    client.aio.models.generate_content = AsyncMock(side_effect=[
        ClientError(429, {"error": {"message": "sensitive-provider-message"}}),
        _make_mock_response("fixture response"),
    ])
    result = await service.generate(GeminiRequest(contents="sensitive-question"), TEST_TENANT)
    assert result.text == "fixture response"
    fields = service._logger.warning.call_args.kwargs
    assert service._logger.warning.call_args.args == ("gemini_fallback",)
    assert fields["provider_status"] == 429
    assert fields["quota_scope"] == "other_or_unknown"
    assert fields["cause"] == "ClientError"
    assert fields["latency_ms"] >= 0
    assert "sensitive" not in repr(service._logger.warning.call_args)


@pytest.mark.asyncio
async def test_other_transient_primary_errors_still_retry_before_fallback(gemini_service):
    from google.api_core.exceptions import ServiceUnavailable
    from tenacity import wait_none

    service, client = gemini_service
    service._fallback_model = "gemini-fallback"
    service._track_cost = AsyncMock()
    service._generate_with_retry.retry.wait = wait_none()
    client.aio.models.generate_content = AsyncMock(
        side_effect=[ServiceUnavailable("temporary"), _make_mock_response("primary response")]
    )
    result = await service.generate(GeminiRequest(contents="question"), TEST_TENANT)
    assert result.text == "primary response"
    models = [call.kwargs["model"] for call in client.aio.models.generate_content.await_args_list]
    assert models == [service._model, service._model]


@pytest.mark.asyncio
async def test_both_rate_limited_rechecks_primary_after_fallback_backoff(gemini_service):
    from google.genai.errors import ClientError
    from tenacity import wait_none

    service, client = gemini_service
    service._fallback_model = "fallback"
    service._track_cost = AsyncMock()
    service._generate_with_retry.retry.wait = wait_none()
    client.aio.models.generate_content = AsyncMock(side_effect=[
        ClientError(429, {"error": {"message": "limited"}}),
        ClientError(429, {"error": {"message": "limited"}}),
        ClientError(429, {"error": {"message": "limited"}}),
        ClientError(429, {"error": {"message": "limited"}}),
        _make_mock_response("recovered"),
    ])
    result = await service.generate(GeminiRequest(contents="question"), TEST_TENANT)
    assert result.text == "recovered"
    models = [call.kwargs["model"] for call in client.aio.models.generate_content.await_args_list]
    assert models == [service._model, "fallback", "fallback", "fallback", service._model]


@pytest.mark.asyncio
async def test_fallback_auth_error_does_not_trigger_primary_retry(gemini_service):
    from google.genai.errors import ClientError

    service, client = gemini_service
    service._fallback_model = "fallback"
    service._track_cost = AsyncMock()
    client.aio.models.generate_content = AsyncMock(side_effect=[
        ClientError(429, {"error": {"message": "limited"}}),
        ClientError(403, {"error": {"message": "forbidden"}}),
    ])
    with pytest.raises(GeminiError):
        await service.generate(GeminiRequest(contents="question"), TEST_TENANT)
    models = [call.kwargs["model"] for call in client.aio.models.generate_content.await_args_list]
    assert models == [service._model, "fallback"]


@pytest.mark.asyncio
async def test_both_models_stay_limited_attempts_are_bounded(gemini_service):
    from google.genai.errors import ClientError
    from tenacity import wait_none

    service, client = gemini_service
    service._fallback_model = "fallback"
    service._generate_with_retry.retry.wait = wait_none()
    client.aio.models.generate_content = AsyncMock(
        side_effect=ClientError(429, {"error": {"message": "limited"}})
    )
    with pytest.raises(GeminiError):
        await service.generate(GeminiRequest(contents="question"), TEST_TENANT)
    models = [call.kwargs["model"] for call in client.aio.models.generate_content.await_args_list]
    assert models == [service._model] + ["fallback"] * 3 + [service._model] * 3


def _quota_error(quota_id: str, *, code: int = 429):
    from google.genai.errors import ClientError

    return ClientError(code, {"error": {"details": [{
        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
        "violations": [{"quotaId": quota_id}],
    }]}})


@pytest.mark.parametrize(("quota_id", "code", "expected"), [
    ("GenerateRequestsPerDayPerProjectPerModel-FreeTier", 429, True),
    ("GenerateRequestsPerMinutePerProjectPerModel-FreeTier", 429, False),
    ("GenerateTokensPerDayPerProjectPerModel-FreeTier", 429, False),
    ("GenerateRequestsPerDayPerProjectPerModel-FreeTier", 403, False),
])
def test_daily_quota_recognition_is_limited_to_structured_request_violations(quota_id, code, expected):
    from app.services.ai.gemini import _daily_request_quota_exhausted

    assert _daily_request_quota_exhausted(_quota_error(quota_id, code=code)) is expected


def test_daily_quota_does_not_trust_free_text_or_malformed_details():
    from google.genai.errors import ClientError

    from app.services.ai.gemini import _daily_request_quota_exhausted

    spoof = ClientError(429, {"error": {"message": "GenerateRequestsPerDay secret"}})
    malformed = ClientError(429, {"error": {"details": [None, {"violations": "bad"}]}})
    assert not _daily_request_quota_exhausted(spoof)
    assert not _daily_request_quota_exhausted(malformed)


@pytest.mark.asyncio
async def test_both_daily_quotas_exhausted_do_not_retry_same_models(gemini_service):
    service, client = gemini_service
    service._fallback_model = "fallback"
    service._logger = MagicMock()

    async def limited(**kwargs):
        raise _quota_error("GenerateRequestsPerDayPerProjectPerModel-FreeTier")

    client.aio.models.generate_content = AsyncMock(side_effect=limited)
    with pytest.raises(GeminiError):
        await service.generate(GeminiRequest(contents="question"), TEST_TENANT)
    models = [call.kwargs["model"] for call in client.aio.models.generate_content.await_args_list]
    assert models == [service._model, "fallback"]
    assert service._logger.error.call_args.kwargs["quota_scope"] == "daily_requests"


@pytest.mark.asyncio
async def test_daily_primary_is_not_retried_when_fallback_hits_minute_quota(gemini_service):
    from google.genai.errors import ClientError
    from tenacity import wait_none

    service, client = gemini_service
    service._fallback_model = "fallback"
    service._generate_with_retry.retry.wait = wait_none()
    client.aio.models.generate_content = AsyncMock(side_effect=[
        _quota_error("GenerateRequestsPerDayPerProjectPerModel-FreeTier"),
        *[ClientError(429, {"error": {"message": "temporarily limited"}}) for _ in range(3)],
    ])
    with pytest.raises(GeminiError):
        await service.generate(GeminiRequest(contents="question"), TEST_TENANT)
    models = [call.kwargs["model"] for call in client.aio.models.generate_content.await_args_list]
    assert models == [service._model, "fallback", "fallback", "fallback"]


@pytest.mark.asyncio
async def test_primary_daily_limit_can_still_use_available_fallback(gemini_service):
    service, client = gemini_service
    service._fallback_model = "fallback"
    service._track_cost = AsyncMock()
    service._logger = MagicMock()
    client.aio.models.generate_content = AsyncMock(side_effect=[
        _quota_error("GenerateRequestsPerDayPerProjectPerModel-FreeTier"),
        _make_mock_response("fallback response"),
    ])
    result = await service.generate(GeminiRequest(contents="question"), TEST_TENANT)
    assert result.text == "fallback response"
    models = [call.kwargs["model"] for call in client.aio.models.generate_content.await_args_list]
    assert models == [service._model, "fallback"]
    assert service._logger.warning.call_args.kwargs["quota_scope"] == "daily_requests"
    assert service._logger.warning.call_args.kwargs["provider_status"] == 429


@pytest.mark.asyncio
async def test_daily_limit_without_fallback_does_not_retry(gemini_service):
    service, client = gemini_service
    client.aio.models.generate_content = AsyncMock(
        side_effect=_quota_error("GenerateRequestsPerDayPerProjectPerModel-FreeTier")
    )
    with pytest.raises(GeminiError):
        await service.generate(GeminiRequest(contents="question"), TEST_TENANT)
    assert client.aio.models.generate_content.await_count == 1


@pytest.mark.asyncio
async def test_rate_limit_policy_is_isolated_between_concurrent_requests(gemini_service):
    import asyncio
    from collections import Counter

    from google.api_core.exceptions import ResourceExhausted
    from tenacity import wait_none

    from app.services.ai.gemini import GeminiService

    with_fallback, client = gemini_service
    with_fallback._fallback_model = "fallback"
    with_fallback._track_cost = AsyncMock()
    without_fallback = GeminiService(_make_settings(gemini_model="no-fallback"))
    without_fallback._client = client
    without_fallback._track_cost = AsyncMock()
    with_fallback._generate_with_retry.retry.wait = wait_none()
    counts = Counter()

    async def generate_content(*, model, **kwargs):
        counts[model] += 1
        await asyncio.sleep(0)
        if model == with_fallback._model or (model == "no-fallback" and counts[model] < 3):
            raise ResourceExhausted("quota")
        return _make_mock_response("ok")

    client.aio.models.generate_content = AsyncMock(side_effect=generate_content)
    responses = await asyncio.gather(
        with_fallback.generate(GeminiRequest(contents="first"), TEST_TENANT),
        without_fallback.generate(GeminiRequest(contents="second"), TEST_TENANT),
    )
    assert [r.text for r in responses] == ["ok", "ok"]
    assert counts == {with_fallback._model: 1, "fallback": 1, "no-fallback": 3}


@pytest.mark.asyncio
async def test_generate_raises_gemini_error_after_exhaustion(gemini_service, mock_redis):
    """3x failure → GeminiError raised."""
    service, mock_client = gemini_service

    mock_client.aio.models.generate_content = AsyncMock(side_effect=Exception("API down"))

    request = GeminiRequest(contents="Test failure")
    with pytest.raises(GeminiError, match="Gemini generation failed"):
        await service.generate(request, TEST_TENANT)


@pytest.mark.asyncio
async def test_cost_tracking_redis(gemini_service, mock_redis):
    """After generate(), Redis pipeline hincrby is called with correct token values."""
    service, mock_client = gemini_service
    _, pipe = mock_redis

    mock_client.aio.models.generate_content = AsyncMock(
        return_value=_make_mock_response(input_tokens=20, output_tokens=10)
    )

    request = GeminiRequest(contents="Cost test")
    await service.generate(request, TEST_TENANT)

    # Verify Redis pipeline was used with correct token values
    assert pipe.hincrby.call_count >= 3
    # Extract all hincrby calls and verify token fields
    calls = [str(c) for c in pipe.hincrby.call_args_list]
    assert any("input_tokens" in c and "20" in c for c in calls)
    assert any("output_tokens" in c and "10" in c for c in calls)
    assert any("request_count" in c for c in calls)
    pipe.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_classify_intent(gemini_service, mock_redis):
    """classify_intent returns a lowercase intent label."""
    service, mock_client = gemini_service

    mock_client.aio.models.generate_content = AsyncMock(
        return_value=_make_mock_response(text="  FAQ  ")
    )

    result = await service.classify_intent("Quels sont les avantages fiscaux?", TEST_TENANT)
    assert result == "faq"


@pytest.mark.asyncio
async def test_no_pii_in_logs(gemini_service, mock_redis, capfd):
    """Log output must NOT contain prompt content or response text."""
    service, mock_client = gemini_service

    sensitive_prompt = "Mon CIN est AB123456 et mon numéro 0612345678"
    mock_client.aio.models.generate_content = AsyncMock(
        return_value=_make_mock_response(text="Réponse avec données sensibles")
    )

    with patch("app.services.ai.gemini.logger") as mock_logger:
        request = GeminiRequest(contents=sensitive_prompt)
        await service.generate(request, TEST_TENANT)

        # Check all log calls — none should contain the prompt or response text
        for call in mock_logger.method_calls:
            call_str = str(call)
            assert "AB123456" not in call_str
            assert "0612345678" not in call_str
            assert "données sensibles" not in call_str


@pytest.mark.asyncio
async def test_provider_exception_does_not_leak_content(gemini_service):
    service, _ = gemini_service
    service._logger = MagicMock()
    service._generate_with_retry = AsyncMock(side_effect=RuntimeError("secret-citizen-content"))
    with pytest.raises(GeminiError) as caught:
        await service.generate(GeminiRequest(contents="question"), TEST_TENANT)
    assert "secret-citizen-content" not in str(caught.value)
    assert caught.value.__suppress_context__
    assert "secret-citizen-content" not in repr(service._logger.error.call_args)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["MAX_TOKENS", "SAFETY", "SPII", "OTHER", None])
async def test_nonfinal_provider_output_is_rejected_even_when_text_exists(gemini_service, reason):
    service, client = gemini_service
    response = _make_mock_response(text="incomplete private text", finish_reason_name=reason)
    if reason is None:
        response.candidates[0].finish_reason = None
    client.aio.models.generate_content = AsyncMock(return_value=response)
    service._track_cost = AsyncMock()
    with pytest.raises(GeminiError, match="did not finish normally") as caught:
        await service.generate(GeminiRequest(contents="question"), TEST_TENANT)
    assert "incomplete private text" not in str(caught.value)
    service._track_cost.assert_awaited_once_with(TEST_TENANT, 10, 5)


@pytest.mark.asyncio
async def test_missing_candidate_is_not_accepted(gemini_service):
    service, client = gemini_service
    response = _make_mock_response(text="unverified")
    response.candidates = []
    client.aio.models.generate_content = AsyncMock(return_value=response)
    service._track_cost = AsyncMock()
    with pytest.raises(GeminiError, match="did not finish normally"):
        await service.generate(GeminiRequest(contents="question"), TEST_TENANT)
