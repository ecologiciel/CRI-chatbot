"""Durable, institution-scoped import intentions; no document contents."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import UUIDMixin


class DossierImportRequest(UUIDMixin, Base):
    __tablename__ = "dossier_import_requests"
    __table_args__ = (
        CheckConstraint(
            "state IN ('uploading','queued','processing','completed','failed','review','canceled')",
            name="ck_dossier_import_state",
        ),
        CheckConstraint(
            "file_size BETWEEN 1 AND 10485760 AND file_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_dossier_import_file",
        ),
        CheckConstraint(
            "extension IN ('.csv','.xlsx','.xls') AND object_key = 'imports/manual/' || replace(id::text, '-', '') || extension",
            name="ck_dossier_import_object",
        ),
        CheckConstraint(
            "(state = 'processing' AND lease_token IS NOT NULL AND lease_until IS NOT NULL) OR (state <> 'processing' AND lease_token IS NULL AND lease_until IS NULL)",
            name="ck_dossier_import_lease",
        ),
        CheckConstraint("attempts BETWEEN 0 AND 3", name="ck_dossier_import_attempts"),
        CheckConstraint(
            "state <> 'processing' OR sync_log_id IS NOT NULL", name="ck_dossier_import_sync"
        ),
        Index("uq_dossier_import_request", "tenant_id", "request_key", unique=True),
        Index("uq_dossier_import_object", "tenant_id", "object_key", unique=True),
        Index("ix_dossier_import_queue", "state", "created_at"),
        {"schema": "public"},
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("public.tenants.id", ondelete="RESTRICT"), nullable=False
    )
    actor_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    request_key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    sync_config_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    column_mapping_snapshot: Mapped[dict | None] = mapped_column(JSONB)
    object_key: Mapped[str] = mapped_column(String(80), nullable=False)
    extension: Mapped[str] = mapped_column(String(5), nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, server_default="uploading")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    execution_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sync_log_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    outcome_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
