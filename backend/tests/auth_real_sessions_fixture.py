"""HTTP auth/session isolation with disposable PostgreSQL and Redis only."""
import asyncio
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.api.v1.auth import router
from app.core.config import get_settings
from app.core.database import get_engine
from app.core.exceptions import AuthenticationError
from app.core.redis import close_redis, init_redis
from app.models.tenant import Tenant  # noqa: F401  (register ORM relationship)
from app.services.auth.jwt import JWTManager
from app.services.auth.service import AuthService


async def main():
    settings = get_settings()
    if (settings.postgres_host != "fixture-db" or settings.postgres_db != "ragtest_auth"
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
            ids = [uuid.uuid4(), uuid.uuid4()]
            for i in range(2):
                await conn.execute(text("""INSERT INTO public.admins
                    (id,email,password_hash,full_name,role,tenant_id,is_active)
                    VALUES (:id,:email,:password,'Fixture','admin_tenant',:tenant,true)"""),
                    {"id": ids[i], "email": f"fixture{i}@example.invalid",
                     "password": AuthService.hash_password("Fixture-password-42!"), "tenant": uuid.uuid4()})

        api = FastAPI()
        api.include_router(router)
        @api.exception_handler(AuthenticationError)
        async def handle_auth(_request: Request, _exc: AuthenticationError):
            return JSONResponse({"message": "authentication failed"}, status_code=401)
        async with AsyncClient(transport=ASGITransport(app=api, client=("127.0.0.1", 1234)), base_url="http://fixture") as client:
            tokens = []
            for i in range(2):
                login = await client.post("/auth/login", json={"email": f"fixture{i}@example.invalid", "password": "Fixture-password-42!"})
                assert login.status_code == 200, login.text
                tokens.append(login.json())
            a, b = tokens
            claims_a = JWTManager.verify_token(a["access_token"])
            claims_b = JWTManager.verify_token(b["access_token"])
            assert claims_a["sub"] != claims_b["sub"] and claims_a["tenant_id"] != claims_b["tenant_id"]
            rejected = await client.post("/auth/logout", headers={"Authorization": "Bearer " + a["access_token"]},
                                         json={"refresh_token": b["refresh_token"]})
            assert rejected.status_code == 401
            refreshed = await client.post("/auth/refresh", json={"refresh_token": b["refresh_token"]})
            assert refreshed.status_code == 200, refreshed.text
            rotated = refreshed.json()
            assert JWTManager.verify_token(rotated["access_token"])["sub"] == claims_b["sub"]
            logout = await client.post("/auth/logout", headers={"Authorization": "Bearer " + a["access_token"]},
                                       json={"refresh_token": a["refresh_token"]})
            assert logout.status_code == 204
            still_active = await client.get("/auth/me", headers={"Authorization": "Bearer " + rotated["access_token"]})
            assert still_active.status_code == 200
        print("PASS: real PostgreSQL/Redis HTTP sessions reject cross-account logout and preserve the other account")
    finally:
        await close_redis()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
