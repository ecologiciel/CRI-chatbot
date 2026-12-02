"""RetrievalService — query → embed → Qdrant search → confidence scoring.

Usage:
    service = get_retrieval_service()
    result = await service.retrieve(tenant, "Quelles sont les incitations fiscales?")
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import date
from typing import Any

import structlog
from prometheus_client import Counter, Histogram
from qdrant_client.models import (
    Condition,
    FieldCondition,
    Filter,
    HasIdCondition,
    MatchAny,
    MatchValue,
    ScoredPoint,
)
from sqlalchemy import func, literal_column, or_, select

from app.core.config import get_settings
from app.core.exceptions import RetrievalError
from app.core.qdrant import get_qdrant
from app.core.tenant import TenantContext
from app.models.enums import KBDocumentStatus
from app.models.kb import KBChunk, KBDocument
from app.schemas.rag import RetrievalResult, RetrievedChunk
from app.services.ai.embeddings import get_embedding_service
from app.services.rag.ai_authorization import has_current_generation_grant

logger = structlog.get_logger()


def _complete_provenance() -> tuple:
    """Apply the same required source fields at query time as at publication."""
    return tuple(
        column.is_not(None) & column.op("~")(r"[^[:space:]]")
        for column in (
            KBDocument.source_authority,
            KBDocument.source_reference,
            KBDocument.source_version,
        )
    )


def _safe_page_numbers(value: Any) -> list[int]:
    if not isinstance(value, list):
        return []
    return sorted({item for item in value if type(item) is int and item > 0})


# ---------------------------------------------------------------------------
# Prometheus metrics
# ---------------------------------------------------------------------------
RETRIEVAL_REQUESTS = Counter(
    "cri_retrieval_requests_total",
    "Retrieval requests processed",
    ["tenant", "status"],
)
RETRIEVAL_LATENCY = Histogram(
    "cri_retrieval_latency_seconds",
    "Retrieval pipeline latency",
    ["tenant"],
    buckets=[0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0],
)
RETRIEVAL_CONFIDENCE = Histogram(
    "cri_retrieval_confidence",
    "Retrieval confidence score distribution",
    ["tenant"],
    buckets=[0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0],
)

# Defaults (per CLAUDE.md §6.2)
DEFAULT_TOP_K = 5
CONFIDENCE_THRESHOLD = 0.7

# Fields that support MatchAny (array containment) filtering
_MATCH_ANY_FIELDS = {"applicable_sectors", "legal_forms", "related_laws", "regions"}


class RetrievalService:
    """Query-time retrieval: embed query → Qdrant search → confidence scoring.

    All searches target the tenant's isolated Qdrant collection (kb_{slug}).
    """

    def __init__(self) -> None:
        self._embedder = get_embedding_service()
        self._qdrant = get_qdrant()
        self._logger = logger.bind(service="retrieval")
        self._hybrid_enabled = get_settings().rag_hybrid_search_enabled

    async def _published_point_ids(self, tenant: TenantContext) -> list[str]:
        """Return only vectors belonging to each document's published version."""
        async with tenant.db_session() as session:
            result = await session.execute(
                select(KBChunk.qdrant_point_id)
                .join(KBDocument, KBDocument.id == KBChunk.document_id)
                .where(
                    KBChunk.index_version == KBDocument.active_index_version,
                    KBDocument.validated_at.is_not(None),
                    KBDocument.validated_by.is_not(None),
                    has_current_generation_grant(),
                    *_complete_provenance(),
                    KBChunk.qdrant_point_id.is_not(None),
                    KBDocument.status.not_in(
                        [
                            KBDocumentStatus.pending_validation,
                            KBDocumentStatus.rejected,
                            KBDocumentStatus.expired,
                        ]
                    ),
                    or_(KBDocument.expires_at.is_(None), KBDocument.expires_at >= date.today()),
                )
            )
            return [value for value in result.scalars().all() if value is not None]

    async def _load_published_chunks(
        self, tenant: TenantContext, point_ids: list[str]
    ) -> dict[str, dict]:
        """Load complete source text and provenance from the active DB version.

        Qdrant is an index, not the authoritative source. Rechecking the
        published version also closes the race with a concurrent reindex.
        """
        if not point_ids:
            return {}
        async with tenant.db_session() as session:
            result = await session.execute(
                select(
                    KBChunk.qdrant_point_id,
                    KBChunk.content,
                    KBChunk.chunk_index,
                    KBChunk.document_id,
                    KBChunk.metadata_.label("chunk_metadata"),
                    KBDocument.title,
                    KBDocument.source_authority,
                    KBDocument.source_reference,
                    KBDocument.source_version,
                    KBDocument.published_at,
                    KBDocument.source_url,
                    KBDocument.language,
                )
                .join(KBDocument, KBDocument.id == KBChunk.document_id)
                .where(
                    KBChunk.qdrant_point_id.in_(point_ids),
                    KBChunk.index_version == KBDocument.active_index_version,
                    KBDocument.validated_at.is_not(None),
                    KBDocument.validated_by.is_not(None),
                    has_current_generation_grant(),
                    *_complete_provenance(),
                    KBDocument.status.not_in(
                        [
                            KBDocumentStatus.pending_validation,
                            KBDocumentStatus.rejected,
                            KBDocumentStatus.expired,
                        ]
                    ),
                    or_(KBDocument.expires_at.is_(None), KBDocument.expires_at >= date.today()),
                )
            )
            rows = result.all()
        return {
            str(row.qdrant_point_id): {
                **(row.chunk_metadata or {}),
                "content": row.content,
                "chunk_index": row.chunk_index,
                "document_id": str(row.document_id),
                "title": row.title,
                "source_authority": row.source_authority,
                "source_reference": row.source_reference,
                "source_version": row.source_version,
                "published_at": row.published_at.isoformat() if row.published_at else None,
                "source_url": row.source_url,
                "language": row.language,
                # Page attribution comes from the active PostgreSQL version,
                # never from potentially stale or altered Qdrant payloads.
                "page_numbers": _safe_page_numbers((row.chunk_metadata or {}).get("page_numbers")),
            }
            for row in rows
        }

    async def _lexical_point_ids(
        self, tenant: TenantContext, query: str, language: str | None, limit: int
    ) -> list[str]:
        """Find active chunks using PostgreSQL's indexed full-text search."""
        config: Any = literal_column("'simple'::regconfig")
        vector = func.to_tsvector(config, KBChunk.content)
        search = func.websearch_to_tsquery(config, query)
        # A natural question may contain words absent from the source even
        # when its legal reference is exact. Add bounded reference clauses.
        references = re.findall(r"\b\d{1,6}(?:[-/]\d{1,6}){1,3}\b", query)[:5]
        for reference in references:
            search = search.op("||")(func.websearch_to_tsquery(config, f'"{reference}"'))
        stmt = (
            select(KBChunk.qdrant_point_id)
            .join(KBDocument, KBDocument.id == KBChunk.document_id)
            .where(
                KBChunk.index_version == KBDocument.active_index_version,
                KBDocument.validated_at.is_not(None),
                KBDocument.validated_by.is_not(None),
                has_current_generation_grant(),
                *_complete_provenance(),
                KBChunk.qdrant_point_id.is_not(None),
                KBDocument.status.not_in(
                    [
                        KBDocumentStatus.pending_validation,
                        KBDocumentStatus.rejected,
                        KBDocumentStatus.expired,
                    ]
                ),
                or_(KBDocument.expires_at.is_(None), KBDocument.expires_at >= date.today()),
                vector.op("@@")(search),
            )
            .order_by(func.ts_rank_cd(vector, search).desc(), KBChunk.id)
            .limit(limit)
        )
        if language:
            stmt = stmt.where(KBDocument.language == language)
        async with tenant.db_session() as session:
            result = await session.execute(stmt)
            return [str(value) for value in result.scalars().all()]

    @staticmethod
    def _fuse_rankings(
        semantic: list[ScoredPoint],
        lexical_ids: list[str],
        lexical_points: list[ScoredPoint],
        limit: int,
    ) -> list[ScoredPoint]:
        """Fuse rankings without treating lexical rank as cosine confidence."""
        scores: dict[str, float] = {}
        points: dict[str, ScoredPoint] = {}
        for rank, point in enumerate(semantic, start=1):
            key = str(point.id)
            points[key] = point
            scores[key] = scores.get(key, 0.0) + 1 / (60 + rank)
        lexical_map = {str(point.id): point for point in lexical_points}
        for rank, key in enumerate((key for key in lexical_ids if key in lexical_map), start=1):
            points.setdefault(key, lexical_map[key])
            scores[key] = scores.get(key, 0.0) + 1 / (60 + rank)
        ordered = sorted(scores, key=lambda key: (-scores[key], -points[key].score, key))
        return [points[key] for key in ordered[:limit]]

    @staticmethod
    def _restrict_to_published(filter_: Filter | None, point_ids: list[str]) -> Filter:
        """Constrain Qdrant before ranking so staged points cannot displace results."""
        conditions: list[Condition] = []
        if filter_ and filter_.must:
            if isinstance(filter_.must, list):
                conditions.extend(filter_.must)
            else:
                conditions.append(filter_.must)
        ids: list[int | str] = [value for value in point_ids]
        conditions.append(HasIdCondition(has_id=ids))
        return Filter(
            must=conditions,
            should=filter_.should if filter_ else None,
            must_not=filter_.must_not if filter_ else None,
        )

    async def retrieve(
        self,
        tenant: TenantContext,
        query: str,
        top_k: int = DEFAULT_TOP_K,
        filters: dict | None = None,
        language: str | None = None,
        confidence_threshold: float = CONFIDENCE_THRESHOLD,
        allow_language_fallback: bool = False,
    ) -> RetrievalResult:
        """Retrieve relevant chunks for a query.

        Args:
            tenant: Tenant context (determines Qdrant collection).
            query: User query text.
            top_k: Number of results to return (default 5).
            filters: Optional metadata filters:
                - applicable_sectors: list[str] — match any
                - legal_forms: list[str] — match any
                - related_laws: list[str] — match any
                - regions: list[str] — match any
            language: Optional language filter (exact match: fr/ar/en).
            confidence_threshold: Minimum confidence for is_confident flag.
            allow_language_fallback: Search other languages only if the first search is empty.

        Returns:
            RetrievalResult with chunks, confidence, and metadata.

        Raises:
            RetrievalError: If embedding or search fails.
        """
        start_time = time.monotonic()
        log = self._logger.bind(
            tenant=tenant.slug,
            query_length=len(query),
            top_k=top_k,
        )

        try:
            # An empty published corpus cannot produce a grounded answer. Avoid
            # sending the question to the embedding provider in that case.
            published_ids = await self._published_point_ids(tenant)
            if not published_ids:
                latency = time.monotonic() - start_time
                RETRIEVAL_REQUESTS.labels(tenant=tenant.slug, status="success").inc()
                RETRIEVAL_LATENCY.labels(tenant=tenant.slug).observe(latency)
                RETRIEVAL_CONFIDENCE.labels(tenant=tenant.slug).observe(0.0)
                log.info("retrieval_complete", results=0, confidence=0.0,
                         is_confident=False, language_fallback=False,
                         latency_s=round(latency, 3))
                return RetrievalResult(chunks=[], confidence=0.0, query_embedding=[],
                                       total_results=0, is_confident=False)

            # 1. Embed the query
            query_embedding = await self._embedder.embed_single(
                query,
                tenant,
                task_type="RETRIEVAL_QUERY",
            )

            # 2. Build Qdrant filter
            qdrant_filter = self._build_qdrant_filter(filters, language)
            qdrant_filter = self._restrict_to_published(qdrant_filter, published_ids)

            # 3. Search Qdrant
            results = await self._qdrant.search(
                collection_name=tenant.qdrant_collection,
                query_vector=query_embedding,
                limit=top_k,
                query_filter=qdrant_filter,
                with_payload=True,
                score_threshold=0.0,  # Return all, let confidence decide
            )

            fallback_used = False
            if not results and published_ids and language and allow_language_fallback:
                # Preserve tenant collection, publication IDs and every explicit
                # metadata filter; only the document-language condition changes.
                qdrant_filter = self._restrict_to_published(
                    self._build_qdrant_filter(filters, None), published_ids
                )
                results = await self._qdrant.search(
                    collection_name=tenant.qdrant_collection,
                    query_vector=query_embedding,
                    limit=top_k,
                    query_filter=qdrant_filter,
                    with_payload=True,
                    score_threshold=0.0,
                )
                fallback_used = True

            if self._hybrid_enabled:
                try:
                    async with asyncio.timeout(3):
                        lexical_ids = await self._lexical_point_ids(
                            tenant,
                            query,
                            None if fallback_used else language,
                            max(top_k * 5, top_k),
                        )
                        if lexical_ids:
                            lexical_filter = self._restrict_to_published(qdrant_filter, lexical_ids)
                            lexical_points = await self._qdrant.search(
                                collection_name=tenant.qdrant_collection,
                                query_vector=query_embedding,
                                limit=len(lexical_ids),
                                query_filter=lexical_filter,
                                with_payload=True,
                                score_threshold=0.0,
                            )
                            results = self._fuse_rankings(
                                results, lexical_ids, lexical_points, top_k
                            )
                except Exception as exc:
                    # A temporary lexical-index failure must not take the
                    # established semantic search offline.
                    log.warning("lexical_search_failed", error_type=type(exc).__name__)

            # 4. Load full content from the tenant database and recheck its
            # publication state before exposing any Qdrant result.
            authoritative = await self._load_published_chunks(
                tenant, [str(point.id) for point in results]
            )
            chunks: list[RetrievedChunk] = []
            for point in results:
                source = authoritative.get(str(point.id))
                if source is None:
                    continue
                # Vector metadata may be stale or corrupted. Never use it as
                # a fallback for citation location, enrichment or context.
                payload = source
                chunks.append(
                    RetrievedChunk(
                        chunk_id=str(point.id),
                        document_id=payload.get("document_id", ""),
                        content=payload.get("content", ""),
                        score=point.score,
                        metadata={
                            "title": payload.get("title", ""),
                            "source_authority": payload.get("source_authority"),
                            "source_reference": payload.get("source_reference"),
                            "source_version": payload.get("source_version"),
                            "published_at": payload.get("published_at"),
                            "source_url": payload.get("source_url"),
                            "language": payload.get("language", ""),
                            "related_laws": payload.get("related_laws", []),
                            "applicable_sectors": payload.get("applicable_sectors", []),
                            "legal_forms": payload.get("legal_forms", []),
                            "regions": payload.get("regions", []),
                            "summary": payload.get("summary", ""),
                            "chunk_index": payload.get("chunk_index", 0),
                            "start_char": payload.get("start_char"),
                            "end_char": payload.get("end_char"),
                            "section_path": payload.get("section_path", []),
                            "page_numbers": payload.get("page_numbers", []),
                            # Context must come from the authoritative DB,
                            # not from an untrusted or stale vector payload.
                            "table_header": source.get("table_header"),
                        },
                    )
                )

            # 5. Compute confidence
            scores = [c.score for c in chunks]
            confidence = self._compute_confidence(scores)
            is_confident = confidence >= confidence_threshold

            # Metrics
            latency = time.monotonic() - start_time
            RETRIEVAL_REQUESTS.labels(tenant=tenant.slug, status="success").inc()
            RETRIEVAL_LATENCY.labels(tenant=tenant.slug).observe(latency)
            RETRIEVAL_CONFIDENCE.labels(tenant=tenant.slug).observe(confidence)

            log.info(
                "retrieval_complete",
                results=len(chunks),
                confidence=round(confidence, 3),
                is_confident=is_confident,
                language_fallback=fallback_used,
                latency_s=round(latency, 3),
            )

            return RetrievalResult(
                chunks=chunks,
                confidence=confidence,
                query_embedding=query_embedding,
                total_results=len(chunks),
                is_confident=is_confident,
            )

        except RetrievalError:
            raise
        except Exception as exc:
            latency = time.monotonic() - start_time
            RETRIEVAL_REQUESTS.labels(tenant=tenant.slug, status="error").inc()
            RETRIEVAL_LATENCY.labels(tenant=tenant.slug).observe(latency)

            log.error("retrieval_failed", error_type=type(exc).__name__)

            raise RetrievalError(
                message="Retrieval failed",
                details={"tenant": tenant.slug, "query_length": len(query)},
            ) from None

    def _build_qdrant_filter(
        self,
        filters: dict | None,
        language: str | None,
    ) -> Filter | None:
        """Build Qdrant Filter from user-provided filter dict.

        Supports:
            - language: MatchValue (exact match)
            - applicable_sectors, legal_forms, related_laws, regions: MatchAny
        """
        conditions: list[Condition] = []

        # Language filter (exact match)
        if language:
            conditions.append(FieldCondition(key="language", match=MatchValue(value=language)))

        # Metadata filters (MatchAny for array fields)
        if filters:
            for field_name, values in filters.items():
                if field_name in _MATCH_ANY_FIELDS and values:
                    if isinstance(values, list):
                        conditions.append(
                            FieldCondition(
                                key=field_name,
                                match=MatchAny(any=values),
                            )
                        )
                    elif isinstance(values, str):
                        conditions.append(
                            FieldCondition(
                                key=field_name,
                                match=MatchValue(value=values),
                            )
                        )

        if not conditions:
            return None

        return Filter(must=conditions)

    @staticmethod
    def _compute_confidence(scores: list[float]) -> float:
        """Compute confidence as average of top-3 similarity scores.

        Returns 0.0 if no scores are available.
        """
        if not scores:
            return 0.0
        top_scores = sorted(scores, reverse=True)[:3]
        return sum(top_scores) / len(top_scores)


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------
_retrieval_service: RetrievalService | None = None


def get_retrieval_service() -> RetrievalService:
    """Get or create the RetrievalService singleton."""
    global _retrieval_service  # noqa: PLW0603
    if _retrieval_service is None:
        _retrieval_service = RetrievalService()
    return _retrieval_service
