"""Validate and lock published source evidence until a delivery decision."""

import hashlib
from contextlib import asynccontextmanager
from datetime import date

from sqlalchemy import or_, select

from app.core.database import set_tenant_search_path
from app.core.tenant import TenantContext
from app.models.enums import KBDocumentStatus
from app.models.kb import KBChunk, KBDocument
from app.services.rag.ai_authorization import has_current_generation_grant
from app.services.rag.generation import GenerationService
from app.services.rag.retrieval import _complete_provenance


@asynccontextmanager
async def source_delivery_guard(tenant: TenantContext, result: dict, session=None):
    """Keep the cited passages eligible until the delivery decision commits."""
    point_ids = result.get("chunk_ids") or []
    sources = result.get("sources") or []
    content_hashes = result.get("source_content_hashes") or {}
    if not point_ids and not sources:
        yield True
        return
    if (not isinstance(point_ids, list) or not point_ids or
        any(not isinstance(item, str) or not item for item in point_ids) or
        len(set(point_ids)) != len(point_ids) or
        not isinstance(sources, list) or not sources or
        not isinstance(content_hashes, dict) or set(content_hashes) != set(point_ids) or
        any(not isinstance(value, str) or len(value) != 64 for value in content_hashes.values()) or
        any(not isinstance(item, dict) or not isinstance(item.get("document_id"), str)
            for item in sources)):
        yield False
        return
    if session is None:
        async with tenant.db_session() as owned_session:
            async with source_delivery_guard(tenant, result, owned_session) as current:
                yield current
        return
    # Reuse the already locked delivery transaction to avoid holding one
    # extra pool connection per request while retaining both row locks.
    await set_tenant_search_path(session, tenant.db_schema)
    rows = (await session.execute(
        select(
            KBChunk.qdrant_point_id, KBDocument.id, KBDocument.title,
            KBDocument.source_authority, KBDocument.source_reference,
            KBDocument.source_version, KBDocument.source_url,
            KBDocument.published_at, KBDocument.language, KBChunk.metadata_, KBChunk.content,
        )
        .join(KBDocument, KBDocument.id == KBChunk.document_id)
        .where(
            KBChunk.qdrant_point_id.in_(point_ids),
            KBChunk.index_version == KBDocument.active_index_version,
            KBDocument.validated_at.is_not(None),
            KBDocument.validated_by.is_not(None),
            has_current_generation_grant(),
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
    # Reconstruct page and section locators from the currently published
    # passages, not from the response produced before the delivery lock.
    locators = {}
    for row in rows:
        doc_id = str(row.id)
        meta = row.metadata_ if isinstance(row.metadata_, dict) else {}
        pages = meta.get("page_numbers")
        pages = sorted({p for p in pages if type(p) is int and p > 0}) if isinstance(pages, list) else []
        path = meta.get("section_path")
        path = list(path) if isinstance(path, (list, tuple)) and all(
            isinstance(part, str) and part.strip() for part in path
        ) else []
        if doc_id not in locators:
            locators[doc_id] = {"page_numbers": pages, "section_path": path}
        else:
            prior = locators[doc_id]
            prior["page_numbers"] = sorted(set(prior["page_numbers"]) | set(pages))
            common = []
            for previous, current in zip(prior["section_path"], path, strict=False):
                if previous != current:
                    break
                common.append(previous)
            prior["section_path"] = common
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
            **locators[source["document_id"]],
        }
        return all(source.get(key) == value for key, value in expected.items())

    source_ids = [source["document_id"] for source in sources]
    content_matches = all(hashlib.sha256(row.content.encode("utf-8")).hexdigest() == content_hashes.get(str(row.qdrant_point_id)) for row in rows)
    yield (current_ids == set(point_ids) and content_matches and len(source_ids) == len(set(source_ids))
           and set(source_ids) == set(current_documents)
           and all(citation_matches(source) for source in sources))

