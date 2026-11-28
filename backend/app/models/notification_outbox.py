"""Staged durable intentions for institution-scoped dossier notifications."""

from __future__ import annotations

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


class NotificationOutboxEvent(UUIDMixin, Base):
    __tablename__ = "notification_outbox_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('decision_finale','complement_request','status_update','dossier_incomplet')",
            name="ck_notif_outbox_type",
        ),
        CheckConstraint(
            "expected_status IN ('en_cours','valide','rejete','en_attente','complement','incomplet')",
            name="ck_notif_outbox_status",
        ),
        CheckConstraint(
            "(event_type = 'decision_finale' AND expected_status IN ('valide','rejete')) OR "
            "(event_type = 'complement_request' AND expected_status IN ('complement','incomplet')) OR "
            "(event_type = 'status_update' AND expected_status = 'en_cours') OR "
            "(event_type = 'dossier_incomplet' AND expected_status = 'incomplet')",
            name="ck_notif_outbox_type_status",
        ),
        CheckConstraint(
            "state IN ('pending','processing','accepted','uncertain','follow_up','resolved','canceled')",
            name="ck_notif_outbox_state",
        ),
        CheckConstraint(
            "(origin = 'manual' AND actor_id IS NOT NULL AND source_transition_id IS NULL) OR "
            "(origin = 'transition' AND actor_id IS NULL AND source_transition_id IS NOT NULL)",
            name="ck_notif_outbox_origin",
        ),
        CheckConstraint(
            "attempts IN (0,1) AND (state <> 'pending' OR attempts = 0) AND "
            "(state NOT IN ('processing','accepted','uncertain','follow_up','resolved') OR attempts = 1)",
            name="ck_notif_outbox_attempts",
        ),
        CheckConstraint(
            "(state = 'resolved' AND review_decision IN ('confirmed_delivered','confirmed_not_sent','unknown_no_retry') "
            "AND review_decision IS NOT NULL AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL) OR "
            "(state <> 'resolved' AND review_decision IS NULL AND reviewed_by IS NULL AND reviewed_at IS NULL)",
            name="ck_notif_outbox_review",
        ),
        CheckConstraint(
            "(state = 'processing' AND lease_token IS NOT NULL AND lease_until IS NOT NULL) OR (state <> 'processing' AND lease_token IS NULL AND lease_until IS NULL)",
            name="ck_notif_outbox_lease",
        ),
        CheckConstraint(
            "state <> 'accepted' OR (provider_message_id IS NOT NULL AND length(provider_message_id)>0)",
            name="ck_notif_outbox_accepted",
        ),
        CheckConstraint(
            "recipient_fingerprint ~ '^[0-9a-f]{64}$'", name="ck_notif_outbox_fingerprint"
        ),
        CheckConstraint(
            "phone_number_id ~ '^[0-9]{1,32}$' AND template_name ~ '^[a-z0-9_]{1,200}$'",
            name="ck_notif_outbox_channel",
        ),
        Index("uq_notif_outbox_request", "tenant_id", "request_key", unique=True),
        Index("uq_notif_outbox_sequence", "sequence", unique=True),
        Index("uq_notif_outbox_transition", "source_transition_id", unique=True),
        Index("ix_notif_outbox_queue", "state", "created_at"),
        Index("ix_notif_outbox_dossier", "tenant_id", "dossier_id", "sequence"),
        {"schema": "public"},
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("public.tenants.id", ondelete="RESTRICT"), nullable=False
    )
    request_key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    origin: Mapped[str] = mapped_column(String(16), nullable=False, server_default="manual")
    source_transition_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("public.notification_transitions.id", ondelete="RESTRICT")
    )
    dossier_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    status_transition_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    contact_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    sequence: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    expected_status: Mapped[str] = mapped_column(String(32), nullable=False)
    phone_number_id: Mapped[str] = mapped_column(String(32), nullable=False)
    recipient_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    template_name: Mapped[str] = mapped_column(String(200), nullable=False)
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
