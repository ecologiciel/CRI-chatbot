"""Fingerprint published retrieval inputs without returning their contents.

This detects changes across two consecutive reads; it is not a transaction
across PostgreSQL and Qdrant and does not freeze either service during a run.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

MAX_POINTS = 10_000
BATCH_SIZE = 128


def _digest(value: Any) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


async def _read_once(retrieval: Any, tenant: Any, qdrant: Any) -> dict[str, Any]:
    ids = [str(value) for value in await retrieval._published_point_ids(tenant)]
    if not ids or len(ids) > MAX_POINTS or len(set(ids)) != len(ids):
        raise ValueError("Invalid published index point set")
    ids.sort()
    chunks: dict[str, Any] = {}
    points: dict[str, Any] = {}
    for offset in range(0, len(ids), BATCH_SIZE):
        batch = ids[offset:offset + BATCH_SIZE]
        found_chunks = await retrieval._load_published_chunks(tenant, batch)
        if set(found_chunks) != set(batch):
            raise ValueError("Published chunks changed or are missing")
        chunks.update(found_chunks)
        records = await qdrant.retrieve(collection_name=tenant.qdrant_collection, ids=batch,
                                        with_payload=True, with_vectors=True)
        for record in records:
            point = record.model_dump(mode="json")
            point_id = str(point.get("id"))
            if point_id not in batch or point_id in points or point.get("vector") is None:
                raise ValueError("Invalid or duplicate index point")
            points[point_id] = point
        if not set(batch).issubset(points):
            raise ValueError("Index points are missing")
    return {"point_count": len(ids), "chunks_sha256": _digest(chunks),
            "points_sha256": _digest(points)}


async def capture_retrieval_context(retrieval: Any, tenant: Any, qdrant: Any) -> dict[str, Any]:
    """Fail when two reads differ; do not expose source text or vectors."""
    first = await _read_once(retrieval, tenant, qdrant)
    second = await _read_once(retrieval, tenant, qdrant)
    if first != second:
        raise ValueError("Retrieval inputs changed during capture")
    return {"schema_version": 1, **first,
            "notice": "Two reads matched; this does not freeze the index during evaluation."}
