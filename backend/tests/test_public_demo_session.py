"""Public session identifies the institution selected for the demo."""

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, HTTPException, Response
from httpx import ASGITransport, AsyncClient

from app.api.v1.public_chat import create_session, router, send_message
from app.core.tenant import TenantContext
from app.schemas.public_chat import PublicChatRequest


@asynccontextmanager
async def _fake_turn_guard(*_args):
    yield


@asynccontextmanager
async def _fake_delivery_guard(*_args):
    yield SimpleNamespace(public_config={}), None


@pytest.fixture(autouse=True)
def mock_turn_guard():
    with (patch("app.api.v1.public_chat._public_turn_guard", _fake_turn_guard),
          patch("app.api.v1.public_chat._public_delivery_guard", _fake_delivery_guard)):
        yield


@pytest.mark.asyncio
async def test_public_session_returns_tenant_name():
    tenant = TenantContext(
        id=uuid.uuid4(),
        slug="prospect",
        name="Institution Exemple",
        status="active",
        whatsapp_config=None,
    )
    redis = AsyncMock()
    redis.eval.return_value = 1
    with (
        patch(
            "app.api.v1.public_chat._resolve_public_tenant", AsyncMock(return_value=(tenant, None))
        ),
        patch("app.api.v1.public_chat.get_redis", return_value=redis),
    ):
        response = await create_session("prospect", Response())
    assert response.tenant_name == "Institution Exemple"
    assert response.tenant_slug == "prospect"
    redis.setex.assert_awaited_once()


@pytest.mark.asyncio
async def test_https_client_keeps_separate_tenant_sessions_and_rejects_reuse():
    tenants = {
        slug: TenantContext(uuid.uuid4(), slug, slug, "active", None)
        for slug in ("prospect", "prospect_extra")
    }
    stored: dict[str, str] = {}
    seen: list[tuple[str, str]] = []
    redis = AsyncMock()
    redis.eval.return_value = 1
    redis.setex.side_effect = lambda key, _ttl, value: stored.__setitem__(key, value)
    redis.get.side_effect = lambda key: stored.get(key)

    async def resolve(slug):
        return tenants[slug], SimpleNamespace(public_config={})

    async def process(tenant, _record, _payload, session_id):
        seen.append((tenant.slug, session_id))
        return {"answer": tenant.slug, "language": "fr", "sources": [], "disclaimer": "test"}

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    with (
        patch("app.api.v1.public_chat._resolve_public_tenant", side_effect=resolve),
        patch("app.api.v1.public_chat.get_redis", return_value=redis),
        patch("app.api.v1.public_chat._process_public_message", side_effect=process),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
            for slug in tenants:
                session = await client.post(f"/api/v1/public/{slug}/session")
                assert session.status_code == 200
                assert f"Path=/api/v1/public/{slug}" in session.headers["set-cookie"]
            for slug in ("prospect", "prospect_extra", "prospect"):
                reply = await client.post(f"/api/v1/public/{slug}/messages", json={"message": "Bonjour"})
                assert reply.status_code == 200 and reply.json()["answer"] == slug
            assert seen[0][1] == seen[2][1] and seen[0][1] != seen[1][1]
            forged = await client.post("/api/v1/public/prospect_extra/messages", json={"message": "Bonjour"},
                                       headers={"Cookie": f"demo_chat_session={seen[0][1]}"})
            assert forged.status_code == 401
            assert len(seen) == 3


@pytest.mark.asyncio
async def test_public_messages_disable_private_dossier_tracking():
    tenant = TenantContext(
        id=uuid.uuid4(),
        slug="prospect",
        name="Institution Exemple",
        status="active",
        whatsapp_config=None,
    )
    redis = AsyncMock()
    redis.get.return_value = '{"tenant": "prospect"}'
    redis.eval.return_value = 1
    contacts = SimpleNamespace(
        get_or_create_web_session=AsyncMock(
            return_value=SimpleNamespace(id=uuid.uuid4(), phone="web")
        )
    )
    conversation = SimpleNamespace(id=uuid.uuid4(), metadata_={})
    conversations = SimpleNamespace(
        get_or_create=AsyncMock(return_value=conversation),
        add_message=AsyncMock(),
        get_history=AsyncMock(return_value=[]),
        update_metadata=AsyncMock(),
    )
    run = AsyncMock(return_value={"response": "indisponible", "sources": []})
    with (
        patch(
            "app.api.v1.public_chat._resolve_public_tenant",
            AsyncMock(return_value=(tenant, SimpleNamespace(public_config={}))),
        ),
        patch("app.api.v1.public_chat._check_rate_limit", AsyncMock()),
        patch("app.api.v1.public_chat.get_redis", return_value=redis),
        patch("app.api.v1.public_chat.get_contact_service", return_value=contacts),
        patch("app.api.v1.public_chat.get_conversation_service", return_value=conversations),
        patch("app.api.v1.public_chat.run_conversation", run),
    ):
        await send_message(
            "prospect",
            PublicChatRequest(message="Suivre mon dossier, CIN ab123456, téléphone 212612345678"),
            "session",
        )
    assert run.await_args.kwargs["tracking_available"] is False
    assert run.await_args.kwargs["channel"] == "web"
    stored_input = conversations.add_message.await_args_list[0].args[-1]
    assert "212612345678" not in stored_input
    assert "ab123456" not in stored_input
    assert "[CIN_1]" in stored_input
    assert "[PHONE_1]" in stored_input
    assert run.await_args.kwargs["query"] == stored_input


@pytest.mark.asyncio
async def test_new_sessions_cannot_bypass_shared_message_limit():
    tenant = TenantContext(uuid.uuid4(), "prospect", "Institution", "active", None)
    counters: dict[str, int] = {}

    async def increment(_script, _key_count, key, _ttl):
        counters[key] = counters.get(key, 0) + 1
        return counters[key]

    redis = AsyncMock()
    redis.get.return_value = '{"tenant": "prospect"}'
    redis.eval.side_effect = increment
    contacts = SimpleNamespace(
        get_or_create_web_session=AsyncMock(
            return_value=SimpleNamespace(id=uuid.uuid4(), phone="web")
        )
    )
    conversations = SimpleNamespace(
        get_or_create=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4(), metadata_={})),
        add_message=AsyncMock(),
        get_history=AsyncMock(return_value=[]),
        update_metadata=AsyncMock(),
    )
    run = AsyncMock(return_value={"response": "Réponse", "sources": []})
    with (
        patch(
            "app.api.v1.public_chat._resolve_public_tenant",
            AsyncMock(return_value=(tenant, SimpleNamespace(public_config={}))),
        ),
        patch("app.api.v1.public_chat._check_rate_limit", AsyncMock()),
        patch("app.api.v1.public_chat.get_redis", return_value=redis),
        patch("app.api.v1.public_chat.get_contact_service", return_value=contacts),
        patch("app.api.v1.public_chat.get_conversation_service", return_value=conversations),
        patch("app.api.v1.public_chat.run_conversation", run),
        patch("app.api.v1.public_chat.TENANT_MESSAGE_LIMIT", 2),
    ):
        for cookie in ("session-1", "session-2"):
            await send_message("prospect", PublicChatRequest(message="Bonjour"), cookie)
        with pytest.raises(HTTPException) as exc:
            await send_message("prospect", PublicChatRequest(message="Bonjour"), "session-3")
    assert exc.value.status_code == 429
    assert run.await_count == 2
    assert counters["prospect:rl:web:shared:message"] == 3


@pytest.mark.asyncio
async def test_session_creation_platform_limit_is_shared_across_institutions():
    tenants = {
        slug: TenantContext(uuid.uuid4(), slug, slug, "active", None)
        for slug in ("first", "second", "third")
    }
    counters: dict[str, int] = {}

    async def increment(_script, _key_count, key, _ttl):
        counters[key] = counters.get(key, 0) + 1
        return counters[key]

    async def resolve(slug):
        return tenants[slug], None

    redis = AsyncMock()
    redis.eval.side_effect = increment
    with (
        patch("app.api.v1.public_chat._resolve_public_tenant", side_effect=resolve),
        patch("app.api.v1.public_chat.get_redis", return_value=redis),
        patch("app.api.v1.public_chat.PLATFORM_SESSION_LIMIT", 2),
    ):
        await create_session("first", Response())
        await create_session("second", Response())
        with pytest.raises(HTTPException) as exc:
            await create_session("third", Response())
    assert exc.value.status_code == 429
    assert redis.setex.await_count == 2

def test_public_citation_exposes_masked_provenance_without_internal_identifiers():
    from app.api.v1.public_chat import _public_citation

    source = {
        "title": "Synthèse de démonstration",
        "version": "Synthèse non officielle — private@example.com",
        "authority": "Contact 0612345678",
        "document_id": "internal-id",
        "reference": "internal-reference",
    }
    result = _public_citation(source).model_dump()
    assert "Synthèse non officielle" in result["version"]
    assert "private@example.com" not in result["version"]
    assert "0612345678" not in result["authority"]
    assert "document_id" not in result
    assert "reference" not in result


def test_public_citation_provenance_is_optional_for_older_sources():
    from app.api.v1.public_chat import _public_citation

    result = _public_citation({"title": "Document"}).model_dump()
    assert result["version"] is None
    assert result["authority"] is None


def test_public_citation_masks_identifiers_in_title_and_sections():
    from app.api.v1.public_chat import _public_citation

    source = {
        "title": "Contact private@example.com",
        "section_path": ["Téléphone 0612345678", "Conditions générales"],
        "url": "https://example.com/source",
        "page_numbers": [1],
        "language": "fr",
    }
    result = _public_citation(source)
    assert "private@example.com" not in result.title
    assert "0612345678" not in result.section_path[0]
    assert result.section_path[1] == "Conditions générales"
    assert result.url == "https://example.com/source"
    assert source["title"] == "Contact private@example.com"


@pytest.mark.parametrize("url", [
    "https://example.com/source?token=synthetic-secret",
    "https://example.com/source?X-Amz-Signature=synthetic-secret",
    "https://example.com/source?email=private%40example.com",
    "https://example.com/source?info=private%2540example.com",
    "https://example.com/source#private%40example.com",
])
def test_public_citation_omits_urls_with_detected_secrets_or_identifiers(url):
    from app.api.v1.public_chat import _public_citation
    assert _public_citation({"title": "Source", "url": url}).url is None


@pytest.mark.parametrize("url", [
    "https://www.onssa.gov.ma/plant-health/?lang=ar",
    "https://www.onssa.gov.ma/wp-content/uploads/2023/01/LOI.76-17.FR_.pdf#page=13",
])
def test_public_citation_retains_benign_official_urls(url):
    from app.api.v1.public_chat import _public_citation
    assert _public_citation({"title": "Source", "url": url}).url == url

@pytest.mark.parametrize("url", ["https://%5B/source", "https://example.com/source?x=%0a"])
def test_public_citation_omits_urls_invalid_after_decoding(url):
    from app.api.v1.public_chat import _public_citation
    assert _public_citation({"title": "Source", "url": url}).url is None
