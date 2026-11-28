"""Scoped legacy queue inventory using an isolated Redis fixture."""

import os
import uuid
from unittest.mock import MagicMock

import pytest
from redis.asyncio import Redis

from app.api.v1.notifications import notification_availability
from app.core.tenant import TenantContext
from app.schemas.auth import AdminTokenPayload


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_IMPORT_ARQ") != "1", reason="requires isolated Redis fixture")
async def test_legacy_counts_are_tenant_scoped_and_do_not_consume_events(monkeypatch):
    redis = Redis(host="127.0.0.1", port=16389, password="fixture-redis-2026")
    tenant_id = uuid.uuid4()
    slug = "fixture" + tenant_id.hex[:12]
    tenant = TenantContext(
        id=tenant_id, slug=slug, name="Fixture", status="active", whatsapp_config=None
    )
    key = f"{slug}:notification:dossier_changes"
    other_key = f"fixtureother{uuid.uuid4().hex[:12]}:notification:dossier_changes"
    admin = AdminTokenPayload(
        sub=str(uuid.uuid4()),
        role="admin_tenant",
        tenant_id=str(tenant_id),
        exp=9999999999,
        iat=0,
        jti="fixture",
        type="access",
    )
    monkeypatch.setattr("app.api.v1.notifications.get_redis", lambda: redis)
    monkeypatch.setattr(
        "app.api.v1.notifications.get_settings",
        lambda: MagicMock(notification_outbox_enabled=False),
    )
    try:
        await redis.rpush(key, "fixture-1", "fixture-2")
        await redis.rpush(other_key, "foreign")
        result = await notification_availability(tenant, admin)
        assert result["legacy_pending"] == 2
        assert await redis.llen(key) == 2 and await redis.llen(other_key) == 1
    finally:
        await redis.delete(key, other_key)
        await redis.aclose()
