"""Real JWT/session and tenant isolation against disposable PostgreSQL and Redis."""
import os
import uuid
from unittest.mock import AsyncMock, patch
from urllib.parse import urlparse

import pytest
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.tenant import TenantContext
from app.main import app
from app.models.admin import Admin
from app.models.enums import AdminRole, TenantStatus
from app.models.tenant import Tenant
from app.services.auth.jwt import JWTManager
from app.services.auth.session_manager import SessionManager

DB_URL = os.getenv("TEST_USAGE_DB_URL")
REDIS_URL = os.getenv("TEST_USAGE_REDIS_URL")
pytestmark = pytest.mark.skipif(not DB_URL or not REDIS_URL, reason="requires disposable PostgreSQL and Redis")


@pytest.mark.asyncio
async def test_real_admin_sessions_cannot_read_another_institution():
    if make_url(DB_URL).host != "fixture-db" or make_url(DB_URL).database != "ragtest_usage":
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    if urlparse(REDIS_URL).hostname != "fixture-redis":
        raise RuntimeError("Refusing non-fixture Redis")
    engine = create_async_engine(DB_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    redis = aioredis.from_url(REDIS_URL, decode_responses=True)
    manager = SessionManager(redis)
    suffix = uuid.uuid4().hex[:10]
    tenants = [TenantContext(uuid.uuid4(), f"fixture{x}{suffix}", "Fixture", "active", None) for x in ("a", "b")]
    admins = [uuid.uuid4(), uuid.uuid4()]
    viewer_id = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda c: Tenant.__table__.create(c, checkfirst=True))
            await conn.run_sync(lambda c: Admin.__table__.create(c, checkfirst=True))
        async with factory() as session:
            session.add_all([Tenant(id=t.id, slug=t.slug, name=t.name, region="fixture", status=TenantStatus.active) for t in tenants])
            await session.flush()
            session.add_all([Admin(id=ident, email=f"{ident}@example.invalid", password_hash="fixture", full_name="Fixture",
                                   role=AdminRole.admin_tenant, tenant_id=tenant.id, is_active=True)
                             for ident, tenant in zip(admins, tenants, strict=True)])
            session.add(Admin(id=viewer_id, email=f"{viewer_id}@example.invalid", password_hash="fixture", full_name="Viewer",
                              role=AdminRole.viewer, tenant_id=tenants[0].id, is_active=True))
            await session.commit()
        for tenant, value in zip(tenants, ("111", "222"), strict=True):
            await redis.hset(f"{tenant.redis_prefix}:ai:costs:2026-11", mapping={"input_tokens": value, "request_count": "1"})
        tokens = []
        for ident, tenant in zip(admins, tenants, strict=True):
            token, jti = JWTManager.create_access_token(ident, AdminRole.admin_tenant.value, tenant.id)
            await manager.register_session(str(ident), jti, "127.0.0.1")
            tokens.append(token)
        viewer_token, viewer_jti = JWTManager.create_access_token(viewer_id, AdminRole.viewer.value, tenants[0].id)
        await manager.register_session(str(viewer_id), viewer_jti, "127.0.0.1")
        with patch("app.core.tenant.get_session_factory", return_value=factory), \
             patch("app.core.rbac.get_session_factory", return_value=factory), \
             patch("app.services.auth.session_manager.get_session_manager", return_value=manager), \
             patch("app.api.v1.analytics.get_redis", return_value=redis), \
             patch("app.core.audit_middleware._fire_audit", AsyncMock(return_value=True)):
            async with AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="http://test") as client:
                url = "/api/v1/dashboard/analytics/ai-usage?month=2026-11"
                for i, expected in enumerate((111, 222)):
                    headers = {"X-Tenant-ID": str(tenants[i].id), "Authorization": f"Bearer {tokens[i]}"}
                    response = await client.get(url, headers=headers)
                    assert response.status_code == 200 and response.json()["input_tokens"] == expected
                switched = await client.get(url, headers={"X-Tenant-ID": str(tenants[1].id), "Authorization": f"Bearer {tokens[0]}"})
                assert switched.status_code == 403 and "222" not in switched.text
                assert (await client.get(url, headers={"X-Tenant-ID": str(tenants[0].id)})).status_code == 401
                denied = await client.get(url, headers={"X-Tenant-ID": str(tenants[0].id), "Authorization": f"Bearer {viewer_token}"})
                assert denied.status_code == 403 and "111" not in denied.text
                await manager.invalidate_session(str(admins[0]))
                revoked = await client.get(url, headers={"X-Tenant-ID": str(tenants[0].id), "Authorization": f"Bearer {tokens[0]}"})
                assert revoked.status_code == 401 and "111" not in revoked.text
    finally:
        await redis.aclose()
        await engine.dispose()
