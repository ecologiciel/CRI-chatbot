"""Tenant modification audit atomicity on explicitly disposable PostgreSQL."""
import os
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.tenant import update_tenant
from app.models.audit import AuditLog
from app.models.tenant import Tenant
from app.schemas.tenant import TenantUpdate

URL = os.getenv("TEST_TENANT_AUDIT_DB_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires disposable PostgreSQL")


@pytest.mark.asyncio
async def test_tenant_update_and_audit_commit_or_rollback_together():
    if not make_url(URL).database.startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    engine = create_async_engine(URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id, actor = uuid.uuid4(), uuid.uuid4()
    admin = SimpleNamespace(sub=str(actor))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: Tenant.__table__.create(sync))
            await conn.run_sync(lambda sync: AuditLog.__table__.create(sync))
            await conn.execute(text("INSERT INTO public.tenants (id,name,slug,region,status) "
                                    "VALUES (:id,'Original','fixturetenant','Test','active')"), {"id": tenant_id})
            await conn.execute(text("ALTER TABLE public.audit_logs ADD CONSTRAINT reject_fixture "
                                    "CHECK (action <> 'tenant_update')"))
        with patch("app.api.v1.tenant.get_session_factory", return_value=factory):
            with pytest.raises(IntegrityError):
                await update_tenant(tenant_id, TenantUpdate(name="Changed"), admin)
            async with engine.begin() as conn:
                assert await conn.scalar(text("SELECT name FROM public.tenants WHERE id=:id"), {"id": tenant_id}) == "Original"
                await conn.execute(text("ALTER TABLE public.audit_logs DROP CONSTRAINT reject_fixture"))
            await update_tenant(tenant_id, TenantUpdate(name="Changed", public_config={"example": "private-value"}), admin)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT name FROM public.tenants WHERE id=:id"), {"id": tenant_id}) == "Changed"
            audit = (await conn.execute(text("SELECT tenant_slug,user_id,action,details FROM public.audit_logs"))).one()
            assert audit.tenant_slug == "fixturetenant" and audit.user_id == actor
            assert audit.action == "tenant_update"
            assert audit.details == {"fields": ["name", "public_config"]}
    finally:
        await engine.dispose()
