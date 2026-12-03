"""Exercise queued logins that passed the first lockout check concurrently."""

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.core.exceptions import AccountLockedError, AuthenticationError
from app.services.auth.service import AuthService, MAX_LOGIN_ATTEMPTS


@pytest.mark.asyncio
async def test_queued_login_attempts_recheck_lockout_under_account_lock():
    count = MAX_LOGIN_ATTEMPTS + 4
    arrived = 0
    initial_checks_done = asyncio.Event()
    lock = asyncio.Lock()
    failures = 0
    admin = SimpleNamespace(id=uuid.uuid4(), password_hash="synthetic")
    verify = MagicMock(return_value=False)

    class LockedSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            lock.release()

        async def execute(self, _query):
            await lock.acquire()
            return SimpleNamespace(scalar_one_or_none=lambda: admin)

    async def check(_email):
        nonlocal arrived
        if arrived < count:
            arrived += 1
            if arrived == count:
                initial_checks_done.set()
            await initial_checks_done.wait()
            return
        if failures >= MAX_LOGIN_ATTEMPTS:
            raise AccountLockedError(remaining_seconds=1800)

    async def record_failure(_email):
        nonlocal failures
        failures += 1

    service = AuthService()
    with patch("app.services.auth.service.get_session_factory", return_value=LockedSession), \
         patch.object(service, "_check_rate_limit", side_effect=check), \
         patch.object(service, "_record_failed_attempt", side_effect=record_failure), \
         patch.object(service, "verify_password", verify):
        outcomes = await asyncio.wait_for(asyncio.gather(*(
            service.login("fiction@example.org", "incorrect") for _ in range(count)
        ), return_exceptions=True), timeout=5)

    assert sum(isinstance(item, AuthenticationError) for item in outcomes) == MAX_LOGIN_ATTEMPTS
    assert sum(isinstance(item, AccountLockedError) for item in outcomes) == count - MAX_LOGIN_ATTEMPTS
    assert verify.call_count == MAX_LOGIN_ATTEMPTS
