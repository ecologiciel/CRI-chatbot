"""Production defaults must not transmit raw media to external AI."""

import uuid
from unittest.mock import AsyncMock, patch

import pytest

from app.core.tenant import TenantContext
from app.schemas.whatsapp import IncomingMessage
from app.services.whatsapp.handler import MessageHandler
from app.services.whatsapp.media import WhatsAppMediaHandler


@pytest.mark.asyncio
@pytest.mark.parametrize("mime", ["image/jpeg", "image/png", "audio/ogg", "audio/mpeg"])
async def test_media_remains_unavailable_without_downloading_or_external_processing(mime):
    tenant = TenantContext(uuid.uuid4(), "onssa", "Fixture", "active", {"access_token": "fixture"})
    handler = WhatsAppMediaHandler()
    handler._download_media = AsyncMock()
    handler._upload_to_minio = AsyncMock()
    handler._analyze_with_gemini = AsyncMock()
    result = await handler.process_media(tenant, "synthetic", mime)
    assert not result.success
    assert result.extracted_text == "" and result.minio_path == ""
    handler._download_media.assert_not_awaited()
    handler._upload_to_minio.assert_not_awaited()
    handler._analyze_with_gemini.assert_not_awaited()


@pytest.mark.asyncio
async def test_provider_boundary_remains_closed_when_called_directly():
    handler = WhatsAppMediaHandler()
    with patch("app.services.whatsapp.media.genai.Client") as provider:
        result = await handler._analyze_with_gemini(b"private", "image/jpeg", "image")
    assert result == ""
    provider.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,mime", [("image", "image/jpeg"), ("audio", "audio/ogg")])
async def test_message_handler_reports_media_unavailable_without_provider_call(kind, mime):
    tenant = TenantContext(uuid.uuid4(), "fixture", "Fixture", "active", None)
    media = WhatsAppMediaHandler()
    media._download_media = AsyncMock()
    media._analyze_with_gemini = AsyncMock()
    handler = object.__new__(MessageHandler)
    handler._media_handler = media
    payload = {
        "id": "wamid.fixture",
        "from": "123",
        "timestamp": "1",
        "type": kind,
        kind: {"id": "fixture", "mime_type": mime},
    }
    text, path, _, unavailable = await handler._extract_content(
        tenant, IncomingMessage.model_validate(payload)
    )
    assert text is None and path is None and unavailable is True
    media._download_media.assert_not_awaited()
    media._analyze_with_gemini.assert_not_awaited()
