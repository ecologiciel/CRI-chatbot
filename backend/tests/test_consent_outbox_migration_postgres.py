"""Exercise the actual staged migration only on a disposable PostgreSQL DB."""
import importlib.util
import os
import uuid

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

URL = os.getenv("TEST_CONSENT_PG_URL")
MIGRATION = os.getenv("CONSENT_MIGRATION_FILE")
pytestmark = pytest.mark.skipif(not URL or not MIGRATION, reason="requires disposable PostgreSQL and staged migration")


@pytest.mark.asyncio
async def test_real_consent_outbox_migration_and_tenant_delete_guard():
    url = make_url(URL)
    if url.host != "fixture-db" or url.database != "ragtest_consent_migration":
        raise RuntimeError("Refusing non-fixture database")
    spec = importlib.util.spec_from_file_location("fixture_consent_migration", MIGRATION)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_async_engine(url)
    tenant_id, event_id, contact_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE public.tenants (id uuid PRIMARY KEY)"))
            await conn.execute(text("INSERT INTO public.tenants VALUES (:id)"), {"id": tenant_id})

            def upgrade(sync_conn):
                context = MigrationContext.configure(sync_conn)
                with Operations.context(context):
                    migration.upgrade()
                columns = {col["name"] for col in inspect(sync_conn).get_columns("consent_audit_outbox", schema="public")}
                assert columns == {"id", "sequence", "tenant_id", "tenant_slug", "actor_id", "user_type", "contact_id", "details", "occurred_at", "failure_count", "next_attempt_at", "last_error_type", "reason_state", "reason_ciphertext", "reason_key_version"}

            await conn.run_sync(upgrade)
            await conn.execute(text("""INSERT INTO public.consent_audit_outbox
                (id,tenant_id,tenant_slug,user_type,contact_id,details,reason_state)
                VALUES (:event,:tenant,'fixture','system',:contact,'{}'::jsonb,'key_unavailable')"""),
                {"event": event_id, "tenant": tenant_id, "contact": contact_id})
        with pytest.raises(IntegrityError):
            async with engine.begin() as conn:
                await conn.execute(text("DELETE FROM public.tenants WHERE id=:id"), {"id": tenant_id})
        with pytest.raises(IntegrityError):
            async with engine.begin() as conn:
                await conn.execute(text("""INSERT INTO public.consent_audit_outbox
                    (id,tenant_id,tenant_slug,user_type,contact_id,details,reason_state,reason_ciphertext)
                    VALUES (:event,:tenant,'fixture','system',:contact,'{}'::jsonb,'encrypted','opaque')"""),
                    {"event": uuid.uuid4(), "tenant": tenant_id, "contact": contact_id})
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT count(*) FROM public.consent_audit_outbox WHERE tenant_id=:id"), {"id": tenant_id}) == 1
        with pytest.raises(RuntimeError):
            migration.downgrade()
    finally:
        await engine.dispose()
