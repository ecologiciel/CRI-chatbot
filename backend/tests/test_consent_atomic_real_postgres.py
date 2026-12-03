"""Consent transaction regression; disposable PostgreSQL fixtures only."""
import asyncio
import os
import uuid
from unittest.mock import patch

import pytest
from arq.worker import Worker
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from app.core.tenant import TenantContext
from app.core.config import get_settings
from app.core.exceptions import CRIDecryptionError, ResourceNotFoundError
from app.models.enums import OptInStatus
from app.services.audit.consent_outbox import REASON_PURPOSE, deliver_consent_audits, get_consent_reason_cipher
from app.services.audit.consent_reason import list_consent_audits, read_consent_reason
from app.services.contact.service import ContactService
from app.services.crypto.versioned_envelope import VersionedEnvelope
from app.workers.consent_audit import WorkerSettings, recover_consent_audits

URL = os.getenv("TEST_CONSENT_PG_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires dedicated disposable PostgreSQL")


@pytest.mark.asyncio
async def test_opt_out_survives_audit_failure_and_pending_audit_recovers():
    url = make_url(URL)
    if url.host != "fixture-db" or url.database != "ragtest_consent_atomic":
        raise RuntimeError("Refusing non-fixture database")
    if (os.getenv("TEST_CONSENT_REAL_ARQ") == "1" or os.getenv("TEST_CONSENT_REAL_AUTH") == "1") and get_settings().redis_host != "fixture-redis":
        raise RuntimeError("Refusing non-fixture Redis")
    if os.getenv("TEST_CONSENT_REAL_AUTH") == "1" and (get_settings().postgres_host != "fixture-db" or get_settings().postgres_db != "ragtest_consent_atomic"):
        raise RuntimeError("Refusing non-fixture auth database")
    if os.getenv("TEST_CONSENT_REAL_AUTH") == "1" and get_settings().jwt_secret_key != "fixture-jwt-" * 6:
        raise RuntimeError("Refusing non-fixture JWT signing key")
    if get_settings().kms_master_key != "11" * 32:
        raise RuntimeError("Refusing non-fixture key")
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    contact_id = uuid.uuid4()
    admin_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    other_tenant_id = uuid.uuid4()
    other_contact_id = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE SCHEMA tenant_fixture_consent"))
            await conn.execute(text("CREATE SCHEMA tenant_fixture_other"))
            await conn.execute(text("CREATE TABLE public.tenants (id uuid PRIMARY KEY)"))
            await conn.execute(text("INSERT INTO public.tenants (id) VALUES (:id)"), {"id": tenant_id})
            await conn.execute(text("INSERT INTO public.tenants (id) VALUES (:id)"), {"id": other_tenant_id})
            if os.getenv("TEST_CONSENT_REAL_AUTH") == "1":
                from app.services.auth.service import AuthService

                await conn.execute(text("CREATE TYPE public.adminrole AS ENUM ('admin_tenant','viewer')"))
                await conn.execute(text("""CREATE TABLE public.admins (
                    id uuid PRIMARY KEY, email varchar(255) NOT NULL, password_hash varchar(255) NOT NULL,
                    full_name varchar(255) NOT NULL, role public.adminrole NOT NULL, tenant_id uuid,
                    is_active boolean NOT NULL, last_login timestamptz,
                    created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now())"""))
                password_hash = AuthService.hash_password("Fixture-password-42!")
                for email, role, identity in (("a@fixture.example", "admin_tenant", tenant_id),
                                              ("b@fixture.example", "admin_tenant", other_tenant_id),
                                              ("viewer@fixture.example", "viewer", tenant_id)):
                    await conn.execute(text("""INSERT INTO public.admins (id,email,password_hash,full_name,role,tenant_id,is_active)
                        VALUES (:id,:email,:password,'Fixture',CAST(:role AS public.adminrole),:tenant,true)"""),
                        {"id": uuid.uuid4(), "email": email, "password": password_hash, "role": role, "tenant": identity})
            await conn.execute(text("CREATE TABLE public.tenant_keys (tenant_id uuid NOT NULL, key_version integer NOT NULL, encrypted_key bytea NOT NULL, is_active boolean NOT NULL)"))
            for identity in (tenant_id, other_tenant_id):
                nonce = os.urandom(12)
                wrapped = nonce + AESGCM(bytes.fromhex("11" * 32)).encrypt(nonce, os.urandom(32), None)
                await conn.execute(text("INSERT INTO public.tenant_keys VALUES (:id,1,:key,true)"), {"id": identity, "key": wrapped})
            await conn.execute(text("CREATE TYPE public.language AS ENUM ('fr','ar','en')"))
            await conn.execute(text("CREATE TYPE public.optinstatus AS ENUM ('pending','opted_in','opted_out')"))
            await conn.execute(text("CREATE TYPE public.contactsource AS ENUM ('whatsapp','web','import_csv','manual')"))
            await conn.execute(text("""CREATE TABLE tenant_fixture_consent.contacts (
                id uuid PRIMARY KEY, phone varchar(20) NOT NULL, name varchar(255),
                language public.language NOT NULL DEFAULT 'fr', cin varchar(20),
                opt_in_status public.optinstatus NOT NULL DEFAULT 'pending', tags jsonb NOT NULL DEFAULT '[]',
                source public.contactsource NOT NULL DEFAULT 'whatsapp', metadata jsonb,
                created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now())"""))
            await conn.execute(text("CREATE TABLE tenant_fixture_other.contacts (LIKE tenant_fixture_consent.contacts INCLUDING ALL)"))
            await conn.execute(text("""CREATE TABLE public.audit_logs (
                id uuid PRIMARY KEY, tenant_slug varchar(50) NOT NULL, user_id uuid, user_type varchar(20) NOT NULL,
                action varchar(20) NOT NULL, resource_type varchar(100) NOT NULL, resource_id varchar(255),
                ip_address varchar(45), user_agent text, details jsonb, created_at timestamptz NOT NULL DEFAULT now(),
                CONSTRAINT fixture_reject_audit CHECK (details->>'new_status' <> 'opted_out'))"""))
            await conn.execute(text("""CREATE TABLE public.consent_audit_outbox (
                id uuid PRIMARY KEY, sequence bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
                tenant_id uuid NOT NULL REFERENCES public.tenants(id) ON DELETE RESTRICT,
                tenant_slug varchar(50) NOT NULL, actor_id uuid, user_type varchar(20) NOT NULL,
                contact_id uuid NOT NULL, details jsonb NOT NULL, reason_state varchar(24) NOT NULL,
                reason_ciphertext text, reason_key_version integer, occurred_at timestamptz NOT NULL DEFAULT now(),
                failure_count integer NOT NULL DEFAULT 0, next_attempt_at timestamptz NOT NULL DEFAULT now(),
                last_error_type varchar(100))"""))
            await conn.execute(text("INSERT INTO tenant_fixture_consent.contacts (id,phone) VALUES (:id,'+212600000001')"),
                               {"id": contact_id})
            await conn.execute(text("INSERT INTO tenant_fixture_other.contacts (id,phone) VALUES (:id,'+212600000002')"),
                               {"id": other_contact_id})

        tenant = TenantContext(tenant_id, "fixture_consent", "Fixture", "active", None)
        other = TenantContext(other_tenant_id, "fixture_other", "Fixture Other", "active", None)
        with (patch("app.core.tenant.get_session_factory", return_value=factory),
              patch("app.services.audit.consent_outbox.get_session_factory", return_value=factory)):
            service = ContactService()
            _, before, reason_state = await service.change_opt_in_status(
                tenant, contact_id, new_status=OptInStatus.opted_in, reason="fixture-approved", admin_id=str(admin_id)
            )
            assert before == "pending" and reason_state == "encrypted"
            queued = await list_consent_audits(tenant, contact_id)
            assert len(queued["items"]) == 1 and queued["items"][0]["audit_state"] == "pending"
            assert "fixture-approved" not in repr(queued) and "ciphertext" not in repr(queued)
            assert (await list_consent_audits(other, other_contact_id))["items"] == []
            with pytest.raises(ResourceNotFoundError):
                await list_consent_audits(other, contact_id)
            assert await deliver_consent_audits() == 1
            listed = await list_consent_audits(tenant, contact_id)
            assert len(listed["items"]) == 1 and listed["items"][0]["audit_state"] == "recorded"
            assert "fixture-approved" not in repr(listed) and "ciphertext" not in repr(listed)
            async with engine.connect() as conn:
                stored = (await conn.execute(text("SELECT id,details FROM public.audit_logs"))).one()
            assert "fixture-approved" not in str(stored.details)
            cipher = get_consent_reason_cipher()
            envelope = VersionedEnvelope(version=stored.details["reason_key_version"], ciphertext=stored.details["reason_ciphertext"])
            assert await cipher.decrypt(envelope, tenant_id=tenant_id, purpose=REASON_PURPOSE, record_id=stored.id) == b"fixture-approved"
            with pytest.raises(CRIDecryptionError):
                await cipher.decrypt(envelope, tenant_id=other_tenant_id, purpose=REASON_PURPOSE, record_id=stored.id)
            assert await read_consent_reason(tenant, contact_id, stored.id, admin_id) == "fixture-approved"
            with pytest.raises(ResourceNotFoundError):
                await read_consent_reason(other, other_contact_id, stored.id, admin_id)
            with pytest.raises(ResourceNotFoundError):
                await read_consent_reason(tenant, uuid.uuid4(), stored.id, admin_id)
            if os.getenv("TEST_CONSENT_REAL_AUTH") == "1":
                from fastapi import FastAPI, Request
                from fastapi.responses import JSONResponse
                from httpx import ASGITransport, AsyncClient
                from app.api.v1.contacts import router
                from app.core.exceptions import AuthenticationError, AuthorizationError
                from app.core.redis import init_redis, close_redis
                from app.services.auth.service import AuthService
                from app.services.auth.session_manager import get_session_manager

                await init_redis()
                try:
                    auth = AuthService()
                    token_a = (await auth.login("a@fixture.example", "Fixture-password-42!", "127.0.0.1")).access_token
                    token_b = (await auth.login("b@fixture.example", "Fixture-password-42!", "127.0.0.1")).access_token
                    viewer = (await auth.login("viewer@fixture.example", "Fixture-password-42!", "127.0.0.1")).access_token
                    app = FastAPI()
                    app.include_router(router)

                    @app.middleware("http")
                    async def bind_fixture_tenant(request: Request, call_next):
                        request.state.tenant = tenant if request.headers.get("x-fixture-tenant") == "a" else other
                        return await call_next(request)

                    @app.exception_handler(AuthenticationError)
                    async def unauthenticated(_request, _error):
                        return JSONResponse({"detail": "unauthenticated"}, status_code=401)

                    @app.exception_handler(AuthorizationError)
                    async def unauthorized(_request, _error):
                        return JSONResponse({"detail": "forbidden"}, status_code=403)

                    async with AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="http://fixture") as client:
                        path = f"/contacts/{contact_id}/consent-audits/{stored.id}/reason"
                        async def get_reason(token, target):
                            return await client.get(path, headers={"Authorization": f"Bearer {token}", "x-fixture-tenant": target})
                        assert (await get_reason(viewer, "a")).status_code == 403
                        assert (await get_reason(token_b, "a")).status_code == 403
                        assert (await get_reason(token_a, "b")).status_code == 403
                        response = await get_reason(token_a, "a")
                        assert response.status_code == 200 and response.json() == {"reason": "fixture-approved"}
                        assert response.headers["cache-control"] == "no-store"
                        async with engine.begin() as conn:
                            await conn.execute(text("UPDATE public.admins SET role='viewer' WHERE email='a@fixture.example'"))
                        assert (await get_reason(token_a, "a")).status_code == 401
                        async with engine.begin() as conn:
                            await conn.execute(text("UPDATE public.admins SET role='admin_tenant' WHERE email='a@fixture.example'"))
                        from app.services.auth.jwt import JWTManager
                        await get_session_manager().invalidate_session(JWTManager.verify_token(token_a)["sub"])
                        assert (await get_reason(token_a, "a")).status_code == 401
                finally:
                    await close_redis()
            async with engine.begin() as conn:
                await conn.execute(text("ALTER TABLE public.audit_logs ADD CONSTRAINT fixture_reject_read CHECK (action <> 'consent_reason_read') NOT VALID"))
            with pytest.raises(IntegrityError):
                await read_consent_reason(tenant, contact_id, stored.id, admin_id)
            async with engine.begin() as conn:
                await conn.execute(text("ALTER TABLE public.audit_logs DROP CONSTRAINT fixture_reject_read"))
            _, before, _ = await service.change_opt_in_status(
                tenant, contact_id, new_status=OptInStatus.opted_out, reason="fixture-force-audit-failure"
            )
            assert before == "opted_in"
            with pytest.raises(IntegrityError):
                await deliver_consent_audits()
            async with engine.connect() as conn:
                status = await conn.scalar(text("SELECT opt_in_status::text FROM tenant_fixture_consent.contacts WHERE id=:id"), {"id": contact_id})
                count = await conn.scalar(text("SELECT count(*) FROM public.audit_logs WHERE action='opt_in_change' AND resource_id=:id"), {"id": str(contact_id)})
                pending = await conn.scalar(text("SELECT count(*) FROM public.consent_audit_outbox"))
            assert status == "opted_out" and count == 1 and pending == 1
            async with engine.begin() as conn:
                await conn.execute(text("ALTER TABLE public.audit_logs DROP CONSTRAINT fixture_reject_audit"))
            assert await deliver_consent_audits() == 1
            assert await deliver_consent_audits() == 0
            async with engine.begin() as conn:
                await conn.execute(text("ALTER TABLE public.consent_audit_outbox ADD CONSTRAINT fixture_reject_queue CHECK (details->>'new_status' <> 'opted_in')"))
            with pytest.raises(IntegrityError):
                await service.change_opt_in_status(
                    tenant, contact_id, new_status=OptInStatus.opted_in, reason="fixture-force-queue-failure"
                )
            async with engine.begin() as conn:
                await conn.execute(text("ALTER TABLE public.consent_audit_outbox DROP CONSTRAINT fixture_reject_queue"))
            await service.change_opt_in_status(other, other_contact_id, new_status=OptInStatus.opted_out,
                                               reason="other-institution")
            await service.change_opt_in_status(tenant, contact_id, new_status=OptInStatus.opted_in,
                                               reason="fixture-reconsent")
            assert sum(await asyncio.gather(deliver_consent_audits(1), deliver_consent_audits(1))) == 2
            assert await deliver_consent_audits() == 0
            await service.change_opt_in_status(tenant, contact_id, new_status=OptInStatus.opted_out,
                                               reason="fixture-ambiguous-commit")

            def disconnect_after_commit(_session):
                raise ConnectionError("synthetic loss after commit")

            event.listen(Session, "after_commit", disconnect_after_commit, once=True)
            try:
                with pytest.raises(ConnectionError):
                    await deliver_consent_audits(1)
            finally:
                event.remove(Session, "after_commit", disconnect_after_commit)
            # The caller could not observe success, but the DB already
            # committed both the audit and queue deletion; retry is harmless.
            assert await deliver_consent_audits() == 0
            async with engine.begin() as conn:
                await conn.execute(text("ALTER TABLE public.audit_logs ADD CONSTRAINT fixture_poison CHECK (tenant_slug <> 'fixture_consent') NOT VALID"))
            await service.change_opt_in_status(tenant, contact_id, new_status=OptInStatus.opted_in,
                                               reason="fixture-poison")
            await service.change_opt_in_status(other, other_contact_id, new_status=OptInStatus.opted_in,
                                               reason="fixture-good")
            result = await recover_consent_audits({})
            assert result == {"delivered": 1, "deferred": 1}
            async with engine.connect() as conn:
                row = (await conn.execute(text("SELECT failure_count,last_error_type,next_attempt_at > now() AS deferred FROM public.consent_audit_outbox"))).one()
                assert row == (1, "IntegrityError", True)
            async with engine.begin() as conn:
                await conn.execute(text("ALTER TABLE public.audit_logs DROP CONSTRAINT fixture_poison"))
                await conn.execute(text("UPDATE public.consent_audit_outbox SET next_attempt_at=now()"))
            assert await recover_consent_audits({}) == {"delivered": 1, "deferred": 0}
            if os.getenv("TEST_CONSENT_REAL_ARQ") == "1":
                await service.change_opt_in_status(tenant, contact_id, new_status=OptInStatus.opted_out,
                                                   reason="fixture-cron")
                worker = Worker(
                    functions=WorkerSettings.functions, cron_jobs=WorkerSettings.cron_jobs,
                    redis_settings=WorkerSettings.redis_settings, queue_name="arq:fixture-consent-audit",
                    max_jobs=1, poll_delay=0.2, handle_signals=False,
                )
                runner = asyncio.create_task(worker.async_run())
                try:
                    async with asyncio.timeout(75):
                        while True:
                            if runner.done():
                                await runner
                                raise RuntimeError("Fixture worker exited unexpectedly")
                            async with engine.connect() as conn:
                                pending = await conn.scalar(text("SELECT count(*) FROM public.consent_audit_outbox"))
                            if pending == 0:
                                break
                            await asyncio.sleep(0.25)
                finally:
                    await worker.close()
                    runner.cancel()
                    await asyncio.gather(runner, return_exceptions=True)
                async with engine.connect() as conn:
                    assert await conn.scalar(text("SELECT count(*) FROM public.audit_logs WHERE action='opt_in_change' AND resource_id=:id"), {"id": str(contact_id)}) == 6
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE public.tenant_keys SET is_active=false WHERE tenant_id=:id"), {"id": other_tenant_id})
            _, previous, reason_state = await service.change_opt_in_status(
                other, other_contact_id, new_status=OptInStatus.opted_out, reason="fixture-missing-key-secret"
            )
            assert previous == "opted_in" and reason_state == "key_unavailable"
            async with engine.connect() as conn:
                pending = (await conn.execute(text("SELECT reason_state,reason_ciphertext,details::text FROM public.consent_audit_outbox WHERE tenant_id=:id"), {"id": other_tenant_id})).one()
            assert pending.reason_state == "key_unavailable" and pending.reason_ciphertext is None
            assert "fixture-missing-key-secret" not in pending.details
            assert await deliver_consent_audits() == 1
            with pytest.raises(CRIDecryptionError):
                await service.change_opt_in_status(other, other_contact_id, new_status=OptInStatus.opted_in,
                                                   reason="fixture-missing-key-secret")
        async with engine.connect() as conn:
            expected = "opted_out" if os.getenv("TEST_CONSENT_REAL_ARQ") == "1" else "opted_in"
            assert await conn.scalar(text("SELECT opt_in_status::text FROM tenant_fixture_consent.contacts WHERE id=:id"), {"id": contact_id}) == expected
            assert await conn.scalar(text("SELECT opt_in_status::text FROM tenant_fixture_other.contacts WHERE id=:id"), {"id": other_contact_id}) == "opted_out"
            assert await conn.scalar(text("SELECT count(*) FROM public.audit_logs WHERE action='opt_in_change' AND tenant_slug='fixture_consent' AND resource_id=:id"), {"id": str(contact_id)}) == (6 if os.getenv("TEST_CONSENT_REAL_ARQ") == "1" else 5)
            assert await conn.scalar(text("SELECT count(*) FROM public.audit_logs WHERE action='opt_in_change' AND tenant_slug='fixture_other' AND resource_id=:id"), {"id": str(other_contact_id)}) == 3
            assert await conn.scalar(text("SELECT count(DISTINCT id) FROM public.audit_logs WHERE action='opt_in_change'")) == (9 if os.getenv("TEST_CONSENT_REAL_ARQ") == "1" else 8)
            assert await conn.scalar(text("SELECT count(*) FROM public.audit_logs WHERE action='consent_reason_read'")) == (2 if os.getenv("TEST_CONSENT_REAL_AUTH") == "1" else 1)
    finally:
        await engine.dispose()
