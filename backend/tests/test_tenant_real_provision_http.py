"""Provision two tenants via authenticated HTTP on disposable real services."""
import os
import uuid
from unittest.mock import AsyncMock, patch
from urllib.parse import urlparse

import pytest
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from miniopy_async import Minio
from qdrant_client import AsyncQdrantClient
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.main import app
from app.models.admin import Admin
from app.models.enums import AdminRole
from app.models.tenant_key import TenantKey
from app.services.auth.jwt import JWTManager
from app.services.auth.session_manager import SessionManager

DB_URL = os.getenv("TEST_PROVISION_DB_URL")
REDIS_URL = os.getenv("TEST_PROVISION_REDIS_URL")
pytestmark = pytest.mark.skipif(not DB_URL or not REDIS_URL, reason="requires disposable services")


@pytest.mark.asyncio
async def test_http_creates_isolated_institution_resources():
    database = make_url(DB_URL)
    if database.host != "fixture-db" or not database.database.startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    if urlparse(REDIS_URL).hostname != "fixture-redis":
        raise RuntimeError("Refusing non-fixture Redis")
    engine = create_async_engine(DB_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    redis = aioredis.from_url(REDIS_URL, decode_responses=True)
    manager = SessionManager(redis)
    qdrant = AsyncQdrantClient(url="http://fixture-qdrant:6333")
    minio = Minio("fixture-minio:9000", access_key="fixtureuser", secret_key="fixture-pass", secure=False)
    admin_id = uuid.uuid4()
    suffix = uuid.uuid4().hex[:10]
    slugs = ("alpha" + suffix, "bravo" + suffix)
    try:
        async with factory() as session:
            session.add(Admin(id=admin_id, email=f"{admin_id}@example.invalid", password_hash="fixture",
                              full_name="Fixture", role=AdminRole.super_admin, tenant_id=None,
                              is_active=True))
            await session.commit()
        token, jti = JWTManager.create_access_token(admin_id, AdminRole.super_admin.value, None)
        await manager.register_session(str(admin_id), jti, "127.0.0.1")
        headers = {"Authorization": f"Bearer {token}"}
        with patch("app.core.rbac.get_session_factory", return_value=factory), \
             patch("app.core.tenant.get_session_factory", return_value=factory), \
             patch("app.services.tenant.provisioning.get_session_factory", return_value=factory), \
             patch("app.services.auth.session_manager.get_session_manager", return_value=manager), \
             patch("app.services.tenant.provisioning.get_redis", return_value=redis), \
             patch("app.services.tenant.provisioning.get_qdrant", return_value=qdrant), \
             patch("app.services.tenant.provisioning.get_minio", return_value=minio), \
             patch("app.core.audit_middleware._fire_audit", AsyncMock(return_value=True)):
            async with AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="http://test") as client:
                for slug in slugs:
                    response = await client.post("/api/v1/tenants/", headers=headers, json={
                        "name": "Institution fixture", "slug": slug,
                        "region": "Fixture", "is_demo": True,
                    })
                    assert response.status_code == 201, response.text
                    payload = response.json()
                    assert payload["slug"] == slug and payload["status"] == "active"
                    tenant_id = uuid.UUID(payload["id"])
                    async with factory() as session:
                        table = await session.scalar(text("SELECT to_regclass(:name)"), {"name": f"tenant_{slug}.kb_documents"})
                        key = await session.scalar(select(TenantKey).where(TenantKey.tenant_id == tenant_id, TenantKey.is_active.is_(True)))
                        audits = (await session.execute(text("SELECT action FROM public.audit_logs WHERE resource_id=:id"), {"id": str(tenant_id)})).scalars().all()
                    assert table is not None and key is not None
                    assert "tenant_activate" in audits
                    assert await minio.bucket_exists(f"cri-{slug}")
                    assert (await qdrant.get_collection(f"kb_{slug}")).config.params.vectors.size == 768
                duplicate = await client.post("/api/v1/tenants/", headers=headers, json={
                    "name": "Duplicate", "slug": slugs[0], "region": "Fixture",
                })
                assert duplicate.status_code == 409
    finally:
        await qdrant.close()
        await redis.aclose()
        await engine.dispose()
