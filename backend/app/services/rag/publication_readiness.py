"""Bounded readiness check for an institution's authorized search vectors."""
from __future__ import annotations

import math
import uuid
from numbers import Real

from sqlalchemy import select

from app.models.kb import KBChunk, KBDocument
from app.services.rag.ai_authorization import _lock_document_ai
from app.services.rag.evaluation_documents import eligible_documents_query


def _eligible_point_query():
    return (
        select(KBChunk.document_id, KBChunk.qdrant_point_id)
        .join(KBDocument, KBDocument.id == KBChunk.document_id)
        .where(KBDocument.id.in_(eligible_documents_query()),
               KBChunk.index_version == KBDocument.active_index_version,
               KBChunk.qdrant_point_id.is_not(None))
    )


async def has_retrievable_vector(session, qdrant, collection: str, dimension: int, tenant) -> bool:
    """Verify a vector and hold the matching authorization until commit.

    SQL rows are rechecked after taking the same shared document lock used by
    generation. Revocation committed while Qdrant responds cannot be missed.
    The caller supplies a tenant-scoped transaction and a deadline.
    """
    stmt = (_eligible_point_query().distinct()
            .order_by(KBChunk.document_id, KBChunk.qdrant_point_id)
            .execution_options(yield_per=128))
    stream = await session.stream(stmt)
    try:
        async for batch in stream.partitions(128):
            docs_by_point = {}
            for document_id, value in batch:
                try:
                    point_id = str(uuid.UUID(value))
                except (ValueError, TypeError, AttributeError):
                    continue
                docs_by_point.setdefault(point_id, []).append(document_id)
            if not docs_by_point:
                continue
            records = await qdrant.retrieve(
                collection_name=collection, ids=list(docs_by_point),
                with_payload=False, with_vectors=True,
            )
            candidates = []
            for record in records:
                point_id = str(record.id)
                vector = record.vector
                if (
                    point_id in docs_by_point
                    and isinstance(vector, list)
                    and len(vector) == dimension
                    and all(isinstance(v, Real) and not isinstance(v, bool) and math.isfinite(v)
                            for v in vector)
                ):
                    candidates.extend((doc_id, point_id) for doc_id in docs_by_point[point_id])
            # All paths that can acquire multiple document locks use stable order.
            for doc_id, point_id in sorted(candidates, key=lambda item: (str(item[0]), item[1])):
                await _lock_document_ai(session, tenant, doc_id, shared=True)
                still_eligible = await session.scalar(
                    _eligible_point_query().where(KBChunk.document_id == doc_id,
                                                  KBChunk.qdrant_point_id == point_id).limit(1)
                )
                if still_eligible is not None:
                    return True
        return False
    finally:
        await stream.close()
