"""Staged durable consent audit entries; not wired to a production worker."""
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Identity, Index, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import UUIDMixin


class ConsentAuditOutbox(UUIDMixin, Base):
    __tablename__ = "consent_audit_outbox"
    __table_args__ = (
        CheckConstraint("(reason_state = 'encrypted' AND reason_ciphertext IS NOT NULL AND reason_key_version IS NOT NULL AND reason_key_version > 0) OR "
                        "(reason_state = 'key_unavailable' AND reason_ciphertext IS NULL AND reason_key_version IS NULL)",
                        name="ck_consent_audit_reason"),
        Index("ix_consent_audit_pending_sequence", "sequence"), {"schema": "public"},
    )

    sequence: Mapped[int] = mapped_column(BigInteger, Identity(), unique=True, nullable=False)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("public.tenants.id", ondelete="RESTRICT"), nullable=False)
    tenant_slug: Mapped[str] = mapped_column(String(50), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    user_type: Mapped[str] = mapped_column(String(20), nullable=False)
    contact_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    details: Mapped[dict] = mapped_column(JSONB, nullable=False)
    reason_state: Mapped[str] = mapped_column(String(24), nullable=False)
    reason_ciphertext: Mapped[str | None] = mapped_column(Text, nullable=True)
    reason_key_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_error_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
