"""Authenticated conversation isolation against disposable PostgreSQL and Redis."""
import os
import tempfile
import uuid
import warnings
from datetime import datetime
from unittest.mock import AsyncMock, patch
from urllib.parse import urlparse

import pytest
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.tenant import TenantContext
from app.main import app
from app.models.admin import Admin
from app.models.enums import AdminRole, TenantStatus
from app.models.tenant import Tenant
from app.services.auth.jwt import JWTManager
from app.services.auth.session_manager import SessionManager

DB_URL = os.getenv("TEST_CONVERSATION_BOUNDARY_DB_URL")
REDIS_URL = os.getenv("TEST_CONVERSATION_BOUNDARY_REDIS_URL")
pytestmark = pytest.mark.skipif(not DB_URL or not REDIS_URL, reason="requires isolated PostgreSQL and Redis")


@pytest.mark.asyncio
async def test_authenticated_conversation_reads_respect_tenant_and_role():
    db = make_url(DB_URL)
    if db.host != "fixture-db" or db.database != "ragtest_conversation_boundary":
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    if urlparse(REDIS_URL).hostname != "fixture-redis":
        raise RuntimeError("Refusing non-fixture Redis")
    engine = create_async_engine(DB_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    redis = aioredis.from_url(REDIS_URL, decode_responses=True)
    manager = SessionManager(redis)
    suffix = uuid.uuid4().hex[:12]
    a = TenantContext(uuid.uuid4(), f"a{suffix}", "Institution A", "active", None)
    b = TenantContext(uuid.uuid4(), f"b{suffix}", "Institution B", "active", None)
    shared_id, only_a, shared_contact, contact_only_a = (uuid.uuid4() for _ in range(4))
    admins = [(uuid.uuid4(), a, AdminRole.admin_tenant), (uuid.uuid4(), b, AdminRole.admin_tenant),
              (uuid.uuid4(), a, AdminRole.viewer)]
    try:
        async with engine.begin() as conn:
            for tenant in (a, b):
                await conn.execute(text(f"CREATE SCHEMA {tenant.db_schema}"))
                for table in ("contacts", "conversations", "messages"):
                    await conn.execute(text(f"CREATE TABLE {tenant.db_schema}.{table} "
                                            f"(LIKE tenant_template.{table} INCLUDING ALL)"))
                contact_id = shared_contact
                await conn.execute(text(f"INSERT INTO {tenant.db_schema}.contacts (id,phone,name,source) "
                                        "VALUES (:id,:phone,:name,'web')"),
                                   {"id": contact_id, "phone": f"fixture-{tenant.slug[0]}", "name": tenant.name})
                if tenant is a:
                    await conn.execute(text(f"INSERT INTO {tenant.db_schema}.contacts (id,phone,name,source) "
                                            "VALUES (:id,'fixture-only-a','Unique A','web')"),
                                       {"id": contact_only_a})
                for conversation in (shared_id, only_a) if tenant is a else (shared_id,):
                    await conn.execute(text(f"INSERT INTO {tenant.db_schema}.conversations (id,contact_id) "
                                            "VALUES (:id,:contact)"), {"id": conversation, "contact": contact_id})
                    await conn.execute(text(f"INSERT INTO {tenant.db_schema}.messages "
                                            "(id,conversation_id,direction,type,content) "
                                            "VALUES (:id,:conversation,'inbound','text',:content)"),
                                       {"id": uuid.uuid4(), "conversation": conversation, "content": f"marker-{tenant.slug}"})
        async with factory() as session:
            session.add_all(Tenant(id=t.id, slug=t.slug, name=t.name, region="fixture", status=TenantStatus.active)
                            for t in (a, b))
            await session.flush()
            session.add_all(Admin(id=ident, email=f"{ident}@example.invalid", password_hash="fixture",
                                  full_name="Fixture", role=role, tenant_id=tenant.id, is_active=True)
                            for ident, tenant, role in admins)
            await session.commit()
        with patch("app.core.tenant.get_session_factory", return_value=factory), \
             patch("app.core.rbac.get_session_factory", return_value=factory), \
             patch("app.services.auth.session_manager.get_session_manager", return_value=manager), \
             patch("app.core.audit_middleware._fire_audit", AsyncMock(return_value=True)):
            headers = []
            for admin_id, tenant, role in admins:
                token, jti = JWTManager.create_access_token(admin_id, role.value, tenant.id)
                await manager.register_session(str(admin_id), jti, "127.0.0.1")
                headers.append({"X-Tenant-ID": str(tenant.id), "Authorization": f"Bearer {token}"})
            ha, hb, viewer = headers
            async with AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="http://test") as client:
                for tenant, h, other in ((a, ha, b), (b, hb, a)):
                    listing = await client.get("/api/v1/conversations", headers=h)
                    assert listing.status_code == 200
                    assert all(item["contact_name"] == tenant.name for item in listing.json()["items"])
                    assert other.name not in listing.text
                    detail = await client.get(f"/api/v1/conversations/{shared_id}", headers=h)
                    assert detail.status_code == 200 and detail.json()["contact_name"] == tenant.name
                    messages = await client.get(f"/api/v1/conversations/{shared_id}/messages", headers=h)
                    assert messages.status_code == 200
                    assert [m["content"] for m in messages.json()["items"]] == [f"marker-{tenant.slug}"]
                    assert f"marker-{other.slug}" not in messages.text
                assert (await client.get(f"/api/v1/conversations/{only_a}", headers=hb)).status_code == 404
                assert (await client.get(f"/api/v1/conversations/{only_a}/messages", headers=hb)).status_code == 404
                for tenant, h, other in ((a, ha, b), (b, hb, a)):
                    listing = await client.get("/api/v1/contacts", headers=h)
                    assert listing.status_code == 200 and other.name not in listing.text
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always")
                        detail = await client.get(f"/api/v1/contacts/{shared_contact}", headers=h)
                    assert not any("Pydantic serializer warnings" in str(w.message) for w in caught)
                    assert detail.status_code == 200 and detail.json()["name"] == tenant.name
                    assert datetime.fromisoformat(detail.json()["last_interaction"]).utcoffset() is not None
                    exported = await client.get("/api/v1/contacts/export?format=csv", headers=h)
                    assert exported.status_code == 200 and tenant.name in exported.text and other.name not in exported.text
                assert (await client.get(f"/api/v1/contacts/{contact_only_a}", headers=hb)).status_code == 404
                assert (await client.patch(f"/api/v1/contacts/{contact_only_a}", headers=hb, json={"name": "wrong-tenant"})).status_code == 404
                assert (await client.delete(f"/api/v1/contacts/{contact_only_a}", headers=hb)).status_code == 404
                batch = await client.post("/api/v1/contacts/tags/batch", headers=hb,
                                          json={"contact_ids": [str(contact_only_a)], "add_tags": ["wrong-tenant"]})
                assert batch.status_code == 200 and batch.json()["updated"] == 0
                assert (await client.get(f"/api/v1/contacts/{contact_only_a}", headers=ha)).json()["name"] == "Unique A"
                edited = await client.patch(f"/api/v1/contacts/{shared_contact}", headers=hb, json={"name": "B updated"})
                assert edited.status_code == 200 and edited.json()["name"] == "B updated"
                assert (await client.get(f"/api/v1/contacts/{shared_contact}", headers=ha)).json()["name"] == a.name
                assert (await client.get("/api/v1/contacts", headers=viewer)).status_code == 403
                from app.services.contact.import_export import ImportResult

                importer = AsyncMock(return_value=ImportResult(created=0, skipped=0, errors=[]))
                with patch("app.api.v1.contacts.get_import_export_service") as get_importer:
                    get_importer.return_value.import_contacts = importer
                    too_large = await client.post("/api/v1/contacts/import", headers=ha,
                                                  files={"file": ("fixture.csv", b"x" * (10 * 1024 * 1024 + 1), "text/csv")})
                    assert too_large.status_code == 422
                    importer.assert_not_awaited()
                    valid = await client.post("/api/v1/contacts/import", headers=ha,
                                              files={"file": ("fixture.csv", b"phone\n", "text/csv")})
                    assert valid.status_code == 200
                    importer.assert_awaited_once()
                    importer.reset_mock()
                    created_files = []
                    sent_chunks = 0

                    def spool(*args, **kwargs):
                        file = tempfile.SpooledTemporaryFile(*args, **kwargs)  # noqa: SIM115 - parser owns it
                        created_files.append(file)
                        return file

                    async def chunks():
                        nonlocal sent_chunks
                        yield b'--fixture\r\nContent-Disposition: form-data; name="file"; filename="fixture.csv"\r\n\r\n'
                        for _ in range(20):
                            sent_chunks += 1
                            yield b"x" * (1024 * 1024)
                        yield b"\r\n--fixture--\r\n"

                    with patch("starlette.formparsers.SpooledTemporaryFile", side_effect=spool):
                        streamed = await client.post("/api/v1/contacts/import", content=chunks(),
                                                     headers={**ha, "Content-Type": "multipart/form-data; boundary=fixture"})
                    assert streamed.status_code == 413
                    assert 1 < sent_chunks < 20
                    assert created_files and all(file.closed for file in created_files)
                    importer.assert_not_awaited()
                assert (await client.get("/api/v1/conversations", headers={**ha, "X-Tenant-ID": str(b.id)})).status_code == 403
                assert (await client.get("/api/v1/conversations", headers=viewer)).status_code == 403
                assert (await client.get("/api/v1/conversations", headers={"X-Tenant-ID": str(a.id)})).status_code == 401
                async with factory() as session:
                    await session.execute(update(Admin).where(Admin.id == admins[1][0]).values(role=AdminRole.viewer))
                    await session.commit()
                assert (await client.get(f"/api/v1/conversations/{shared_id}/messages", headers=hb)).status_code == 401
                await manager.invalidate_session(str(admins[0][0]))
                assert (await client.get(f"/api/v1/conversations/{shared_id}/messages", headers=ha)).status_code == 401
    finally:
        await redis.aclose()
        await engine.dispose()
