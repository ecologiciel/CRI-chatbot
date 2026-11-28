"""Transactional record of an imported dossier status change."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import UUIDMixin


class NotificationTransition(UUIDMixin, Base):
    __tablename__ = "notification_transitions"
    __table_args__ = (
        CheckConstraint(
            "state IN ('pending','review','completed','skipped')", name="ck_notif_transition_state"
        ),
        CheckConstraint("old_status <> new_status", name="ck_notif_transition_changed"),
        CheckConstraint("failure_count BETWEEN 0 AND 3", name="ck_notif_transition_failures"),
        Index("uq_notif_transition_history", "tenant_id", "history_id", unique=True),
        Index("ix_notif_transition_queue", "state", "created_at"),
        {"schema": "public"},
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("public.tenants.id", ondelete="RESTRICT"), nullable=False
    )
    history_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    dossier_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    sync_log_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    old_status: Mapped[str] = mapped_column(String(32), nullable=False)
    new_status: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
