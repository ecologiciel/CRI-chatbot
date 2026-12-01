"""Race tests against a dedicated, disposable PostgreSQL database."""

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.services.contact.service import ContactService

URL = os.getenv("TEST_WEB_CONTACT_DB_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires disposable PostgreSQL")


@pytest.mark.asyncio
async def test_concurrent_web_contact_creation_and_tenant_isolation():
    if not make_url(URL).database.startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    engine = create_async_engine(URL, pool_size=10, max_overflow=10)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    schemas = ["fixture_" + uuid.uuid4().hex[:10] for _ in range(2)]
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TYPE public.language AS ENUM ('fr', 'ar', 'en')"))
            await conn.execute(
                text("CREATE TYPE public.optinstatus AS ENUM ('pending', 'opted_in', 'opted_out')")
            )
            await conn.execute(
                text(
                    "CREATE TYPE public.contactsource AS ENUM ('web', 'whatsapp', 'import', 'manual')"
                )
            )
            for schema in schemas:
                await conn.execute(text(f"CREATE SCHEMA {schema}"))
                await conn.execute(
                    text(f"""CREATE TABLE {schema}.contacts (
                    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
                    phone varchar(20) NOT NULL UNIQUE, name varchar(255),
                    language public.language NOT NULL, cin varchar(20),
                    opt_in_status public.optinstatus NOT NULL, tags jsonb NOT NULL,
                    source public.contactsource NOT NULL, metadata jsonb,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now()
                )""")
                )

        def tenant_for(schema):
            @asynccontextmanager
            async def db_session():
                async with factory() as session:
                    async with session.begin():
                        await session.execute(text(f"SET LOCAL search_path TO {schema}, public"))
                        yield session

            return SimpleNamespace(db_session=db_session, slug=schema)

        service = ContactService()
        tenants = [tenant_for(schema) for schema in schemas]
        results = await asyncio.gather(
            *(
                service.get_or_create_web_session(tenants[i % 2], "same-fixture-session")
                for i in range(20)
            )
        )
        assert len({row.id for row in results[::2]}) == 1
        assert len({row.id for row in results[1::2]}) == 1
        assert results[0].id != results[1].id
        async with engine.connect() as conn:
            for schema in schemas:
                assert await conn.scalar(text(f"SELECT count(*) FROM {schema}.contacts")) == 1
    finally:
        async with engine.begin() as conn:
            for schema in schemas:
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()
