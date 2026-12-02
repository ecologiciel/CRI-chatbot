"""Tenant-signed durable intake against a disposable migrated database."""

import hashlib
import hmac
import json
import os
import secrets
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.exceptions import TenantInactiveError, WhatsAppSignatureError
from app.core.tenant import TenantResolver
from app.main import app
from app.services.crypto.kms import KMSService
from app.services.crypto.versioned_envelope import VersionedEnvelopeService
from app.services.whatsapp import local_relay
from app.services.whatsapp.config_envelope import seal_channel_config
from app.services.whatsapp.inbox_intake import persist_tenant_authenticated_webhook
from app.services.whatsapp.inbox_leases import claim_next, finish_claim
from app.services.whatsapp.inbox_payload import decrypt_claim

URL = os.getenv("TEST_WA_ORDER_DB_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires disposable migrated PostgreSQL")


def event(phone, message_id, status_id=None):
    value = {
        "messaging_product": "whatsapp",
        "metadata": {"display_phone_number": "fixture", "phone_number_id": phone},
        "messages": [
            {
                "id": message_id,
                "from": "212600000000",
                "timestamp": "1",
                "type": "text",
                "text": {"body": "synthetic-private-message"},
            }
        ],
    }
    if status_id:
        value["statuses"] = [
            {
                "id": status_id,
                "status": "delivered",
                "timestamp": "1",
                "recipient_id": "212600000000",
            }
        ]
    return json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [{"id": "account", "changes": [{"field": "messages", "value": value}]}],
        }
    ).encode()


def sign(raw, key):
    return "sha256=" + hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()


@pytest.mark.asyncio
async def test_encrypted_tenant_intake_commits_deduplicates_and_rejects_rotated_secret():
    engine = create_async_engine(URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = uuid.uuid4()
    master = secrets.token_hex(32)
    config = {
        "phone_number_id": "87900001",
        "app_secret": "fixture-signing-key",
        "verify_token": "fixture-verify",
        "access_token": "fixture-access",
    }
    settings = SimpleNamespace(
        kms_master_key=master,
        whatsapp_config_require_encryption=True,
        whatsapp_tenant_webhook_enabled=True,
        whatsapp_durable_inbox_enabled=True,
        webhook_proxy_shared_secret="",
        whatsapp_webhook_max_body_bytes=4096,
    )
    kms = KMSService(factory, AsyncMock(), master)
    cipher = VersionedEnvelopeService(factory, master)
    try:
        async with engine.begin() as conn:
            assert (await conn.scalar(text("SELECT current_database()"))).startswith("ragtest_")
            await conn.execute(
                text(
                    "INSERT INTO public.tenants (id,name,slug,region,status) VALUES (:id,'Fixture',:slug,'Test','active')"
                ),
                {"id": tenant_id, "slug": "watest" + tenant_id.hex},
            )
        await kms.generate_tenant_key(tenant_id)
        sealed = await seal_channel_config(tenant_id, config, cipher)
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE public.tenants SET whatsapp_config=CAST(:cfg AS jsonb) WHERE id=:id"),
                {"id": tenant_id, "cfg": json.dumps(sealed)},
            )
        with (
            patch("app.core.config.get_settings", return_value=settings),
            patch("app.core.tenant.get_session_factory", return_value=factory),
            patch("app.core.tenant_lifecycle.get_session_factory", return_value=factory),
            patch("app.services.whatsapp.inbox_intake.get_settings", return_value=settings),
            patch("app.services.whatsapp.inbox_intake.get_session_factory", return_value=factory),
            patch("app.services.whatsapp.inbox.get_session_factory", return_value=factory),
            patch("app.services.whatsapp.status_inbox.get_session_factory", return_value=factory),
            patch("app.api.v1.webhook.get_settings", return_value=settings),
            patch(
                "app.api.v1.webhook.get_redis",
                return_value=SimpleNamespace(exists=AsyncMock(return_value=1)),
            ),
        ):
            tenant = await TenantResolver.from_tenant_id_header(str(tenant_id))
            raw = event(config["phone_number_id"], "fixture-1", "fixture-status-1")
            with pytest.raises(WhatsAppSignatureError):
                await persist_tenant_authenticated_webhook(tenant, raw, sign(raw, "wrong"))
            await persist_tenant_authenticated_webhook(tenant, raw, sign(raw, config["app_secret"]))
            await persist_tenant_authenticated_webhook(tenant, raw, sign(raw, config["app_secret"]))
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                route = f"/api/v1/webhook/whatsapp/tenant/{tenant.slug}"
                challenge = await client.get(
                    route,
                    params={
                        "hub.mode": "subscribe",
                        "hub.verify_token": config["verify_token"],
                        "hub.challenge": "ok",
                    },
                )
                assert challenge.status_code == 200 and challenge.text == "ok"
                wrong = await client.post(
                    route, content=raw, headers={"X-Hub-Signature-256": sign(raw, "wrong")}
                )
                assert wrong.status_code == 403
                replay = await client.post(
                    route,
                    content=raw,
                    headers={"X-Hub-Signature-256": sign(raw, config["app_secret"])},
                )
                assert replay.status_code == 200
            # Exercise the public relay and real encrypted PostgreSQL intake in
            # one request, including retransmission and tenant authentication.
            settings.webhook_proxy_shared_secret = "fixture-relay-secret"
            relay_raw = event(config["phone_number_id"], "fixture-relay-1")
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://backend"
            ) as upstream:
                local_relay.app.state.relay_secret = settings.webhook_proxy_shared_secret
                local_relay.app.state.relay_client = upstream
                async with AsyncClient(
                    transport=ASGITransport(app=local_relay.app), base_url="https://relay"
                ) as client:
                    route = f"/wa/whatsapp/tenant/{tenant.slug}"
                    challenge = await client.get(
                        route,
                        params={
                            "hub.mode": "subscribe",
                            "hub.verify_token": config["verify_token"],
                            "hub.challenge": "fixture-challenge",
                        },
                    )
                    assert challenge.status_code == 200 and challenge.text == "fixture-challenge"
                    invalid = await client.post(
                        route,
                        content=relay_raw,
                        headers={"X-Hub-Signature-256": sign(relay_raw, "wrong")},
                    )
                    assert invalid.status_code == 403
                    headers = {"X-Hub-Signature-256": sign(relay_raw, config["app_secret"])}
                    assert (
                        await client.post(route, content=relay_raw, headers=headers)
                    ).status_code == 200
                    assert (
                        await client.post(route, content=relay_raw, headers=headers)
                    ).status_code == 200
            async with engine.connect() as conn:
                row = (
                    await conn.execute(
                        text(
                            "SELECT ciphertext FROM public.whatsapp_inbox_events WHERE tenant_id=:id"
                        ),
                        {"id": tenant_id},
                    )
                ).all()
                status_count = await conn.scalar(
                    text("SELECT count(*) FROM public.whatsapp_status_events WHERE tenant_id=:id"),
                    {"id": tenant_id},
                )
            assert len(row) == 2 and all(
                "synthetic-private-message" not in item.ciphertext for item in row
            )
            assert status_count == 1
            with patch(
                "app.services.whatsapp.inbox_leases.get_session_factory", return_value=factory
            ):
                first = await claim_next()
                assert first and first.provider_message_id == "fixture-1"
                assert (
                    await decrypt_claim(first, cipher)
                ).message.text.body == "synthetic-private-message"
                # A later message from the same citizen cannot overtake it.
                assert await claim_next() is None
                assert await finish_claim(first.id, first.lease_token, uncertain=False)
                second = await claim_next()
                assert second and second.provider_message_id == "fixture-relay-1"
                assert (
                    await decrypt_claim(second, cipher)
                ).message.text.body == "synthetic-private-message"
                assert await finish_claim(second.id, second.lease_token, uncertain=False)
            rotated = await seal_channel_config(
                tenant_id, dict(config, app_secret="fixture-rotated-key"), cipher
            )
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE public.tenants SET whatsapp_config=CAST(:cfg AS jsonb) WHERE id=:id"
                    ),
                    {"id": tenant_id, "cfg": json.dumps(rotated)},
                )
            stale = event(config["phone_number_id"], "fixture-2")
            with pytest.raises(TenantInactiveError):
                await persist_tenant_authenticated_webhook(
                    tenant, stale, sign(stale, config["app_secret"])
                )
            stale_status = json.loads(
                event(config["phone_number_id"], "unused", "fixture-status-2")
            )
            del stale_status["entry"][0]["changes"][0]["value"]["messages"]
            raw_status = json.dumps(stale_status).encode()
            with pytest.raises(TenantInactiveError):
                await persist_tenant_authenticated_webhook(
                    tenant, raw_status, sign(raw_status, config["app_secret"])
                )
            async with engine.connect() as conn:
                assert (
                    await conn.scalar(
                        text(
                            "SELECT count(*) FROM public.whatsapp_inbox_events WHERE tenant_id=:id"
                        ),
                        {"id": tenant_id},
                    )
                    == 2
                )
                assert (
                    await conn.scalar(
                        text(
                            "SELECT count(*) FROM public.whatsapp_status_events WHERE tenant_id=:id"
                        ),
                        {"id": tenant_id},
                    )
                    == 1
                )
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM public.whatsapp_status_events WHERE tenant_id=:id"),
                {"id": tenant_id},
            )
            await conn.execute(
                text("DELETE FROM public.whatsapp_inbox_events WHERE tenant_id=:id"),
                {"id": tenant_id},
            )
            await conn.execute(text("DELETE FROM public.tenants WHERE id=:id"), {"id": tenant_id})
        await engine.dispose()
