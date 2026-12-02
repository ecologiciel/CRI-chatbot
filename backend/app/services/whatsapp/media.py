"""WhatsApp media handler — download, store, and analyze media with Gemini multimodal.

Downloads media from Meta Cloud API, stores in tenant's MinIO bucket,
and analyzes with Gemini 2.5 Flash (image description/OCR, audio transcription).
"""

from __future__ import annotations

import re
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from typing import cast
from urllib.parse import urlsplit

import httpx
import structlog
from google import genai
from google.genai import types

from app.core.config import get_settings
from app.core.exceptions import WhatsAppMediaError
from app.core.minio import get_minio
from app.core.tenant import TenantContext
from app.services.antivirus import scan_document

logger = structlog.get_logger()


class MediaTooLargeError(WhatsAppMediaError):
    """The provider returned more bytes than allowed for this media type."""


# ---------------------------------------------------------------------------
# WhatsApp protocol constants (not deployment config)
# ---------------------------------------------------------------------------
META_GRAPH_URL = "https://graph.facebook.com/v21.0"
DOWNLOAD_TIMEOUT = 60.0
META_MEDIA_HOSTS = frozenset(
    {"lookaside.fbsbx.com", "lookaside.facebook.com", "graph.facebook.com"}
)


def _validate_media_url(value: object) -> str:
    """Never forward a channel token to an arbitrary URL returned by a provider."""
    if not isinstance(value, str) or len(value) > 8192 or any(ord(c) < 32 for c in value):
        raise WhatsAppMediaError("Invalid media URL")
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme == "https"
            and parsed.hostname in META_MEDIA_HOSTS
            and parsed.username is None
            and parsed.password is None
            and parsed.port in (None, 443)
            and not parsed.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        raise WhatsAppMediaError("Untrusted media URL")
    return value


ALLOWED_IMAGE_MIMES = frozenset({"image/jpeg", "image/png", "image/webp"})
ALLOWED_AUDIO_MIMES = frozenset(
    {
        "audio/ogg",
        "audio/mpeg",
        "audio/amr",
        "audio/aac",
        "audio/mp4",
    }
)
ALL_ALLOWED_MIMES = ALLOWED_IMAGE_MIMES | ALLOWED_AUDIO_MIMES

MIME_TO_EXT: dict[str, str] = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "audio/ogg": "ogg",
    "audio/mpeg": "mp3",
    "audio/amr": "amr",
    "audio/aac": "aac",
    "audio/mp4": "m4a",
}

MAX_SIZE_IMAGE = 16 * 1024 * 1024  # 16 MB
MAX_SIZE_AUDIO = 25 * 1024 * 1024  # 25 MB

# Raw audio and images can contain personal or confidential information. Keep
# external multimodal analysis disabled until an institution-specific policy,
# end-user notice and consent/authorization flow have been implemented and tested.
EXTERNAL_MEDIA_ANALYSIS_ENABLED = False

# ---------------------------------------------------------------------------
# Gemini prompts (no PII, CRI institutional tone)
# ---------------------------------------------------------------------------
IMAGE_PROMPT = (
    "Tu es l'assistant du Centre Régional d'Investissement. "
    "Décris cette image en détail. Si elle contient du texte ou un document, "
    "transcris intégralement le texte visible. Réponds en français."
)
AUDIO_PROMPT = (
    "Transcris cet audio en texte. Indique la langue détectée (FR/AR/EN). "
    "Si l'audio est inaudible, indique-le."
)


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class MediaResult:
    """Outcome of media processing — always returned, never raises."""

    extracted_text: str  # Text from Gemini analysis (empty on failure)
    minio_path: str  # "cri-{slug}/media/2026-03/{id}.jpg" (empty on failure)
    media_type: str  # "image" | "audio" | "unsupported"
    analysis: str  # "success" | error description
    success: bool


# ---------------------------------------------------------------------------
# Service class
# ---------------------------------------------------------------------------
class WhatsAppMediaHandler:
    """Download WhatsApp media, store in MinIO, analyze with Gemini multimodal."""

    def __init__(self) -> None:
        self.logger = logger.bind(service="media_handler")

    # -- Public entry point ------------------------------------------------

    async def process_media(
        self,
        tenant: TenantContext,
        media_id: str,
        mime_type: str,
    ) -> MediaResult:
        """Full media processing pipeline.

        Steps:
            1. Classify and validate mime_type
            2. Download from Meta Cloud API (2-step: resolve URL, then GET binary)
            3. Validate file size
            4. Upload to MinIO tenant bucket
            5. Analyze with Gemini 2.5 Flash multimodal
            6. Return MediaResult (never raises)

        Args:
            tenant: Current tenant context.
            media_id: WhatsApp media ID from the webhook payload.
            mime_type: MIME type reported by WhatsApp.

        Returns:
            MediaResult with extracted_text, minio_path, and success status.
        """
        # 1. Classify
        clean_mime = mime_type.split(";")[0].strip()
        media_type = self._classify_media(clean_mime)

        if media_type == "unsupported":
            return MediaResult(
                extracted_text="",
                minio_path="",
                media_type="unsupported",
                analysis=f"Format non supporté: {clean_mime}",
                success=False,
            )

        if not EXTERNAL_MEDIA_ANALYSIS_ENABLED:
            return MediaResult(
                extracted_text="",
                minio_path="",
                media_type=media_type,
                analysis="Analyse du média indisponible",
                success=False,
            )

        try:
            # 2. Download
            max_size = MAX_SIZE_IMAGE if media_type == "image" else MAX_SIZE_AUDIO
            media_bytes = await self._download_media(tenant, media_id, max_size=max_size)

            # 3. Size check
            if len(media_bytes) > max_size:
                return MediaResult(
                    extracted_text="",
                    minio_path="",
                    media_type=media_type,
                    analysis=f"Fichier trop volumineux: {len(media_bytes)} octets (max {max_size})",
                    success=False,
                )

            # Reject malware and scanner failures before persisting the file
            # or forwarding its bytes to an external analysis provider.
            await scan_document(media_bytes)

            # 4. Store in MinIO
            minio_path = await self._upload_to_minio(
                tenant,
                media_id,
                media_bytes,
                clean_mime,
            )

            # 5. Analyze with Gemini (graceful — failure does not block storage)
            extracted_text = await self._analyze_with_gemini(
                media_bytes,
                clean_mime,
                media_type,
            )

            if not extracted_text.strip():
                return MediaResult(
                    extracted_text="",
                    minio_path=minio_path,
                    media_type=media_type,
                    analysis="Analyse du média indisponible",
                    success=False,
                )

            self.logger.info(
                "whatsapp_media_processed",
                tenant_slug=tenant.slug,
                media_id=media_id,
                media_type=media_type,
                size_bytes=len(media_bytes),
                text_length=len(extracted_text),
            )

            return MediaResult(
                extracted_text=extracted_text,
                minio_path=minio_path,
                media_type=media_type,
                analysis="success",
                success=True,
            )

        except MediaTooLargeError:
            return MediaResult("", "", media_type, "Fichier trop volumineux", False)
        except Exception as exc:
            self.logger.error(
                "whatsapp_media_failed",
                tenant_slug=tenant.slug,
                media_id=media_id,
                error_type=type(exc).__name__,
            )
            return MediaResult(
                extracted_text="",
                minio_path="",
                media_type=media_type,
                analysis="Erreur lors du traitement du média",
                success=False,
            )

    # -- Private helpers ---------------------------------------------------

    @staticmethod
    def _get_access_token(tenant: TenantContext) -> str:
        """Extract WhatsApp access_token from tenant config.

        Raises:
            WhatsAppMediaError: If config or token is missing.
        """
        config = tenant.whatsapp_config
        if not config:
            raise WhatsAppMediaError(
                "Missing WhatsApp config",
                details={"tenant_slug": tenant.slug},
            )
        token = config.get("access_token", "")
        if not token:
            raise WhatsAppMediaError(
                "Missing access_token in WhatsApp config",
                details={"tenant_slug": tenant.slug},
            )
        return token

    async def _download_media(
        self, tenant: TenantContext, media_id: str, *, max_size: int = MAX_SIZE_AUDIO
    ) -> bytes:
        """Download media binary from Meta Cloud API (2-step).

        Step 1: GET /{media_id} → JSON with "url" field (CDN link).
        Step 2: GET {url} → binary content.

        Args:
            tenant: Tenant context (for access_token).
            media_id: WhatsApp media ID.

        Returns:
            Raw media bytes.

        Raises:
            WhatsAppMediaError: On download failure.
        """
        if not isinstance(media_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", media_id):
            raise WhatsAppMediaError("Invalid media identifier")
        access_token = self._get_access_token(tenant)
        headers = {"Authorization": f"Bearer {access_token}", "Accept-Encoding": "identity"}

        try:
            async with httpx.AsyncClient(
                timeout=DOWNLOAD_TIMEOUT, follow_redirects=False
            ) as client:
                # Step 1: Resolve CDN URL
                resp = await client.get(
                    f"{META_GRAPH_URL}/{media_id}",
                    headers=headers,
                )
                resp.raise_for_status()
                media_url = _validate_media_url(resp.json().get("url"))

                # Step 2: Download binary
                async with client.stream("GET", media_url, headers=headers) as resp:
                    resp.raise_for_status()
                    if resp.headers.get("content-encoding", "identity").lower() != "identity":
                        raise WhatsAppMediaError("Unsupported media content encoding")
                    content = bytearray()
                    async with aclosing(
                        cast(AsyncGenerator[bytes, None], resp.aiter_raw())
                    ) as stream:
                        async for chunk in stream:
                            if len(content) + len(chunk) > max_size:
                                raise MediaTooLargeError("Media size limit exceeded")
                            content.extend(chunk)
                    return bytes(content)

        except httpx.HTTPStatusError as exc:
            raise WhatsAppMediaError(
                f"Meta API error {exc.response.status_code}",
                details={"media_id": media_id},
            ) from exc
        except httpx.TimeoutException as exc:
            raise WhatsAppMediaError(
                "Media download timeout",
                details={"media_id": media_id},
            ) from exc

    async def _upload_to_minio(
        self,
        tenant: TenantContext,
        media_id: str,
        content: bytes,
        mime_type: str,
    ) -> str:
        """Upload media to tenant's MinIO bucket.

        Path format: media/{YYYY-MM}/{media_id}.{ext}

        Returns:
            Full MinIO path: "{bucket}/media/{YYYY-MM}/{media_id}.{ext}"
        """
        object_name = self._build_minio_path(media_id, mime_type)
        minio_client = get_minio()

        await minio_client.put_object(
            bucket_name=tenant.minio_bucket,
            object_name=object_name,
            data=BytesIO(content),
            length=len(content),
            content_type=mime_type,
        )

        full_path = f"{tenant.minio_bucket}/{object_name}"
        self.logger.debug(
            "whatsapp_media_stored",
            tenant_slug=tenant.slug,
            minio_path=full_path,
        )
        return full_path

    async def _analyze_with_gemini(
        self,
        content: bytes,
        mime_type: str,
        media_type: str,
    ) -> str:
        """Analyze media with Gemini 2.5 Flash multimodal.

        Image → description + OCR.
        Audio → transcription + language detection.

        On failure, logs a warning and returns empty string (graceful degradation).
        """
        # Keep the provider boundary closed even if a future caller bypasses
        # process_media. No tenant or end-user authorization flow exists yet.
        if not EXTERNAL_MEDIA_ANALYSIS_ENABLED:
            return ""
        prompt = IMAGE_PROMPT if media_type == "image" else AUDIO_PROMPT

        try:
            settings = get_settings()
            client = genai.Client(api_key=settings.gemini_api_key)

            response = await client.aio.models.generate_content(
                model=settings.gemini_model,
                contents=[
                    types.Content(
                        role="user",
                        parts=[
                            types.Part(text=prompt),
                            types.Part(
                                inline_data=types.Blob(
                                    mime_type=mime_type,
                                    data=content,
                                ),
                            ),
                        ],
                    ),
                ],
            )

            candidate = response.candidates[0] if response.candidates else None
            finish_reason = getattr(candidate.finish_reason, "name", None) if candidate else None
            if finish_reason != "STOP":
                self.logger.warning("whatsapp_media_analysis_incomplete", media_type=media_type)
                return ""
            return response.text or ""

        except Exception as exc:
            self.logger.warning(
                "whatsapp_media_analysis_failed",
                error_type=type(exc).__name__,
                media_type=media_type,
            )
            return ""

    @staticmethod
    def _classify_media(mime_type: str) -> str:
        """Classify MIME type into image, audio, or unsupported."""
        if mime_type in ALLOWED_IMAGE_MIMES:
            return "image"
        if mime_type in ALLOWED_AUDIO_MIMES:
            return "audio"
        return "unsupported"

    @staticmethod
    def _build_minio_path(media_id: str, mime_type: str) -> str:
        """Generate date-partitioned MinIO object path.

        Returns:
            "media/{YYYY-MM}/{media_id}.{ext}"
        """
        ext = MIME_TO_EXT.get(mime_type, "bin")
        month = datetime.now(UTC).strftime("%Y-%m")
        return f"media/{month}/{media_id}.{ext}"
