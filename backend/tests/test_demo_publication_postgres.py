"""Publication transactions on a disposable PostgreSQL fixture only."""
import asyncio
import os
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.tenant import update_demo_publication, update_tenant
from app.core.exceptions import TenantLifecycleBusyError
from app.models.audit import AuditLog
from app.models.enums import TenantStatus
from app.models.tenant import Tenant
from app.schemas.auth import AdminTokenPayload
from app.schemas.tenant import DemoPublicationUpdate, TenantUpdate

URL = os.getenv("TEST_PUBLICATION_DB_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires disposable PostgreSQL")


@pytest.mark.asyncio
async def test_publication_waits_for_row_and_keeps_concurrent_configuration():
    database = make_url(URL)
    if database.host != "fixture-db" or not database.database.startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture database")
    engine = create_async_engine(URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    actor_id, tenant_id = uuid.uuid4(), uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: Tenant.__table__.create(sync))
            await conn.run_sync(lambda sync: AuditLog.__table__.create(sync))
        async with factory.begin() as session:
            session.add(Tenant(id=tenant_id, name="Fixture", slug="fixture", region="Fixture",
                               status=TenantStatus.active, public_config={"web_enabled": False, "disclaimer": "before"}))
        admin = AdminTokenPayload(sub=str(actor_id), role="super_admin", tenant_id=None,
                                  exp=9999999999, iat=1700000000, jti=str(uuid.uuid4()), type="access")
        with patch("app.api.v1.tenant.get_session_factory", return_value=factory):
            async with factory() as held:
                row = (await held.execute(select(Tenant).where(Tenant.id == tenant_id).with_for_update())).scalar_one()
                row.public_config = {"web_enabled": False, "disclaimer": "after"}
                await held.flush()
                publish = asyncio.create_task(update_demo_publication(
                    tenant_id, DemoPublicationUpdate(enabled=True), admin
                ))
                try:
                    done, _ = await asyncio.wait({publish}, timeout=0.3)
                    assert not done, "publication must wait for the concurrent transaction"
                    await held.commit()
                    result = await asyncio.wait_for(publish, timeout=5)
                finally:
                    if not publish.done():
                        publish.cancel()
                        await asyncio.gather(publish, return_exceptions=True)
            assert result.public_config == {"web_enabled": True, "disclaimer": "after"}
            async with factory() as session:
                row = await session.get(Tenant, tenant_id)
                assert row.public_config == {"web_enabled": True, "disclaimer": "after"}
                audits = (await session.execute(select(AuditLog).where(AuditLog.resource_id == str(tenant_id)))).scalars().all()
                assert len(audits) == 1 and audits[0].details == {"fields": ["public_config.web_enabled"]}
            # A stale generic configuration cannot undo publication.
            with pytest.raises(TenantLifecycleBusyError):
                await update_tenant(tenant_id, TenantUpdate(public_config={"web_enabled": False, "disclaimer": "stale"}), admin)
            async with factory() as session:
                row = await session.get(Tenant, tenant_id)
                assert row.public_config == {"web_enabled": True, "disclaimer": "after"}
            updated = await update_tenant(tenant_id, TenantUpdate(public_config={"disclaimer": "after"}), admin)
            assert updated.public_config == {"web_enabled": True, "disclaimer": "after"}
            # A failed audit insert must roll back the publication change.
            async with factory.begin() as session:
                await session.execute(text("ALTER TABLE public.audit_logs ADD CONSTRAINT reject_fixture_audit CHECK (resource_type <> 'tenant') NOT VALID"))
            with pytest.raises(IntegrityError):
                await update_demo_publication(tenant_id, DemoPublicationUpdate(enabled=False), admin)
            async with factory.begin() as session:
                row = await session.get(Tenant, tenant_id)
                assert row.public_config == {"web_enabled": True, "disclaimer": "after"}
                await session.execute(text("ALTER TABLE public.audit_logs DROP CONSTRAINT reject_fixture_audit"))
            result = await update_demo_publication(tenant_id, DemoPublicationUpdate(enabled=False), admin)
            assert result.public_config == {"web_enabled": False, "disclaimer": "after"}
    finally:
        await engine.dispose()
