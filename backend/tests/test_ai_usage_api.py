"""The usage view is tenant scoped, best effort, and never a billing statement."""
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.rbac import get_current_admin
from app.core.tenant import TenantContext
from app.main import app
from app.models.enums import AdminRole
from app.schemas.auth import AdminTokenPayload

TENANT = TenantContext(uuid.uuid4(), "fixture_a", "Fixture", "active", None)


def admin(role):
    return AdminTokenPayload(sub=str(uuid.uuid4()), role=role, tenant_id=str(TENANT.id),
                             exp=9999999999, iat=1700000000, jti=str(uuid.uuid4()), type="access")


@pytest.mark.asyncio
async def test_missing_and_observed_counters_are_distinct_and_not_cached():
    app.dependency_overrides[get_current_admin] = lambda: admin(AdminRole.admin_tenant.value)
    redis = MagicMock()
    redis.hgetall = AsyncMock(side_effect=[{}, {"input_tokens": "120", "output_tokens": "8", "request_count": "2"}])
    try:
        with patch("app.core.middleware.TenantResolver") as resolver, patch("app.api.v1.analytics.get_redis", return_value=redis):
            resolver.from_tenant_id_header = AsyncMock(return_value=TENANT)
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                url = "/api/v1/dashboard/analytics/ai-usage?month=2026-11"
                headers = {"X-Tenant-ID": str(TENANT.id), "Authorization": "Bearer fixture"}
                absent = await client.get(url, headers=headers)
                present = await client.get(url, headers=headers)
                invalid_month = await client.get("/api/v1/dashboard/analytics/ai-usage?month=2026-13", headers=headers)
        assert absent.status_code == present.status_code == 200
        assert invalid_month.status_code == 422
        assert absent.headers["cache-control"] == present.headers["cache-control"] == "no-store"
        assert absent.json() == {"month": "2026-11", "available": False, "input_tokens": None,
                                 "output_tokens": None, "embedding_tokens": None, "request_count": None}
        assert present.json() == {"month": "2026-11", "available": True, "input_tokens": 120,
                                  "output_tokens": 8, "embedding_tokens": 0, "request_count": 2}
        assert redis.hgetall.await_args.args == (f"{TENANT.redis_prefix}:ai:costs:2026-11",)
    finally:
        app.dependency_overrides.pop(get_current_admin, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [AdminRole.viewer.value, AdminRole.supervisor.value])
async def test_non_admin_cannot_read_usage(role):
    app.dependency_overrides[get_current_admin] = lambda: admin(role)
    redis = MagicMock()
    redis.hgetall = AsyncMock()
    try:
        with patch("app.core.middleware.TenantResolver") as resolver, patch("app.api.v1.analytics.get_redis", return_value=redis):
            resolver.from_tenant_id_header = AsyncMock(return_value=TENANT)
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                result = await client.get("/api/v1/dashboard/analytics/ai-usage", headers={"X-Tenant-ID": str(TENANT.id)})
        assert result.status_code == 403
        redis.hgetall.assert_not_awaited()
    finally:
        app.dependency_overrides.pop(get_current_admin, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [{"request_count": "-1"}, {"input_tokens": "9007199254740992"}, {"output_tokens": "secret"}])
async def test_invalid_counters_fail_closed_without_leak(data):
    app.dependency_overrides[get_current_admin] = lambda: admin(AdminRole.admin_tenant.value)
    redis = MagicMock()
    redis.hgetall = AsyncMock(return_value=data)
    try:
        with patch("app.core.middleware.TenantResolver") as resolver, patch("app.api.v1.analytics.get_redis", return_value=redis):
            resolver.from_tenant_id_header = AsyncMock(return_value=TENANT)
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                result = await client.get("/api/v1/dashboard/analytics/ai-usage", headers={"X-Tenant-ID": str(TENANT.id)})
        assert result.status_code == 503 and "secret" not in result.text
    finally:
        app.dependency_overrides.pop(get_current_admin, None)
