"""Bounded readiness check for an institution's published search vectors."""
from __future__ import annotations

import math
import uuid
from numbers import Real

from sqlalchemy import select

from app.models.kb import KBChunk, KBDocument
from app.services.rag.evaluation_documents import eligible_documents_query


async def has_retrievable_vector(session, qdrant, collection: str, dimension: int) -> bool:
    """Check matching SQL/Qdrant data, without calling an AI provider.

    The caller supplies a tenant-scoped transaction and enforces a deadline.
    Only points in the explicit tenant collection can satisfy the check.
    """
    eligible = eligible_documents_query()
    stmt = (
        select(KBChunk.qdrant_point_id)
        .join(KBDocument, KBDocument.id == KBChunk.document_id)
        .where(KBDocument.id.in_(eligible), KBChunk.index_version == KBDocument.active_index_version,
               KBChunk.qdrant_point_id.is_not(None))
        .distinct()
        .execution_options(yield_per=128)
    )
    stream = await session.stream_scalars(stmt)
    try:
        async for batch in stream.partitions(128):
            ids = []
            for value in batch:
                try:
                    ids.append(str(uuid.UUID(value)))
                except (ValueError, TypeError, AttributeError):
                    # Invalid IDs must not allow publication or poison a batch.
                    continue
            if not ids:
                continue
            records = await qdrant.retrieve(
                collection_name=collection, ids=ids, with_payload=False, with_vectors=True,
            )
            expected = set(ids)
            for record in records:
                vector = record.vector
                if (
                    str(record.id) in expected
                    and isinstance(vector, list)
                    and len(vector) == dimension
                    and all(isinstance(v, Real) and not isinstance(v, bool) and math.isfinite(v)
                            for v in vector)
                ):
                    return True
        return False
    finally:
        await stream.close()
