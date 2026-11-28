"""Institution import serialization against a disposable PostgreSQL database."""

import asyncio
import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.tenant import TenantContext
from app.workers.import_dossier import serialized_tenant_import


@pytest.mark.asyncio
async def test_import_lock_serializes_one_institution_without_blocking_another(monkeypatch):
    url = os.getenv("TEST_IMPORT_ISOLATION_DB_URL")
    if not url:
        pytest.skip("requires disposable PostgreSQL")
    if not (make_url(url).database or "").startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.core.database.get_session_factory", lambda: sessions)
    tenants = [
        TenantContext(uuid.uuid4(), "nl" + uuid.uuid4().hex[:16], "Fixture", "active", None)
        for _ in range(2)
    ]
    first_locked, second_locked, other_locked, release = (asyncio.Event() for _ in range(4))
    tasks = []
    try:
        async with engine.begin() as conn:
            for tenant in tenants:
                await conn.execute(
                    text(
                        "INSERT INTO public.tenants (id,name,slug,region,status) VALUES (:id,'Fixture',:slug,'Test','active')"
                    ),
                    {"id": tenant.id, "slug": tenant.slug},
                )

        async def hold(tenant, entered, wait):
            async with serialized_tenant_import(tenant):
                entered.set()
                if wait:
                    await release.wait()

        tasks.append(asyncio.create_task(hold(tenants[0], first_locked, True)))
        await asyncio.wait_for(first_locked.wait(), 3)
        tasks.append(asyncio.create_task(hold(tenants[0], second_locked, False)))
        tasks.append(asyncio.create_task(hold(tenants[1], other_locked, False)))
        await asyncio.wait_for(other_locked.wait(), 3)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(second_locked.wait(), 0.2)
        release.set()
        await asyncio.wait_for(second_locked.wait(), 3)
        await asyncio.gather(*tasks)
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        async with engine.begin() as conn:
            for tenant in tenants:
                await conn.execute(
                    text("DELETE FROM public.tenants WHERE id=:id"), {"id": tenant.id}
                )
        await engine.dispose()
