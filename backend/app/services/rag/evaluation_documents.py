"""Tenant-scoped eligibility of expected documents in evaluation cases."""

from datetime import UTC, datetime

from sqlalchemy import select

from app.models.enums import KBDocumentStatus
from app.models.kb import KBDocument


def eligible_documents_query(document_ids):
    return select(KBDocument.id).where(
        KBDocument.id.in_(document_ids),
        KBDocument.status == KBDocumentStatus.indexed,
        KBDocument.validated_at.is_not(None),
        KBDocument.validated_by.is_not(None),
        KBDocument.active_index_version.is_not(None),
        (KBDocument.expires_at.is_(None)) | (KBDocument.expires_at >= datetime.now(UTC).date()),
    )
