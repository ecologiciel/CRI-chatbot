"""Anonymous browser chat for explicitly enabled demonstration tenants."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
from contextlib import asynccontextmanager
from datetime import date
from urllib.parse import parse_qsl, unquote, urlsplit

from fastapi import APIRouter, Cookie, HTTPException, Response, status
from sqlalchemy import or_, select, text

from app.core.database import get_session_factory, set_tenant_search_path
from app.core.redis import get_redis
from app.core.tenant import TenantContext, TenantResolver
from app.models.enums import (
    AgentType,
    KBDocumentStatus,
    Language,
    MessageDirection,
    MessageType,
    TenantStatus,
)
from app.models.kb import KBChunk, KBDocument
from app.models.tenant import Tenant
from app.schemas.public_chat import (
    PublicChatRequest,
    PublicChatResponse,
    PublicSessionResponse,
    PublicSource,
)
from app.services.contact.service import get_contact_service
from app.services.conversation.service import get_conversation_service
from app.services.guardrails.pii_masker import get_pii_masker
from app.services.orchestrator.graph import run_conversation
from app.services.rag.generation import GenerationService
from app.services.rag.numeric_evidence import normalize_excerpt
from app.services.rag.onssa_bilan import answer_onssa_bilan
from app.services.rag.onssa_language import response_language
from app.services.rag.onssa_public_evidence import answer_onssa_public_evidence
from app.services.rag.onssa_verified_numbers import answer_onssa_verified_numbers
from app.services.rag.retrieval import _complete_provenance, _safe_page_numbers

router = APIRouter(prefix="/public", tags=["public-chat"])

COOKIE_NAME = "demo_chat_session"
SESSION_TTL_SECONDS = 7 * 24 * 60 * 60
RATE_LIMIT_MAX = 10
RATE_LIMIT_WINDOW_SECONDS = 60
# Shared budgets prevent creating fresh cookies from bypassing per-session
# limits. These conservative demo limits may affect simultaneous visitors.
TENANT_SESSION_LIMIT = 60
TENANT_MESSAGE_LIMIT = 30
PLATFORM_SESSION_LIMIT = 180
PLATFORM_MESSAGE_LIMIT = 100
_ATOMIC_WINDOW = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return count
"""
# Reserve a bounded number of database connections for in-flight demo turns.
# PostgreSQL transaction locks work across all API processes and releases them
# if the connection or transaction ends, unlike a time-limited Redis lease.
_WEB_TURN_SLOTS = asyncio.Semaphore(5)
_WEB_TURN_TIMEOUT_SECONDS = 90


@asynccontextmanager
async def _public_turn_guard(tenant: TenantContext, session_id: str):
    try:
        await asyncio.wait_for(_WEB_TURN_SLOTS.acquire(), timeout=0.1)
    except TimeoutError:
        raise HTTPException(status_code=503, detail="La démonstration est occupée. Réessayez dans un instant.") from None
    try:
        digest = hashlib.sha256(f"{tenant.id}:{session_id}".encode()).digest()
        key = int.from_bytes(digest[:8], "big", signed=True)
        factory = get_session_factory()
        async with factory() as lock_session:
            async with lock_session.begin():
                locked = await lock_session.scalar(text("SELECT pg_catalog.pg_try_advisory_xact_lock(:key)"), {"key": key})
                if not locked:
                    raise HTTPException(status_code=409, detail="Une réponse est déjà en cours pour cette conversation.")
                try:
                    async with asyncio.timeout(_WEB_TURN_TIMEOUT_SECONDS):
                        yield
                except TimeoutError:
                    raise HTTPException(status_code=504, detail="Le résultat n’a pas pu être confirmé. Vérifiez avant de réessayer.") from None
    finally:
        _WEB_TURN_SLOTS.release()


DEFAULT_DISCLAIMER = (
    "Prototype de démonstration non officiel. Les réponses reposent sur une sélection "
    "de sources publiques et ne remplacent pas les informations officielles de l’institution."
)


def _public_citation(source: dict) -> PublicSource:
    """Mask detected identifiers in display metadata before public release."""
    reference_url = source.get("verified_reference_url")
    if reference_url:
        page_match = re.fullmatch(r"page=(\d{1,3})", urlsplit(reference_url).fragment)
        # These locators have already passed the public delivery guard.
        displayed = {**source, "url": reference_url}
        if page_match:
            pages = [int(page_match[1])]
            displayed["page_numbers"] = pages
            displayed["passages"] = [
                {**passage, "page_numbers": pages} for passage in displayed["passages"]
            ]
        source = displayed
    citation = PublicSource.model_validate(source)
    masker = get_pii_masker()
    url = citation.url
    if url:
        decoded = unquote(unquote(url))
        try:
            parsed = urlsplit(decoded)
        except ValueError:
            # Encoded delimiters can make an otherwise valid URL invalid
            # when decoded. Omit it instead of failing the entire chat turn.
            parsed = None
        if parsed is None or any(ord(char) < 32 or ord(char) == 127 for char in decoded):
            parsed = None
        keys = [re.sub(r"[^a-z0-9]", "", key.lower())
                for part in ((parsed.query, parsed.fragment) if parsed else ())
                for key, _ in parse_qsl(part, keep_blank_values=True)]
        secret_key = any(
            any(marker in key for marker in (
                "token", "secret", "credential", "password", "signature",
                "apikey", "accesskey", "authorization", "session",
            )) or key in {"key", "auth"}
            for key in keys
        )
        identifiers = any(match.pii_type in {"email", "phone", "cin", "iban", "dossier"}
                          for match in masker.mask(decoded).pii_found)
        if parsed is None or secret_key or identifiers:
            url = None
    return citation.model_copy(update={
        "title": masker.mask(citation.title).masked_text if citation.title else citation.title,
        "version": masker.mask(citation.version).masked_text if citation.version else citation.version,
        "authority": masker.mask(citation.authority).masked_text if citation.authority else citation.authority,
        "section_path": [masker.mask(part).masked_text for part in citation.section_path],
        "passages": [
            passage.model_copy(update={
                "excerpt": (
                    masker.mask(passage.excerpt, preserve_public_amounts=True).masked_text
                    if source.get("verified_public_tariff") is True
                    else masker.mask(passage.excerpt).masked_text
                ),
            })
            for passage in citation.passages
        ],
        "url": url,
    })


@asynccontextmanager
async def _public_delivery_guard(tenant: TenantContext):
    """Serialize the final decision with updates to the tenant's access state.

    No database row is held during the external AI call. A disabling update
    that commits while generation runs is observed before publishing a reply.
    """
    factory = get_session_factory()
    async with factory() as session, session.begin():
        result = await session.execute(
            select(Tenant).where(Tenant.id == tenant.id).with_for_update(read=True)
        )
        current = result.scalar_one_or_none()
        if (
            current is None
            or current.status != TenantStatus.active
            or not isinstance(current.public_config, dict)
            or not current.public_config.get("web_enabled", False)
        ):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Démo introuvable")
        yield current, session


@asynccontextmanager
async def _public_source_guard(tenant: TenantContext, result: dict, session=None):
    """Keep the cited passages eligible until the delivery decision commits."""
    point_ids = result.get("chunk_ids") or []
    sources = result.get("sources") or []
    if not point_ids and not sources:
        yield True
        return
    if (not isinstance(point_ids, list) or not point_ids or
        any(not isinstance(item, str) or not item for item in point_ids) or
        not isinstance(sources, list) or not sources or
        any(not isinstance(item, dict) or not isinstance(item.get("document_id"), str)
            for item in sources)):
        yield False
        return
    if session is None:
        async with tenant.db_session() as owned_session:
            async with _public_source_guard(tenant, result, owned_session) as current:
                yield current
        return
    # Reuse the already locked delivery transaction to avoid holding one
    # extra pool connection per request while retaining both row locks.
    await set_tenant_search_path(session, tenant.db_schema)
    rows = (await session.execute(
        select(
            KBChunk.qdrant_point_id, KBChunk.content, KBChunk.metadata_.label("chunk_metadata"),
            KBDocument.id, KBDocument.title,
            KBDocument.source_authority, KBDocument.source_reference,
            KBDocument.source_version, KBDocument.source_url,
            KBDocument.published_at, KBDocument.language,
        )
        .join(KBDocument, KBDocument.id == KBChunk.document_id)
        .where(
            KBChunk.qdrant_point_id.in_(point_ids),
            KBChunk.index_version == KBDocument.active_index_version,
            KBDocument.validated_at.is_not(None),
            KBDocument.validated_by.is_not(None),
            *_complete_provenance(),
            KBDocument.status.not_in([
                KBDocumentStatus.pending_validation, KBDocumentStatus.rejected,
                KBDocumentStatus.expired,
            ]),
            or_(KBDocument.expires_at.is_(None), KBDocument.expires_at >= date.today()),
        )
        .order_by(KBDocument.id, KBChunk.id)
        .with_for_update(read=True, of=(KBDocument, KBChunk))
    )).all()
    current_ids = {str(row.qdrant_point_id) for row in rows}
    current_documents = {str(row.id): row for row in rows}
    current_chunks = {str(row.qdrant_point_id): row for row in rows}

    def passage_matches(passage: dict, document_id: str) -> bool:
        if not isinstance(passage, dict):
            return False
        point_id = passage.get("point_id")
        excerpt = passage.get("excerpt")
        if not isinstance(point_id, str) or not isinstance(excerpt, str) or not excerpt.strip():
            return False
        row = current_chunks.get(point_id)
        return (
            row is not None
            and str(row.id) == document_id
            and passage.get("page_numbers") == _safe_page_numbers((row.chunk_metadata or {}).get("page_numbers"))
            and (
                excerpt in normalize_excerpt(row.content)
                or excerpt in normalize_excerpt(get_pii_masker().mask(row.content).masked_text)
            )
        )

    def reference_matches(source: dict, base_url: str | None, passages: list[dict]) -> bool:
        reference = source.get("verified_reference_url")
        if reference is None:
            return True
        if (
            tenant.slug != "onssa"
            or not passages
            or GenerationService._safe_source_url(reference) != reference
        ):
            return False
        parsed = urlsplit(reference)
        if parsed.scheme != "https" or parsed.hostname != "www.onssa.gov.ma" or parsed.query:
            return False
        cited_rows = [current_chunks[passage["point_id"]] for passage in passages]
        if all(reference in row.content.split() for row in cited_rows):
            return True
        page = re.fullmatch(r"page=([1-9]\d{0,2})", parsed.fragment)
        return (
            page is not None
            and reference == f"{base_url}#page={page[1]}"
            and all(int(page[1]) in passage["page_numbers"] for passage in passages)
        )

    def citation_matches(source: dict) -> bool:
        row = current_documents.get(source["document_id"])
        if row is None:
            return False
        expected = {
            "title": row.title,
            "authority": row.source_authority,
            "reference": row.source_reference,
            "version": row.source_version,
            "url": GenerationService._safe_source_url(row.source_url),
            "published_at": row.published_at.isoformat() if row.published_at else None,
            "language": row.language or None,
        }
        passages = source.get("passages", [])
        return (
            all(source.get(key) == value for key, value in expected.items())
            and isinstance(passages, list)
            and all(passage_matches(passage, source["document_id"]) for passage in passages)
            and reference_matches(source, expected["url"], passages)
        )

    yield current_ids == set(point_ids) and all(citation_matches(source) for source in sources)


async def _resolve_public_tenant(slug: str) -> tuple[TenantContext, Tenant]:
    """Resolve only tenants that deliberately enabled the web demo channel."""
    tenant_context = await TenantResolver.from_slug(slug)
    factory = get_session_factory()
    async with factory() as session:
        result = await session.execute(select(Tenant).where(Tenant.id == tenant_context.id))
        tenant = result.scalar_one_or_none()

    if tenant is None or not tenant.public_config.get("web_enabled", False):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Démo introuvable")
    return tenant_context, tenant


async def _check_rate_limit(tenant: TenantContext, session_id: str) -> None:
    redis = get_redis()
    key = f"{tenant.redis_prefix}:rl:web:{session_id}"
    count = await redis.eval(_ATOMIC_WINDOW, 1, key, RATE_LIMIT_WINDOW_SECONDS)
    if count > RATE_LIMIT_MAX:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Veuillez patienter une minute avant d’envoyer un nouveau message.",
        )


async def _check_shared_rate_limit(tenant: TenantContext, operation: str) -> None:
    """Bound aggregate anonymous traffic even when callers create new sessions."""
    limits = {
        "session": (TENANT_SESSION_LIMIT, PLATFORM_SESSION_LIMIT),
        "message": (TENANT_MESSAGE_LIMIT, PLATFORM_MESSAGE_LIMIT),
    }
    tenant_limit, platform_limit = limits[operation]
    redis = get_redis()
    for key, limit in (
        (f"{tenant.redis_prefix}:rl:web:shared:{operation}", tenant_limit),
        (f"__platform__:rl:web:{operation}", platform_limit),
    ):
        count = await redis.eval(_ATOMIC_WINDOW, 1, key, RATE_LIMIT_WINDOW_SECONDS)
        if count > limit:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="La démonstration est très sollicitée. Réessayez dans une minute.",
            )


@router.post("/{slug}/session", response_model=PublicSessionResponse)
async def create_session(slug: str, response: Response) -> PublicSessionResponse:
    """Create a pseudonymous browser session for an enabled demo tenant."""
    tenant, _ = await _resolve_public_tenant(slug)
    await _check_shared_rate_limit(tenant, "session")
    session_id = secrets.token_urlsafe(24)
    redis = get_redis()
    await redis.setex(
        f"{tenant.redis_prefix}:web_session:{session_id}",
        SESSION_TTL_SECONDS,
        json.dumps({"tenant": tenant.slug}),
    )
    response.set_cookie(
        COOKIE_NAME,
        session_id,
        max_age=SESSION_TTL_SECONDS,
        secure=True,
        httponly=True,
        samesite="strict",
        path=f"/api/v1/public/{slug}",
    )
    return PublicSessionResponse(
        tenant_slug=slug, tenant_name=tenant.name, expires_in_seconds=SESSION_TTL_SECONDS
    )


@router.post("/{slug}/messages", response_model=PublicChatResponse)
async def send_message(
    slug: str,
    payload: PublicChatRequest,
    demo_chat_session: str | None = Cookie(default=None, alias=COOKIE_NAME),
) -> PublicChatResponse:
    """Persist one browser turn and execute the tenant-scoped RAG graph."""
    tenant, tenant_record = await _resolve_public_tenant(slug)
    if not demo_chat_session:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Session de démonstration requise"
        )

    redis = get_redis()
    session_raw = await redis.get(f"{tenant.redis_prefix}:web_session:{demo_chat_session}")
    if not session_raw:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expirée")
    try:
        session_data = json.loads(session_raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Session invalide"
        ) from exc
    if session_data.get("tenant") != tenant.slug:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Session non autorisée")

    await _check_rate_limit(tenant, demo_chat_session)
    await _check_shared_rate_limit(tenant, "message")
    async with _public_turn_guard(tenant, demo_chat_session):
        return await _process_public_message(tenant, tenant_record, payload, demo_chat_session)


async def _process_public_message(tenant: TenantContext, tenant_record: Tenant, payload: PublicChatRequest, demo_chat_session: str) -> PublicChatResponse:
    language = Language(payload.language) if payload.language else Language.fr
    contacts = get_contact_service()
    conversations = get_conversation_service()
    contact = await contacts.get_or_create_web_session(tenant, demo_chat_session, language)
    conversation = await conversations.get_or_create(tenant, contact.id, AgentType.public)

    # The anonymous demo does not support private dossier tracking. Minimize
    # recognized sensitive data before persistence and downstream processing.
    safe_message = get_pii_masker().mask(payload.message).masked_text
    await conversations.add_message(
        tenant, conversation.id, MessageDirection.inbound, MessageType.text, safe_message
    )
    incentive_state = (conversation.metadata_ or {}).get("incentive_state")
    result = None
    onssa_language = (response_language(safe_message) or language.value) if tenant.slug == "onssa" else None
    onssa_french = onssa_language == "fr"
    if onssa_french:
        result = await answer_onssa_bilan(tenant, safe_message)
        if result is None:
            result = await answer_onssa_public_evidence(tenant, safe_message)
    elif onssa_language in {"ar", "darija"}:
        result = await answer_onssa_bilan(tenant, safe_message, language=onssa_language)
        if result is None:
            result = await answer_onssa_verified_numbers(tenant, safe_message, language=onssa_language)
        if result is None:
            result = await answer_onssa_public_evidence(tenant, safe_message, language=onssa_language)
    if result is None:
        history = await conversations.get_history(tenant, conversation.id, limit=10)
        result = await run_conversation(
            tenant=tenant,
            phone=contact.phone,
            query=safe_message,
            conversation_history=history,
            incentive_state=incentive_state,
            conversation_id=str(conversation.id),
            tracking_available=False,
            channel="web",
        )
        if onssa_french and result.get("language") == "fr" and result.get("error") and not result.get("suppress_auto_response"):
            result = await answer_onssa_public_evidence(tenant, safe_message, fallback=True) or {
                "response": "Je ne trouve pas de passage vérifiable dans les documents publics pour répondre à cette question.",
                "language": "fr",
            }

    async with _public_delivery_guard(tenant) as (current_record, delivery_session):
        async with _public_source_guard(tenant, result, delivery_session) as evidence_current:
            if not evidence_current:
                result = dict(result)
                result.update(
                    response={
                        "fr": "Les sources ont changé pendant la préparation de la réponse. Veuillez réessayer.",
                        "ar": "تغيرت المصادر أثناء إعداد الإجابة. يُرجى إعادة المحاولة.",
                        "en": "The sources changed while preparing the answer. Please try again.",
                    }.get(result.get("language", language.value), "Les sources ont changé. Veuillez réessayer."),
                    sources=[], chunk_ids=[], confidence=0.0,
                )
            suppressed = result.get("suppress_auto_response", False)
            answer = (
                "Cette conversation n’est plus disponible. Veuillez démarrer une nouvelle session."
                if suppressed
                else result.get("response")
                or "Je ne dispose pas d’une information fiable pour répondre à cette question."
            )
            raw_sources = [] if suppressed else result.get("sources", [])
            sources = [
                _public_citation(source)
                for source in raw_sources[:3]
                if isinstance(source, dict)
            ]
            await conversations.add_message(
                tenant,
                conversation.id,
                MessageDirection.outbound,
                MessageType.text,
                answer,
                chunk_ids=[] if suppressed else result.get("chunk_ids", []),
                metadata={
                    "intent": result.get("intent"),
                    "language": result.get("language"),
                    "confidence": result.get("confidence"),
                    "sources": [source.model_dump() for source in sources],
                    "channel": "web",
                },
            )
            await conversations.update_metadata(
                tenant,
                conversation.id,
                {"incentive_state": result.get("incentive_state", incentive_state or {}), "channel": "web"},
            )

            disclaimer = current_record.public_config.get("disclaimer", DEFAULT_DISCLAIMER)
            return PublicChatResponse(
                answer=answer,
                language=result.get("language", language.value),
                sources=sources,
                disclaimer=disclaimer,
            )
