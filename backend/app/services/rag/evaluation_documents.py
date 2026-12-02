"""Tenant-scoped eligibility of expected documents in evaluation cases."""

from datetime import UTC, datetime

from sqlalchemy import select

from app.models.enums import KBDocumentStatus
from app.models.kb import KBChunk, KBDocument
from app.services.rag.retrieval import _complete_provenance


def eligible_documents_query(document_ids):
    # A document is evaluable exactly when its published passages can be
    # retrieved, including during reindexing of an already published version.
    return (
        select(KBDocument.id)
        .join(KBChunk, KBChunk.document_id == KBDocument.id)
        .where(
            KBDocument.id.in_(document_ids),
            KBDocument.status.not_in(
                [
                    KBDocumentStatus.pending_validation,
                    KBDocumentStatus.rejected,
                    KBDocumentStatus.expired,
                ]
            ),
            KBDocument.validated_at.is_not(None),
            KBDocument.validated_by.is_not(None),
            *_complete_provenance(),
            KBChunk.index_version == KBDocument.active_index_version,
            KBChunk.qdrant_point_id.is_not(None),
            (KBDocument.expires_at.is_(None)) | (KBDocument.expires_at >= datetime.now(UTC).date()),
        )
        .distinct()
    )
