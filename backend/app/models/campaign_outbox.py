"""Durable, institution-scoped campaign send intentions."""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import UUIDMixin


class CampaignOutboxEvent(UUIDMixin, Base):
    __tablename__ = "campaign_outbox_events"
    __table_args__ = (
        CheckConstraint(
            "state IN ('pending','processing','accepted','uncertain','follow_up','resolved','canceled')",
            name="ck_campaign_outbox_state",
        ),
        CheckConstraint(
            "attempts IN (0,1) AND (state <> 'pending' OR attempts = 0) AND (state NOT IN ('processing','accepted','uncertain','follow_up','resolved') OR attempts = 1)",
            name="ck_campaign_outbox_attempts",
        ),
        CheckConstraint(
            "(state = 'processing' AND lease_token IS NOT NULL AND lease_until IS NOT NULL) OR (state <> 'processing' AND lease_token IS NULL AND lease_until IS NULL)",
            name="ck_campaign_outbox_lease",
        ),
        CheckConstraint(
            "state <> 'accepted' OR (provider_message_id IS NOT NULL AND length(provider_message_id) > 0 AND dispatch_started_at IS NOT NULL)",
            name="ck_campaign_outbox_accepted",
        ),
        CheckConstraint(
            "(state = 'resolved' AND review_decision IN ('confirmed_delivered','confirmed_not_sent','unknown_no_retry') AND review_decision IS NOT NULL AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL) OR (state <> 'resolved' AND review_decision IS NULL AND reviewed_by IS NULL AND reviewed_at IS NULL)",
            name="ck_campaign_outbox_review",
        ),
        Index(
            "uq_campaign_outbox_recipient", "tenant_id", "campaign_id", "recipient_id", unique=True
        ),
        Index("uq_campaign_outbox_contact", "tenant_id", "campaign_id", "contact_id", unique=True),
        Index("uq_campaign_outbox_sequence", "sequence", unique=True),
        Index("ix_campaign_outbox_queue", "state", "sequence"),
        {"schema": "public"},
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("public.tenants.id", ondelete="RESTRICT"), nullable=False
    )
    campaign_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    recipient_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    contact_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    sequence: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dispatch_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provider_message_id: Mapped[str | None] = mapped_column(String(255))
    outcome_code: Mapped[str | None] = mapped_column(String(64))
    review_decision: Mapped[str | None] = mapped_column(String(32))
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
