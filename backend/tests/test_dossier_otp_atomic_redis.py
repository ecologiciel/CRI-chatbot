"""Concurrency and isolation tests on a disposable Redis, without FLUSHDB."""

import asyncio
import hashlib
import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlparse

import pytest
import pytest_asyncio
from redis.asyncio import Redis
from redis.cluster import key_slot
from redis.exceptions import ResponseError

from app.core.exceptions import RateLimitExceededError
from app.core.tenant import TenantContext
from app.core.tracking_identity import subject_key
from app.services.dossier import otp, otp_atomic
from app.services.dossier.otp_atomic import AtomicDossierOTPService
from app.services.dossier.tracking_delivery import TrackingDeliveryError, issue_and_deliver

URL = os.getenv("TEST_ATOMIC_OTP_REDIS_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires disposable Redis")
PHONE = "+212600000001"


@pytest_asyncio.fixture
async def environment(monkeypatch):
    parsed = urlparse(URL)
    if parsed.hostname not in ("otp-redis", "127.0.0.1") or parsed.path != "/15":
        raise RuntimeError("Refusing Redis endpoint outside the isolated OTP fixture")
    redis = Redis.from_url(URL)
    slug = "otpfixture" + uuid.uuid4().hex
    tenant = TenantContext(
        id=uuid.uuid4(), slug=slug, name="Fixture", status="active", whatsapp_config=None
    )
    service = AtomicDossierOTPService()
    service._audit = AsyncMock()
    monkeypatch.setattr(otp_atomic, "get_redis", lambda: redis)
    monkeypatch.setattr(otp, "get_redis", lambda: redis)
    monkeypatch.setattr(
        otp_atomic, "get_settings", lambda: SimpleNamespace(kms_master_key="6a" * 32)
    )
    try:
        yield service, redis, tenant
    finally:
        monkeypatch.setattr(
            otp_atomic, "get_settings", lambda: SimpleNamespace(kms_master_key="6a" * 32)
        )
        keys = [
            service._redis_key(tenant, kind, PHONE)
            for kind in (
                "dossier_otp",
                "dossier_otp_attempts",
                "dossier_otp_verify_attempts",
                "dossier_session",
            )
        ]
        await redis.delete(*keys)
        await redis.aclose()


async def make_active_challenge(service, phone, tenant):
    """Test-only stand-in for a provider acceptance."""
    challenge = await service.issue_challenge(phone, tenant)
    if not await service.activate_challenge(phone, tenant, challenge):
        raise RuntimeError("Challenge activation failed")
    return challenge.code


@pytest.mark.asyncio
async def test_concurrent_verification_consumes_code_once(environment):
    service, redis, tenant = environment
    code = await make_active_challenge(service, PHONE, tenant)
    stored = await redis.get(service._redis_key(tenant, "dossier_otp", PHONE))
    assert stored != code.encode()
    assert stored != hashlib.sha256(code.encode()).hexdigest().encode()
    outcomes = await asyncio.gather(
        *(service.verify_and_create_session(PHONE, code, tenant) for _ in range(30))
    )
    assert sum(value is not None for value in outcomes) == 1


@pytest.mark.asyncio
async def test_legacy_session_creation_and_separate_verification_are_refused(environment):
    service, redis, tenant = environment
    with pytest.raises(RuntimeError, match="controlled challenge delivery"):
        await service.generate_otp(PHONE, tenant)
    code = await make_active_challenge(service, PHONE, tenant)
    with pytest.raises(RuntimeError, match="atomic verification"):
        await service.create_dossier_session(PHONE, tenant)
    with pytest.raises(RuntimeError, match="atomic verification"):
        await service.verify_otp(PHONE, code, tenant)
    assert await redis.get(service._redis_key(tenant, "dossier_session", PHONE)) is None
    assert await service.verify_and_create_session(PHONE, code, tenant)


@pytest.mark.asyncio
async def test_delivery_returns_receipt_and_code_is_usable_once(environment):
    service, _, tenant = environment
    sent = []

    async def send(actual_tenant, phone, code):
        assert actual_tenant.id == tenant.id and phone == PHONE
        sent.append(code)
        return "provider-receipt"

    assert await issue_and_deliver(service, tenant, PHONE, send) == "provider-receipt"
    assert len(sent) == 1
    assert await service.verify_and_create_session(PHONE, sent[0], tenant)
    assert await service.verify_and_create_session(PHONE, sent[0], tenant) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("ambiguous", [True, False])
async def test_unconfirmed_delivery_revokes_code_and_does_not_leak_it(environment, ambiguous):
    service, redis, tenant = environment
    sent = []

    async def send(actual_tenant, phone, code):
        sent.append(code)
        if ambiguous:
            raise TimeoutError("secret-code=" + code)
        return ""

    with pytest.raises(TrackingDeliveryError) as error:
        await issue_and_deliver(service, tenant, PHONE, send)
    assert len(sent) == 1 and sent[0] not in str(error.value)
    assert await redis.get(service._redis_key(tenant, "dossier_otp", PHONE)) is None
    assert await service.verify_and_create_session(PHONE, sent[0], tenant) is None


@pytest.mark.asyncio
async def test_challenge_cancel_does_not_cancel_replacement(environment):
    service, _, tenant = environment
    first = await service.issue_challenge(PHONE, tenant)
    second = await service.issue_challenge(PHONE, tenant)
    assert first.code not in repr(first) and first.handle not in repr(first)
    assert not await service.cancel_challenge(PHONE, tenant, first)
    assert await service.activate_challenge(PHONE, tenant, second)
    assert await service.verify_and_create_session(PHONE, second.code, tenant)


@pytest.mark.asyncio
async def test_code_cannot_be_verified_before_provider_accepts(environment):
    service, _, tenant = environment
    entered, resume = asyncio.Event(), asyncio.Event()
    sent = []

    async def send(actual_tenant, phone, code):
        sent.append(code)
        entered.set()
        await resume.wait()
        return "provider-receipt"

    delivery = asyncio.create_task(issue_and_deliver(service, tenant, PHONE, send))
    await entered.wait()
    assert await service.verify_and_create_session(PHONE, sent[0], tenant) is None
    resume.set()
    assert await delivery == "provider-receipt"
    assert await service.verify_and_create_session(PHONE, sent[0], tenant)


@pytest.mark.asyncio
async def test_superseded_challenge_cannot_be_activated(environment):
    service, _, tenant = environment
    first = await service.issue_challenge(PHONE, tenant)
    second = await service.issue_challenge(PHONE, tenant)
    assert not await service.activate_challenge(PHONE, tenant, first)
    assert await service.activate_challenge(PHONE, tenant, second)
    assert not await service.activate_challenge(PHONE, tenant, second)


@pytest.mark.asyncio
async def test_concurrent_verification_issues_one_usable_session(environment):
    service, redis, tenant = environment
    code = await make_active_challenge(service, PHONE, tenant)
    results = await asyncio.gather(
        *(service.verify_and_create_session(PHONE, code, tenant) for _ in range(30))
    )
    tokens = [token for token in results if token is not None]
    assert len(tokens) == 1
    assert await service.validate_dossier_session(PHONE, tokens[0], tenant)
    stored = await redis.get(service._redis_key(tenant, "dossier_session", PHONE))
    assert tokens[0].encode() not in stored
    assert await service.verify_and_create_session(PHONE, code, tenant) is None


@pytest.mark.asyncio
async def test_wrong_code_cannot_create_or_replace_a_session(environment):
    service, _, tenant = environment
    code = await make_active_challenge(service, PHONE, tenant)
    invalid = "000000" if code != "000000" else "999999"
    assert await service.verify_and_create_session(PHONE, invalid, tenant) is None
    token = await service.verify_and_create_session(PHONE, code, tenant)
    assert token is not None
    assert await service.verify_and_create_session(PHONE, invalid, tenant) is None
    assert await service.validate_dossier_session(PHONE, token, tenant)


@pytest.mark.asyncio
async def test_atomic_session_verification_enforces_attempt_budget(environment):
    service, _, tenant = environment
    code = await make_active_challenge(service, PHONE, tenant)
    invalid = "000000" if code != "000000" else "999999"
    for _ in range(3):
        assert await service.verify_and_create_session(PHONE, invalid, tenant) is None
    assert await service.verify_and_create_session(PHONE, code, tenant) is None


@pytest.mark.asyncio
async def test_audit_failure_removes_generated_challenge(environment):
    service, redis, tenant = environment
    service._audit.side_effect = RuntimeError("audit unavailable")
    with pytest.raises(RuntimeError, match="audit unavailable"):
        await make_active_challenge(service, PHONE, tenant)
    assert await redis.get(service._redis_key(tenant, "dossier_otp", PHONE)) is None


@pytest.mark.asyncio
async def test_audit_write_must_be_confirmed(environment, monkeypatch):
    service, _, tenant = environment
    service._audit = AtomicDossierOTPService._audit.__get__(service)
    writer = SimpleNamespace(log_action=AsyncMock(return_value=False))
    monkeypatch.setattr(otp_atomic, "get_audit_service", lambda: writer)
    with pytest.raises(RuntimeError, match="OTP audit unavailable"):
        await make_active_challenge(service, PHONE, tenant)
    event = writer.log_action.await_args.args[0]
    assert event.resource_id is None
    assert event.details["tenant_id"] == str(tenant.id)
    assert PHONE not in repr(event)


@pytest.mark.asyncio
async def test_audit_failure_removes_issued_session(environment):
    service, redis, tenant = environment
    code = await make_active_challenge(service, PHONE, tenant)
    service._audit.side_effect = RuntimeError("audit unavailable")
    with pytest.raises(RuntimeError, match="audit unavailable"):
        await service.verify_and_create_session(PHONE, code, tenant)
    assert await redis.get(service._redis_key(tenant, "dossier_session", PHONE)) is None
    assert await redis.get(service._redis_key(tenant, "dossier_otp", PHONE)) is None


@pytest.mark.asyncio
async def test_failed_audit_does_not_delete_newer_identical_code(environment, monkeypatch):
    service, _, tenant = environment
    monkeypatch.setattr(otp_atomic.secrets, "randbelow", lambda _: 123456)
    entered, resume = asyncio.Event(), asyncio.Event()
    count = 0

    async def audit(*args, **kwargs):
        nonlocal count
        count += 1
        if count == 1:
            entered.set()
            await resume.wait()
            raise RuntimeError("audit unavailable")

    service._audit.side_effect = audit
    first = asyncio.create_task(make_active_challenge(service, PHONE, tenant))
    await entered.wait()
    second_code = await make_active_challenge(service, PHONE, tenant)
    resume.set()
    with pytest.raises(RuntimeError, match="audit unavailable"):
        await first
    assert await service.verify_and_create_session(PHONE, second_code, tenant)


@pytest.mark.asyncio
async def test_concurrent_wrong_attempts_cannot_bruteforce_or_reuse(environment):
    service, _, tenant = environment
    code = await make_active_challenge(service, PHONE, tenant)
    invalid = "000000" if code != "000000" else "999999"
    assert not any(
        await asyncio.gather(
            *(service.verify_and_create_session(PHONE, invalid, tenant) for _ in range(20))
        )
    )
    assert await service.verify_and_create_session(PHONE, code, tenant) is None


@pytest.mark.asyncio
async def test_generation_budget_is_atomic_and_not_bypassed_by_new_code(environment):
    service, _, tenant = environment
    outcomes = await asyncio.gather(
        *(make_active_challenge(service, PHONE, tenant) for _ in range(15)), return_exceptions=True
    )
    # A newer challenge can supersede an earlier one before activation.
    assert 1 <= sum(isinstance(value, str) for value in outcomes) <= 3
    assert sum(isinstance(value, RateLimitExceededError) for value in outcomes) == 12
    assert (
        sum(
            isinstance(value, RuntimeError) and str(value) == "Challenge activation failed"
            for value in outcomes
        )
        + sum(isinstance(value, str) for value in outcomes)
        == 3
    )
    with pytest.raises(RateLimitExceededError):
        await make_active_challenge(service, PHONE, tenant)


@pytest.mark.asyncio
async def test_expired_codes_and_missing_key_are_rejected(environment, monkeypatch):
    service, redis, tenant = environment
    code = await make_active_challenge(service, PHONE, tenant)
    await redis.pexpire(service._redis_key(tenant, "dossier_otp", PHONE), 20)
    await asyncio.sleep(0.05)
    assert await service.verify_and_create_session(PHONE, code, tenant) is None
    monkeypatch.setattr(otp_atomic, "get_settings", lambda: SimpleNamespace(kms_master_key=""))
    with pytest.raises(RuntimeError, match="OTP key unavailable"):
        await make_active_challenge(service, PHONE, tenant)


@pytest.mark.asyncio
async def test_corrupt_or_persistent_budget_fails_closed(environment):
    service, redis, tenant = environment
    budget = service._redis_key(tenant, "dossier_otp_attempts", PHONE)
    await redis.set(budget, "1")
    with pytest.raises(ResponseError, match="invalid OTP generation budget"):
        await make_active_challenge(service, PHONE, tenant)
    assert await redis.get(service._redis_key(tenant, "dossier_otp", PHONE)) is None


@pytest.mark.asyncio
async def test_code_is_bound_to_institution_id_even_if_slug_is_reused(environment):
    service, redis, tenant = environment
    code = await make_active_challenge(service, PHONE, tenant)
    replacement = TenantContext(
        id=uuid.uuid4(), slug=tenant.slug, name="Replacement", status="active", whatsapp_config=None
    )
    try:
        assert await service.verify_and_create_session(PHONE, code, replacement) is None
        assert await service.verify_and_create_session(PHONE, code, tenant) is not None
        assert await service.verify_and_create_session(
            PHONE, await make_active_challenge(service, PHONE, replacement), replacement
        )
    finally:
        await redis.delete(
            *(
                service._redis_key(replacement, kind, PHONE)
                for kind in ("dossier_otp", "dossier_otp_attempts", "dossier_otp_verify_attempts")
            )
        )


@pytest.mark.asyncio
async def test_malformed_input_uses_attempt_budget_but_correct_code_can_still_work(environment):
    service, _, tenant = environment
    code = await make_active_challenge(service, PHONE, tenant)
    assert await service.verify_and_create_session(PHONE, "12", tenant) is None
    assert await service.verify_and_create_session(PHONE, "é" * 6, tenant) is None
    assert await service.verify_and_create_session(PHONE, code, tenant) is not None


@pytest.mark.asyncio
async def test_persistent_verification_counter_is_rejected(environment):
    service, redis, tenant = environment
    code = await make_active_challenge(service, PHONE, tenant)
    key = service._redis_key(tenant, "dossier_otp_verify_attempts", PHONE)
    await redis.set(key, "1")
    with pytest.raises(ResponseError, match="invalid OTP verification budget"):
        await service.verify_and_create_session(PHONE, code, tenant)


@pytest.mark.asyncio
async def test_tenant_and_phone_budgets_are_independent(environment):
    service, redis, tenant = environment
    other = TenantContext(
        id=uuid.uuid4(),
        slug="otpfixture" + uuid.uuid4().hex,
        name="Other",
        status="active",
        whatsapp_config=None,
    )
    phone_b = "+212600000002"
    try:
        for _ in range(3):
            await make_active_challenge(service, PHONE, tenant)
        with pytest.raises(RateLimitExceededError):
            await make_active_challenge(service, PHONE, tenant)
        tenant_b_code = await make_active_challenge(service, PHONE, other)
        phone_b_code = await make_active_challenge(service, phone_b, tenant)
        assert await service.verify_and_create_session(PHONE, tenant_b_code, other)
        assert await service.verify_and_create_session(phone_b, phone_b_code, tenant)
    finally:
        keys = [
            service._redis_key(t, kind, phone)
            for t, phone in ((other, PHONE), (tenant, phone_b))
            for kind in ("dossier_otp", "dossier_otp_attempts", "dossier_otp_verify_attempts")
        ]
        await redis.delete(*keys)


@pytest.mark.asyncio
async def test_replaced_session_cannot_validate_and_token_is_not_stored(environment):
    service, redis, tenant = environment
    first_code = await make_active_challenge(service, PHONE, tenant)
    first = await service.verify_and_create_session(PHONE, first_code, tenant)
    key = service._redis_key(tenant, "dossier_session", PHONE)
    stored = await redis.get(key)
    assert first.encode() not in stored
    assert PHONE.encode() not in stored
    assert await service.validate_dossier_session(PHONE, first, tenant)
    second_code = await make_active_challenge(service, PHONE, tenant)
    second = await service.verify_and_create_session(PHONE, second_code, tenant)
    assert first != second
    await redis.expire(key, 10)
    assert not await service.validate_dossier_session(PHONE, first, tenant)
    assert 0 < await redis.ttl(key) <= 10
    assert await service.validate_dossier_session(PHONE, second, tenant)
    assert await redis.ttl(key) > 1700
    assert not await service.invalidate_session_if_matches(PHONE, tenant, expected_token=first)
    assert await service.validate_dossier_session(PHONE, second, tenant)
    assert await service.invalidate_session_if_matches(PHONE, tenant, expected_token=second)
    assert not await service.validate_dossier_session(PHONE, second, tenant)


@pytest.mark.asyncio
async def test_session_with_missing_expiration_is_rejected(environment):
    service, redis, tenant = environment
    code = await make_active_challenge(service, PHONE, tenant)
    token = await service.verify_and_create_session(PHONE, code, tenant)
    key = service._redis_key(tenant, "dossier_session", PHONE)
    await redis.persist(key)
    assert not await service.validate_dossier_session(PHONE, token, tenant)


def test_subject_keys_share_cluster_slot_without_exposing_phone():
    tenant = TenantContext(
        id=uuid.uuid4(), slug="fixture", name="Fixture", status="active", whatsapp_config=None
    )
    keys = [
        subject_key(tenant, PHONE, kind, "6a" * 32)
        for kind in (
            "state",
            "dossier_otp",
            "dossier_otp_attempts",
            "dossier_otp_verify_attempts",
            "dossier_session",
        )
    ]
    keys.append(keys[0] + ":guard")
    assert all(PHONE not in key for key in keys)
    assert len({key_slot(key.encode()) for key in keys}) == 1


@pytest.mark.asyncio
async def test_regeneration_does_not_reset_failed_verification_budget(environment):
    service, redis, tenant = environment
    first = await make_active_challenge(service, PHONE, tenant)
    invalid = "000000" if first != "000000" else "999999"
    for _ in range(3):
        assert not await service.verify_and_create_session(PHONE, invalid, tenant)
    replacement = await make_active_challenge(service, PHONE, tenant)
    assert not await service.verify_and_create_session(PHONE, replacement, tenant)
    key = service._redis_key(tenant, "dossier_otp_verify_attempts", PHONE)
    assert await redis.ttl(key) > 800
