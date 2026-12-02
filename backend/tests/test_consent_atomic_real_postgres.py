"""Consent transaction regression; disposable PostgreSQL fixtures only."""
import os
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.tenant import TenantContext
from app.models.enums import OptInStatus
from app.services.contact.service import ContactService

URL = os.getenv("TEST_CONSENT_PG_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires dedicated disposable PostgreSQL")


@pytest.mark.asyncio
async def test_admin_consent_and_audit_commit_or_rollback_together():
    url = make_url(URL)
    if url.host != "fixture-db" or url.database != "ragtest_consent_atomic":
        raise RuntimeError("Refusing non-fixture database")
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    contact_id = uuid.uuid4()
    admin_id = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE SCHEMA tenant_fixture_consent"))
            await conn.execute(text("CREATE TYPE public.language AS ENUM ('fr','ar','en')"))
            await conn.execute(text("CREATE TYPE public.optinstatus AS ENUM ('pending','opted_in','opted_out')"))
            await conn.execute(text("CREATE TYPE public.contactsource AS ENUM ('whatsapp','web','import_csv','manual')"))
            await conn.execute(text("""CREATE TABLE tenant_fixture_consent.contacts (
                id uuid PRIMARY KEY, phone varchar(20) NOT NULL, name varchar(255),
                language public.language NOT NULL DEFAULT 'fr', cin varchar(20),
                opt_in_status public.optinstatus NOT NULL DEFAULT 'pending', tags jsonb NOT NULL DEFAULT '[]',
                source public.contactsource NOT NULL DEFAULT 'whatsapp', metadata jsonb,
                created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now())"""))
            await conn.execute(text("""CREATE TABLE public.audit_logs (
                id uuid PRIMARY KEY, tenant_slug varchar(50) NOT NULL, user_id uuid, user_type varchar(20) NOT NULL,
                action varchar(20) NOT NULL, resource_type varchar(100) NOT NULL, resource_id varchar(255),
                ip_address varchar(45), user_agent text, details jsonb, created_at timestamptz NOT NULL DEFAULT now(),
                CHECK (details->>'reason' <> 'fixture-force-audit-failure'))"""))
            await conn.execute(text("INSERT INTO tenant_fixture_consent.contacts (id,phone) VALUES (:id,'+212600000001')"),
                               {"id": contact_id})

        tenant = TenantContext(uuid.uuid4(), "fixture_consent", "Fixture", "active", None)
        with patch("app.core.tenant.get_session_factory", return_value=factory):
            service = ContactService()
            _, before = await service.change_opt_in_status(
                tenant, contact_id, new_status=OptInStatus.opted_in, reason="fixture-approved", admin_id=str(admin_id)
            )
            assert before == "pending"
            with pytest.raises(IntegrityError):
                await service.change_opt_in_status(
                    tenant, contact_id, new_status=OptInStatus.opted_out, reason="fixture-force-audit-failure"
                )
            async with engine.connect() as conn:
                status = await conn.scalar(text("SELECT opt_in_status::text FROM tenant_fixture_consent.contacts WHERE id=:id"), {"id": contact_id})
                count = await conn.scalar(text("SELECT count(*) FROM public.audit_logs WHERE resource_id=:id"), {"id": str(contact_id)})
            assert status == "opted_in" and count == 1
            _, before = await service.change_opt_in_status(
                tenant, contact_id, new_status=OptInStatus.opted_out, reason="fixture-opt-out"
            )
            assert before == "opted_in"
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT opt_in_status::text FROM tenant_fixture_consent.contacts WHERE id=:id"), {"id": contact_id}) == "opted_out"
            assert await conn.scalar(text("SELECT count(*) FROM public.audit_logs WHERE resource_id=:id"), {"id": str(contact_id)}) == 2
    finally:
        await engine.dispose()
