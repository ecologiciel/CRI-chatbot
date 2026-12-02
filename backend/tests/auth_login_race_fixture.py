"""Compare queued logins with real disposable PostgreSQL and Redis.

Run only in a dedicated fixture network; candidate source is supplied via
environment by the caller, never by a production service.
"""
import asyncio
import hashlib
import os
from pathlib import Path
import uuid
from unittest.mock import patch

from sqlalchemy import text

from app.core.config import get_settings
from app.core.database import get_engine
from app.core.exceptions import AccountLockedError, AuthenticationError
from app.core.redis import close_redis, get_redis, init_redis
from app.models.tenant import Tenant  # noqa: F401
import app.services.auth.service as auth_module


async def main():
    settings = get_settings()
    if (settings.postgres_host != "fixture-db" or settings.postgres_db != "ragtest_auth_race"
            or settings.redis_host != "fixture-redis"):
        raise RuntimeError("Refusing non-fixture services")
    engine = get_engine()
    await init_redis()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TYPE public.adminrole AS ENUM ('admin_tenant')"))
            await conn.execute(text("""CREATE TABLE public.admins (
                id uuid PRIMARY KEY, email varchar(255) NOT NULL, password_hash varchar(255) NOT NULL,
                full_name varchar(255) NOT NULL, role public.adminrole NOT NULL, tenant_id uuid,
                is_active boolean NOT NULL, last_login timestamptz,
                created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now())"""))
            await conn.execute(text("""INSERT INTO public.admins
                (id,email,password_hash,full_name,role,tenant_id,is_active)
                VALUES (:id,'fixture@example.org','fixture','Fixture','admin_tenant',:tenant,true)"""),
                {"id": uuid.uuid4(), "tenant": uuid.uuid4()})

        async def exercise():
            await get_redis().delete("auth:login_attempts:fixture@example.org", "auth:lockout:fixture@example.org")
            service = auth_module.AuthService()
            original_check = service._check_rate_limit
            seen = set()
            ready = asyncio.Event()
            count = auth_module.MAX_LOGIN_ATTEMPTS + 4
            checks = 0

            async def gated_check(email):
                task = asyncio.current_task()
                first = task not in seen
                await original_check(email)
                if first:
                    seen.add(task)
                    if len(seen) == count:
                        ready.set()
                    await ready.wait()

            def reject_password(_plain, _hashed):
                nonlocal checks
                checks += 1
                return False

            with patch.object(service, "_check_rate_limit", side_effect=gated_check), \
                 patch.object(service, "verify_password", side_effect=reject_password):
                outcomes = await asyncio.wait_for(asyncio.gather(*(
                    service.login("fixture@example.org", "wrong") for _ in range(count)
                ), return_exceptions=True), timeout=25)
            return checks, sum(isinstance(x, AuthenticationError) for x in outcomes), sum(
                isinstance(x, AccountLockedError) for x in outcomes)

        current = Path(auth_module.__file__).read_text(encoding="utf-8")
        if os.environ.get("FIXTURE_EXACT_IMAGE") == "1":
            candidate = current
        else:
            before = await exercise()
            assert before == (9, 9, 0), before
            anchor = "            if not self.verify_password(password, admin.password_hash):\n"
            insertion = ("            # Requests can pass the first check together and queue on this\n"
                         "            # account's row lock. Another request may have locked the account\n"
                         "            # while they waited, so check again before verifying a password.\n"
                         "            await self._check_rate_limit(email)\n\n")
            assert current.count(anchor) == 1
            candidate = current.replace(anchor, insertion + anchor)
        assert hashlib.sha256(candidate.encode()).hexdigest() == os.environ["FIXTURE_CANDIDATE_SHA256"]
        if os.environ.get("FIXTURE_EXACT_IMAGE") != "1":
            exec(compile(candidate, "candidate_auth_service", "exec"), auth_module.__dict__)
        after = await exercise()
        assert after == (5, 5, 4), after
        print("PASS: real PostgreSQL row lock and Redis lockout: candidate 5 checks and 4 locked")
    finally:
        await close_redis()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
