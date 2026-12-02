"""Content-bound authorization primitives for an external AI provider.

These helpers do not grant permission by themselves. Callers must persist an
explicit review atomically and enforce it at every external-data boundary.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, date, datetime

from fastapi import HTTPException
from sqlalchemy import or_, select, text

from app.core.config import get_settings
from app.core.exceptions import ResourceNotFoundError, ValidationError
from app.core.minio import ObjectSizeLimitError, get_object_bytes_limited
from app.core.tenant import TenantContext
from app.models.audit import AuditLog
from app.models.kb import KBChunk, KBDocument, KBDocumentAIGrant
from app.schemas.rag import RetrievedChunk
from app.services.rag.publication_policy import ensure_validated

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_PURPOSES = frozenset({"embedding", "generation"})
_ingestion_authorization: ContextVar[tuple[uuid.UUID, uuid.UUID, str] | None] = ContextVar(
    "document_ai_ingestion_authorization", default=None
)


def require_ingestion_authorization(tenant: TenantContext, document_id: uuid.UUID) -> str:
    current = _ingestion_authorization.get()
    if current is None or current[:2] != (tenant.id, document_id):
        raise ValidationError("Autorisation IA de l'indexation absente.")
    return current[2]


def has_current_generation_grant():
    """SQL predicate for an active Gemini grant bound to the published index."""
    return (
        select(KBDocumentAIGrant.document_id)
        .where(
            KBDocumentAIGrant.document_id == KBDocument.id,
            KBDocumentAIGrant.provider == "gemini",
            KBDocumentAIGrant.allow_generation.is_(True),
            KBDocumentAIGrant.revoked_at.is_(None),
            KBDocumentAIGrant.index_version == KBDocument.active_index_version,
            KBDocument.active_index_version.is_not(None),
        )
        .correlate(KBDocument)
        .exists()
    )


def has_ingestion_grant():
    """SQL predicate for a current grant; file bytes are rechecked by the worker."""
    return (
        select(KBDocumentAIGrant.document_id)
        .where(
            KBDocumentAIGrant.document_id == KBDocument.id,
            KBDocumentAIGrant.provider == "gemini",
            KBDocumentAIGrant.allow_embedding.is_(True),
            KBDocumentAIGrant.allow_generation.is_(True),
            KBDocumentAIGrant.revoked_at.is_(None),
        )
        .correlate(KBDocument)
        .exists()
    )


async def _lock_document_ai(
    session, tenant: TenantContext, document_id: uuid.UUID, *, shared: bool = False,
) -> None:
    """Serialize authorization changes and protected sends across processes."""
    statement = ("SELECT pg_advisory_xact_lock_shared(hashtextextended(:key, 0))" if shared
                 else "SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")
    await session.execute(
        text(statement),
        {"key": f"kb-ai:{tenant.id}:{document_id}"},
    )


@dataclass(frozen=True)
class DocumentAIGrant:
    """A review of exact original bytes for one tenant, document and provider."""

    tenant_id: uuid.UUID
    document_id: uuid.UUID
    reviewed_by: uuid.UUID
    reviewed_at: datetime
    file_sha256: str
    provider: str
    purposes: frozenset[str]
    revoked_at: datetime | None = None

    def __post_init__(self) -> None:
        if not all(isinstance(value, uuid.UUID) for value in (self.tenant_id, self.document_id, self.reviewed_by)):
            raise ValueError("Identifiants invalides")
        if not isinstance(self.reviewed_at, datetime) or self.reviewed_at.tzinfo is None or self.reviewed_at.utcoffset() is None:
            raise ValueError("Date de validation sans fuseau horaire")
        if self.revoked_at is not None and (not isinstance(self.revoked_at, datetime) or self.revoked_at.tzinfo is None or self.revoked_at.utcoffset() is None):
            raise ValueError("Date de révocation sans fuseau horaire")
        if not isinstance(self.file_sha256, str) or not _SHA256.fullmatch(self.file_sha256):
            raise ValueError("Empreinte SHA-256 invalide")
        if not isinstance(self.provider, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", self.provider):
            raise ValueError("Fournisseur invalide")
        if not isinstance(self.purposes, frozenset) or not self.purposes or not self.purposes <= _PURPOSES:
            raise ValueError("Finalité invalide")

    def permits(
        self, *, tenant_id: uuid.UUID, document_id: uuid.UUID, provider: str,
        purpose: str, file_bytes: bytes,
    ) -> bool:
        """Fail closed on mismatch or revocation; never log the document bytes."""
        if (
            self.revoked_at is not None
            or tenant_id != self.tenant_id
            or document_id != self.document_id
            or provider != self.provider
            or not isinstance(purpose, str)
            or purpose not in self.purposes
            or not isinstance(file_bytes, bytes)
        ):
            return False
        return hmac.compare_digest(self.file_sha256, hashlib.sha256(file_bytes).hexdigest())


async def review_document_ai_grant(
    tenant: TenantContext, document_id: uuid.UUID, actor_id: uuid.UUID,
    expected_sha256: str, provider: str, purposes: frozenset[str],
) -> None:
    """Persist a review only if the stored file matches the reviewed digest.

    The caller must obtain explicit human approval and identify the provider.
    No queue or external AI call is initiated here. Downloading before an AI
    call must still verify this binding and coordinate revocation separately.
    """
    async with tenant.db_session() as session:
        await _lock_document_ai(session, tenant, document_id)
        document = await session.scalar(
            select(KBDocument).where(KBDocument.id == document_id).with_for_update()
        )
        if document is None:
            raise ResourceNotFoundError("Document introuvable.")
        ensure_validated(document)
        await record_document_ai_grant(session, tenant, document, actor_id, expected_sha256, provider, purposes)


async def record_document_ai_grant(
    session, tenant: TenantContext, document: KBDocument, actor_id: uuid.UUID,
    expected_sha256: str, provider: str, purposes: frozenset[str],
) -> None:
    """Record a grant in the caller's locked document transaction."""
    candidate = DocumentAIGrant(
        tenant_id=tenant.id, document_id=document.id, reviewed_by=actor_id,
        reviewed_at=datetime.now(UTC), file_sha256=expected_sha256, provider=provider,
        purposes=purposes,
    )
    if not document.file_path:
        raise ValidationError("Le fichier du document est indisponible.")
    try:
        file_bytes = await get_object_bytes_limited(
            tenant.minio_bucket, document.file_path, max_bytes=get_settings().kb_max_file_size_bytes,
        )
    except ObjectSizeLimitError:
        raise ValidationError("Le fichier dépasse la taille autorisée.") from None
    except Exception:
        raise HTTPException(status_code=503, detail="Stockage temporairement indisponible.") from None
    if not candidate.permits(
        tenant_id=tenant.id, document_id=document.id, provider=provider,
        purpose=next(iter(purposes)), file_bytes=file_bytes,
    ):
        raise ValidationError("Le fichier a changé depuis sa consultation. Veuillez le réexaminer.")
    row = await session.get(KBDocumentAIGrant, document.id)
    if row is None:
        row = KBDocumentAIGrant(document_id=document.id)
        session.add(row)
    row.file_sha256 = expected_sha256
    row.provider = provider
    row.allow_embedding = "embedding" in purposes
    row.allow_generation = "generation" in purposes
    row.reviewed_by = actor_id
    row.reviewed_at = datetime.now(UTC)
    row.revoked_at = None
    row.index_version = None
    session.add(AuditLog(
        tenant_slug=tenant.slug, user_id=actor_id, user_type="admin",
        action="kb_ai_grant", resource_type="kb_document", resource_id=str(document.id),
        details={"provider": provider, "purposes": sorted(purposes)},
    ))
    await session.flush()


async def revoke_document_ai_grant(
    tenant: TenantContext, document_id: uuid.UUID, actor_id: uuid.UUID,
) -> bool:
    """Revoke the stored decision and audit atomically; repeated requests are harmless."""
    async with tenant.db_session() as session:
        await _lock_document_ai(session, tenant, document_id)
        document = await session.scalar(
            select(KBDocument).where(KBDocument.id == document_id).with_for_update()
        )
        if document is None:
            raise ResourceNotFoundError("Document introuvable.")
        row = await session.get(KBDocumentAIGrant, document_id)
        if row is None or row.revoked_at is not None:
            return False
        row.revoked_at = max(datetime.now(UTC), row.reviewed_at)
        row.index_version = None
        session.add(AuditLog(
            tenant_slug=tenant.slug, user_id=actor_id, user_type="admin",
            action="kb_ai_revoke", resource_type="kb_document", resource_id=str(document_id),
            details={},
        ))
        await session.flush()
        return True


@asynccontextmanager
async def authorized_document_for_ingestion(
    tenant: TenantContext, document_id: uuid.UUID,
) -> AsyncIterator[tuple[KBDocument, bytes]]:
    """Hold the authorization lock while a worker uses reviewed source bytes.

    Revocation waits for an already-started protected operation to finish.
    This guard alone does not protect generation or direct service calls.
    """
    async with tenant.db_session() as session:
        await _lock_document_ai(session, tenant, document_id)
        document = await session.get(KBDocument, document_id)
        if document is None:
            raise ResourceNotFoundError("Document introuvable.")
        ensure_validated(document)
        row = await session.get(KBDocumentAIGrant, document_id)
        if row is None or not document.file_path:
            raise ValidationError("Autorisation IA du document absente.")
        grant = DocumentAIGrant(
            tenant_id=tenant.id, document_id=document_id, reviewed_by=row.reviewed_by,
            reviewed_at=row.reviewed_at, file_sha256=row.file_sha256, provider=row.provider,
            purposes=frozenset(purpose for purpose, allowed in (
                ("embedding", row.allow_embedding), ("generation", row.allow_generation)
            ) if allowed), revoked_at=row.revoked_at,
        )
        try:
            file_bytes = await get_object_bytes_limited(
                tenant.minio_bucket, document.file_path, max_bytes=get_settings().kb_max_file_size_bytes,
            )
        except ObjectSizeLimitError:
            raise ValidationError("Le fichier dépasse la taille autorisée.") from None
        except Exception:
            raise HTTPException(status_code=503, detail="Stockage temporairement indisponible.") from None
        if not all(grant.permits(
            tenant_id=tenant.id, document_id=document_id, provider="gemini",
            purpose=purpose, file_bytes=file_bytes,
        ) for purpose in ("embedding", "generation")):
            raise ValidationError("Autorisation IA absente, révoquée ou périmée.")
        token = _ingestion_authorization.set((tenant.id, document_id, grant.file_sha256))
        try:
            yield document, file_bytes
        finally:
            _ingestion_authorization.reset(token)


@asynccontextmanager
async def authorized_chunks_for_generation(
    tenant: TenantContext, chunks: list[RetrievedChunk],
) -> AsyncIterator[None]:
    """Lock all source grants and verify exact published passages until send ends."""
    if not chunks or any(not isinstance(chunk, RetrievedChunk) for chunk in chunks):
        raise ValidationError("Sources IA invalides.")
    try:
        document_ids = sorted({uuid.UUID(chunk.document_id) for chunk in chunks}, key=str)
    except (ValueError, TypeError, AttributeError):
        raise ValidationError("Sources IA invalides.") from None
    point_ids = [chunk.chunk_id for chunk in chunks]
    if any(not isinstance(point, str) or not point for point in point_ids) or len(set(point_ids)) != len(point_ids):
        raise ValidationError("Sources IA invalides.")
    async with tenant.db_session() as session:
        # A stable order prevents deadlocks when concurrent answers share documents.
        for document_id in document_ids:
            await _lock_document_ai(session, tenant, document_id, shared=True)
        result = await session.execute(
            select(KBChunk, KBDocument)
            .join(KBDocument, KBDocument.id == KBChunk.document_id)
            .where(
                KBChunk.qdrant_point_id.in_(point_ids),
                KBChunk.index_version == KBDocument.active_index_version,
                has_current_generation_grant(),
                or_(KBDocument.expires_at.is_(None), KBDocument.expires_at >= date.today()),
            )
        )
        rows = {str(chunk.qdrant_point_id): (chunk, document) for chunk, document in result.all()}
        if len(rows) != len(chunks):
            raise ValidationError("Les sources autorisées ont changé.")
        for supplied in chunks:
            stored, document = rows[supplied.chunk_id]
            ensure_validated(document)
            meta = stored.metadata_ or {}
            pages = meta.get("page_numbers")
            pages = sorted({p for p in pages if type(p) is int and p > 0}) if isinstance(pages, list) else []
            expected = {
                "title": document.title,
                "source_authority": document.source_authority,
                "source_reference": document.source_reference,
                "source_version": document.source_version,
                "published_at": document.published_at.isoformat() if document.published_at else None,
                "source_url": document.source_url,
                "language": document.language,
                "table_header": meta.get("table_header"),
                "page_numbers": pages,
                "section_path": meta.get("section_path", []),
            }
            if (str(document.id) != supplied.document_id or stored.content != supplied.content
                    or not isinstance(supplied.metadata, dict)
                    or any(supplied.metadata.get(key) != value for key, value in expected.items())):
                raise ValidationError("Les sources autorisées ont changé.")
        yield
