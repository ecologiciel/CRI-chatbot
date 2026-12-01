"""Staged atomic OTP primitive; the public tracking route remains disabled.

This primitive does not send codes or establish a delivery guarantee. It must
not be connected to the conversation flow until delivery and session handling
have separately been reviewed and tested.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass, field

from app.core.config import get_settings
from app.core.exceptions import RateLimitExceededError
from app.core.metrics import OTP_ATTEMPTS, OTP_FAILURES, OTP_SUCCESS, RATE_LIMIT_TRIGGERED
from app.core.redis import get_redis
from app.core.tenant import TenantContext
from app.core.tracking_identity import subject_key
from app.schemas.audit import AuditLogCreate
from app.services.audit.service import get_audit_service
from app.services.dossier.otp import (
    ATTEMPT_WINDOW,
    MAX_OTP_ATTEMPTS,
    OTP_TTL,
    SESSION_TOKEN_BYTES,
    SESSION_TTL,
    DossierOTPService,
)

_PHONE = re.compile(r"\+[1-9][0-9]{6,14}\Z", re.ASCII)
_CODE = re.compile(r"[0-9]{6}\Z", re.ASCII)
_SESSION = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)


@dataclass(frozen=True, slots=True)
class IssuedChallenge:
    """Transient challenge: neither the code nor the handle belongs in logs."""

    code: str = field(repr=False)
    handle: str = field(repr=False)


# Each script runs entirely within Redis. A generation budget is independent
# of the verification budget; creating a new code cannot remove that budget.
_GENERATE = """
local count = redis.call('GET', KEYS[2])
if count then
  local parsed = tonumber(count)
  if not parsed or parsed < 0 or parsed ~= math.floor(parsed) or redis.call('TTL', KEYS[2]) < 0 then
    return redis.error_reply('invalid OTP generation budget')
  end
  if parsed >= tonumber(ARGV[2]) then return 0 end
  redis.call('INCR', KEYS[2])
else
  redis.call('SET', KEYS[2], '1', 'EX', ARGV[3])
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[4])
return 1
"""

_VERIFY = """
local stored = redis.call('GET', KEYS[1])
if not stored or string.sub(stored, 1, 2) ~= 'A:' then return 0 end
local ttl = redis.call('PTTL', KEYS[1])
if ttl <= 0 then return 0 end
local count = redis.call('GET', KEYS[2])
if count then
  local parsed = tonumber(count)
  if not parsed or parsed < 0 or parsed ~= math.floor(parsed) or redis.call('PTTL', KEYS[2]) < 0 then
    return redis.error_reply('invalid OTP verification budget')
  end
  if parsed >= tonumber(ARGV[2]) then redis.call('DEL', KEYS[1]); return 0 end
end
if string.sub(stored, 1, #ARGV[1] + 3) == 'A:' .. ARGV[1] .. ':'
   and string.len(stored) == #ARGV[1] + 35 then
  -- When requested, issue the session in the same atomic operation that
  -- consumes the challenge. Set before deleting so a failed write leaves
  -- no successful verification without a corresponding session.
  if ARGV[4] then redis.call('SET', KEYS[3], ARGV[4], 'EX', ARGV[5]) end
  redis.call('DEL', KEYS[1], KEYS[2])
  return 1
end
local attempts = redis.call('INCR', KEYS[2])
if attempts == 1 then redis.call('EXPIRE', KEYS[2], ARGV[3]) end
if attempts >= tonumber(ARGV[2]) then redis.call('DEL', KEYS[1]) end
return 0
"""

_CHECK_SESSION = """
local stored = redis.call('GET', KEYS[1])
if not stored or stored ~= ARGV[1] then return 0 end
if redis.call('TTL', KEYS[1]) < 0 then return 0 end
redis.call('EXPIRE', KEYS[1], ARGV[2])
return 1
"""

_DELETE_SESSION = """
local stored = redis.call('GET', KEYS[1])
if not stored or stored ~= ARGV[1] then return 0 end
redis.call('DEL', KEYS[1])
return 1
"""

_DELETE_CHALLENGE = """
local stored = redis.call('GET', KEYS[1])
if not stored or (stored ~= 'P:' .. ARGV[1] and stored ~= 'A:' .. ARGV[1]) then return 0 end
redis.call('DEL', KEYS[1])
return 1
"""

_ACTIVATE_CHALLENGE = """
local stored = redis.call('GET', KEYS[1])
if not stored or stored ~= 'P:' .. ARGV[1] or redis.call('PTTL', KEYS[1]) <= 0 then return 0 end
redis.call('SET', KEYS[1], 'A:' .. ARGV[1], 'KEEPTTL')
return 1
"""


class AtomicDossierOTPService(DossierOTPService):
    """One-time codes with atomic generation and verification budgets."""

    async def _audit(self, tenant, action, phone, *, details=None):
        """Fail closed when the durable audit write cannot be confirmed."""
        accepted = await get_audit_service().log_action(
            AuditLogCreate(
                tenant_slug=tenant.slug,
                user_id=None,
                user_type="whatsapp_user",
                action=action,
                resource_type="dossier_otp",
                resource_id=None,
                details={
                    **(details or {}),
                    "tenant_id": str(tenant.id),
                    "subject_ref": hashlib.sha256(
                        self._redis_key(tenant, "audit_subject", phone).encode("ascii")
                    ).hexdigest(),
                },
            )
        )
        if accepted is not True:
            raise RuntimeError("OTP audit unavailable")

    @staticmethod
    def _redis_key(tenant, key_type, identifier):
        try:
            return subject_key(tenant, identifier, key_type, get_settings().kms_master_key)
        except ValueError as exc:
            raise RuntimeError("OTP key or tracking context unavailable") from exc

    @staticmethod
    def _digest(phone, code, tenant, *, purpose=b"dossier-otp-v1"):
        if not isinstance(phone, str) or not _PHONE.fullmatch(phone):
            raise ValueError("Invalid phone number")
        try:
            key = bytes.fromhex(get_settings().kms_master_key)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("OTP key unavailable") from exc
        if len(key) != 32:
            raise RuntimeError("OTP key unavailable")
        message = (
            purpose
            + b"\0"
            + tenant.id.bytes
            + b"\0"
            + phone.encode("ascii")
            + b"\0"
            + code.encode("ascii")
        )
        return "v1:" + hmac.new(key, message, hashlib.sha256).hexdigest()

    async def generate_otp(self, phone, tenant):
        raise RuntimeError("Use the controlled challenge delivery flow")

    async def issue_challenge(self, phone, tenant):
        code = f"{secrets.randbelow(1_000_000):06d}"
        digest = self._digest(phone, code, tenant)
        challenge = digest + ":" + secrets.token_hex(16)
        redis = get_redis()
        result = await redis.eval(
            _GENERATE,
            3,
            self._redis_key(tenant, "dossier_otp", phone),
            self._redis_key(tenant, "dossier_otp_attempts", phone),
            self._redis_key(tenant, "dossier_otp_verify_attempts", phone),
            "P:" + challenge,
            MAX_OTP_ATTEMPTS,
            ATTEMPT_WINDOW,
            OTP_TTL,
        )
        OTP_ATTEMPTS.labels(tenant=tenant.slug).inc()
        if result != 1:
            OTP_FAILURES.labels(tenant=tenant.slug).inc()
            RATE_LIMIT_TRIGGERED.labels(tenant=tenant.slug, level="otp").inc()
            raise RateLimitExceededError("OTP rate limit exceeded. Try again later.")
        try:
            await self._audit(tenant, "otp_generate", phone)
        except BaseException:
            # Do not delete a newer challenge generated concurrently.
            try:
                await redis.eval(
                    _DELETE_CHALLENGE,
                    1,
                    self._redis_key(tenant, "dossier_otp", phone),
                    challenge,
                )
            except Exception:
                self._logger.warning("otp_challenge_cleanup_failed", tenant=tenant.slug)
            raise
        return IssuedChallenge(code=code, handle=challenge)

    async def cancel_challenge(self, phone, tenant, challenge):
        """Revoke only the precise challenge issued by the caller."""
        if not isinstance(challenge, IssuedChallenge):
            raise ValueError("Invalid challenge")
        digest = self._digest(phone, challenge.code, tenant)
        if not re.fullmatch(re.escape(digest) + r":[0-9a-f]{32}", challenge.handle, re.ASCII):
            raise ValueError("Invalid challenge")
        removed = await get_redis().eval(
            _DELETE_CHALLENGE,
            1,
            self._redis_key(tenant, "dossier_otp", phone),
            challenge.handle,
        )
        await self._audit(tenant, "otp_cancel", phone, details={"removed": bool(removed)})
        return removed == 1

    async def activate_challenge(self, phone, tenant, challenge):
        """Activate only the unexpired, still-current issued challenge."""
        if not isinstance(challenge, IssuedChallenge):
            raise ValueError("Invalid challenge")
        digest = self._digest(phone, challenge.code, tenant)
        if not re.fullmatch(re.escape(digest) + r":[0-9a-f]{32}", challenge.handle, re.ASCII):
            raise ValueError("Invalid challenge")
        activated = await get_redis().eval(
            _ACTIVATE_CHALLENGE,
            1,
            self._redis_key(tenant, "dossier_otp", phone),
            challenge.handle,
        )
        return activated == 1

    async def verify_otp(self, phone, otp_code, tenant):
        raise RuntimeError("Use atomic verification and session creation")

    async def create_dossier_session(self, phone, tenant):
        raise RuntimeError("Use atomic verification and session creation")

    async def verify_and_create_session(self, phone, otp_code, tenant):
        """Consume a valid challenge and issue exactly one bound session.

        A caller must use this combined operation instead of calling
        ``verify_otp`` and ``create_dossier_session`` separately. A missing,
        invalid or already consumed code returns no token.
        """
        valid_format = isinstance(otp_code, str) and _CODE.fullmatch(otp_code)
        digest = self._digest(phone, otp_code if valid_format else "invalid", tenant)
        token = secrets.token_hex(SESSION_TOKEN_BYTES)
        session_digest = self._digest(phone, token, tenant, purpose=b"dossier-session-v1")
        result = await get_redis().eval(
            _VERIFY,
            3,
            self._redis_key(tenant, "dossier_otp", phone),
            self._redis_key(tenant, "dossier_otp_verify_attempts", phone),
            self._redis_key(tenant, "dossier_session", phone),
            digest,
            MAX_OTP_ATTEMPTS,
            ATTEMPT_WINDOW,
            session_digest,
            SESSION_TTL,
        )
        OTP_ATTEMPTS.labels(tenant=tenant.slug).inc()
        if result != 1:
            OTP_FAILURES.labels(tenant=tenant.slug).inc()
            await self._audit(
                tenant, "otp_verify_fail", phone, details={"reason": "invalid_or_expired"}
            )
            return None
        OTP_SUCCESS.labels(tenant=tenant.slug).inc()
        try:
            await self._audit(tenant, "otp_session_created", phone)
        except BaseException:
            # Never revoke a newer session from a concurrent successful flow.
            try:
                await get_redis().eval(
                    _DELETE_SESSION,
                    1,
                    self._redis_key(tenant, "dossier_session", phone),
                    session_digest,
                )
            except Exception:
                self._logger.warning("otp_session_cleanup_failed", tenant=tenant.slug)
            raise
        return token

    async def validate_dossier_session(self, phone, session_token, tenant):
        if not isinstance(session_token, str) or not _SESSION.fullmatch(session_token):
            return False
        digest = self._digest(phone, session_token, tenant, purpose=b"dossier-session-v1")
        return (
            await get_redis().eval(
                _CHECK_SESSION,
                1,
                self._redis_key(tenant, "dossier_session", phone),
                digest,
                SESSION_TTL,
            )
            == 1
        )

    async def invalidate_session(self, phone: str, tenant: TenantContext) -> None:
        """Reject the inherited unconditional-delete interface for atomic sessions."""
        raise RuntimeError("Atomic session invalidation requires the expected token")

    async def invalidate_session_if_matches(self, phone, tenant, *, expected_token):
        if not isinstance(expected_token, str) or not _SESSION.fullmatch(expected_token):
            return False
        digest = self._digest(phone, expected_token, tenant, purpose=b"dossier-session-v1")
        removed = await get_redis().eval(
            _DELETE_SESSION, 1, self._redis_key(tenant, "dossier_session", phone), digest
        )
        if removed == 1:
            await self._audit(tenant, "dossier_session_invalidate", phone)
            return True
        return False
