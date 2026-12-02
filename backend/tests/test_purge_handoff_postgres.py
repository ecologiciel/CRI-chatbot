"""Retention safeguards exercised against a disposable PostgreSQL database."""

import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.tenant import TenantContext
from app.workers.purge import _purge_tenant_conversations

URL = os.getenv("TEST_PURGE_DB_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires disposable PostgreSQL")


@pytest.mark.asyncio
async def test_purge_preserves_open_work_and_skips_concurrent_takeover():
    if not make_url(URL).database.startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    engine = create_async_engine(URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant = TenantContext(uuid.uuid4(), "fixturepurge", "Fixture", "active", None)
    ids = [uuid.uuid4() for _ in range(5)]
    cutoff = datetime.now(UTC) - timedelta(days=90)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TYPE public.contactsource AS ENUM ('web', 'whatsapp')"))
            await conn.execute(
                text(
                    "CREATE TYPE public.escalationstatus AS ENUM "
                    "('pending', 'assigned', 'in_progress', 'resolved', 'closed')"
                )
            )
            await conn.execute(text("CREATE SCHEMA tenant_fixturepurge"))
            await conn.execute(
                text(
                    "CREATE TABLE tenant_fixturepurge.contacts "
                    "(id uuid PRIMARY KEY, source public.contactsource, "
                    "created_at timestamptz, metadata jsonb)"
                )
            )
            await conn.execute(
                text(
                    "CREATE TABLE tenant_fixturepurge.conversations "
                    "(id uuid PRIMARY KEY, contact_id uuid, "
                    "started_at timestamptz, ended_at timestamptz)"
                )
            )
            await conn.execute(
                text(
                    "CREATE TABLE tenant_fixturepurge.messages "
                    "(id uuid PRIMARY KEY, conversation_id uuid, created_at timestamptz)"
                )
            )
            await conn.execute(
                text(
                    "CREATE TABLE tenant_fixturepurge.escalations "
                    "(id uuid PRIMARY KEY, conversation_id uuid, status public.escalationstatus)"
                )
            )
            await conn.execute(
                text(
                    "CREATE TABLE public.agent_reply_outbox_events "
                    "(id uuid PRIMARY KEY, tenant_id uuid, conversation_id uuid, state text)"
                )
            )
            await conn.execute(
                text(
                    "CREATE TABLE public.audit_logs (id uuid PRIMARY KEY, tenant_slug text NOT NULL, "
                    "user_id uuid, user_type text NOT NULL, action text NOT NULL, resource_type text NOT NULL, "
                    "resource_id text, ip_address text, user_agent text, details jsonb, "
                    "created_at timestamptz NOT NULL DEFAULT now())"
                )
            )
            for ident in ids:
                contact = uuid.uuid4()
                await conn.execute(
                    text(
                        "INSERT INTO tenant_fixturepurge.contacts VALUES "
                        "(:id, 'web', :old, CAST(:metadata AS jsonb))"
                    ),
                    {
                        "id": contact,
                        "old": cutoff - timedelta(days=1),
                        "metadata": '{"pseudonymous":true}',
                    },
                )
                await conn.execute(
                    text(
                        "INSERT INTO tenant_fixturepurge.conversations VALUES "
                        "(:id, :contact, :old, :old)"
                    ),
                    {"id": ident, "contact": contact, "old": cutoff - timedelta(days=1)},
                )
            await conn.execute(
                text(
                    "INSERT INTO tenant_fixturepurge.escalations VALUES " "(:id, :conv, 'pending')"
                ),
                {"id": uuid.uuid4(), "conv": ids[1]},
            )
            await conn.execute(
                text(
                    "INSERT INTO public.agent_reply_outbox_events VALUES "
                    "(:id, :tenant, :conv, 'uncertain')"
                ),
                {"id": uuid.uuid4(), "tenant": tenant.id, "conv": ids[2]},
            )
            await conn.execute(
                text(
                    "INSERT INTO public.agent_reply_outbox_events VALUES "
                    "(:id, :tenant, :conv, 'uncertain')"
                ),
                {"id": uuid.uuid4(), "tenant": uuid.uuid4(), "conv": ids[3]},
            )

        with (
            patch("app.core.tenant.get_session_factory", return_value=factory),
            patch("app.core.tenant.TenantResolver.from_slug", new=AsyncMock(return_value=tenant)),
            patch("app.services.audit.service.get_audit_service", return_value=AsyncMock()),
        ):
            # A concurrent takeover holds the conversation lock until its
            # escalation is committed. The purge must not wait and delete it.
            async with engine.connect() as writer:
                transaction = await writer.begin()
                await writer.execute(
                    text(
                        "SELECT id FROM tenant_fixturepurge.conversations "
                        "WHERE id=:id FOR UPDATE"
                    ),
                    {"id": ids[4]},
                )
                await writer.execute(
                    text(
                        "INSERT INTO tenant_fixturepurge.escalations VALUES "
                        "(:id, :conv, 'pending')"
                    ),
                    {"id": uuid.uuid4(), "conv": ids[4]},
                )
                result = await _purge_tenant_conversations(tenant.slug, cutoff, purge_active=True)
                assert result["conversations_deleted"] == 2
                await transaction.commit()
            result = await _purge_tenant_conversations(tenant.slug, cutoff, purge_active=True)
            assert result["conversations_deleted"] == 0
            # A failed audit insert must roll back the corresponding deletion.
            new_id, new_contact = uuid.uuid4(), uuid.uuid4()
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO tenant_fixturepurge.contacts VALUES "
                        "(:id, 'web', :old, CAST(:metadata AS jsonb))"
                    ),
                    {
                        "id": new_contact,
                        "old": cutoff - timedelta(days=1),
                        "metadata": '{"pseudonymous":true}',
                    },
                )
                await conn.execute(
                    text(
                        "INSERT INTO tenant_fixturepurge.conversations VALUES "
                        "(:id, :contact, :old, :old)"
                    ),
                    {"id": new_id, "contact": new_contact, "old": cutoff - timedelta(days=1)},
                )
                await conn.execute(
                    text(
                        "CREATE FUNCTION public.reject_fixture_audit() RETURNS trigger LANGUAGE plpgsql "
                        "AS $$ BEGIN RAISE EXCEPTION 'audit blocked'; END $$"
                    )
                )
                await conn.execute(
                    text(
                        "CREATE TRIGGER reject_fixture_audit BEFORE INSERT ON public.audit_logs "
                        "FOR EACH ROW EXECUTE FUNCTION public.reject_fixture_audit()"
                    )
                )
            with pytest.raises(Exception, match="audit blocked"):
                await _purge_tenant_conversations(tenant.slug, cutoff, purge_active=True)
        async with engine.connect() as conn:
            remaining = set(
                (
                    await conn.execute(text("SELECT id FROM tenant_fixturepurge.conversations"))
                ).scalars()
            )
            audit_rows = (
                await conn.execute(text("SELECT resource_type, details FROM public.audit_logs"))
            ).all()
        assert remaining == {ids[1], ids[2], ids[4], new_id}
        assert {
            row.resource_type: row.details.get(
                "conversations_deleted", row.details.get("contacts_deleted")
            )
            for row in audit_rows
        } == {"conversation": 2, "web_contact": 2}
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA IF EXISTS tenant_fixturepurge CASCADE"))
            await conn.execute(text("DROP TABLE IF EXISTS public.audit_logs"))
            await conn.execute(text("DROP FUNCTION IF EXISTS public.reject_fixture_audit()"))
            await conn.execute(text("DROP TABLE IF EXISTS public.agent_reply_outbox_events"))
            await conn.execute(text("DROP TYPE IF EXISTS public.escalationstatus"))
            await conn.execute(text("DROP TYPE IF EXISTS public.contactsource"))
        await engine.dispose()
