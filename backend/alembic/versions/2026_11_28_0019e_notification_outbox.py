"""Stage durable notification intentions without enabling provider sends.

Revision ID: 0019e_notif
Revises: 0019d_reply
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0019e_notif"
down_revision: str = "0019d_reply"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "notification_outbox_events",
        sa.Column("id", sa.UUID(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "tenant_id",
            sa.UUID(),
            sa.ForeignKey("public.tenants.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("request_key", sa.UUID(), nullable=False),
        sa.Column("actor_id", sa.UUID()),
        sa.Column("origin", sa.String(16), nullable=False, server_default="manual"),
        sa.Column("source_transition_id", sa.UUID()),
        sa.Column("dossier_id", sa.UUID(), nullable=False),
        sa.Column("status_transition_id", sa.UUID()),
        sa.Column("contact_id", sa.UUID(), nullable=False),
        sa.Column("sequence", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("event_type", sa.String(32), nullable=False),
        sa.Column("expected_status", sa.String(32), nullable=False),
        sa.Column("phone_number_id", sa.String(32), nullable=False),
        sa.Column("recipient_fingerprint", sa.String(64), nullable=False),
        sa.Column("template_name", sa.String(200), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("lease_token", sa.UUID()),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("dispatch_started_at", sa.DateTime(timezone=True)),
        sa.Column("provider_message_id", sa.String(255)),
        sa.Column("outcome_code", sa.String(64)),
        sa.Column("review_decision", sa.String(32)),
        sa.Column("reviewed_by", sa.UUID()),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "event_type IN ('decision_finale','complement_request','status_update','dossier_incomplet')",
            name="ck_notif_outbox_type",
        ),
        sa.CheckConstraint(
            "expected_status IN ('en_cours','valide','rejete','en_attente','complement','incomplet')",
            name="ck_notif_outbox_status",
        ),
        sa.CheckConstraint(
            "(event_type = 'decision_finale' AND expected_status IN ('valide','rejete')) OR "
            "(event_type = 'complement_request' AND expected_status IN ('complement','incomplet')) OR "
            "(event_type = 'status_update' AND expected_status = 'en_cours') OR "
            "(event_type = 'dossier_incomplet' AND expected_status = 'incomplet')",
            name="ck_notif_outbox_type_status",
        ),
        sa.CheckConstraint(
            "state IN ('pending','processing','accepted','uncertain','follow_up','resolved','canceled')",
            name="ck_notif_outbox_state",
        ),
        sa.CheckConstraint(
            "(origin = 'manual' AND actor_id IS NOT NULL AND source_transition_id IS NULL) OR "
            "(origin = 'transition' AND actor_id IS NULL AND source_transition_id IS NOT NULL)",
            name="ck_notif_outbox_origin",
        ),
        sa.CheckConstraint(
            "attempts IN (0,1) AND (state <> 'pending' OR attempts = 0) AND "
            "(state NOT IN ('processing','accepted','uncertain','follow_up','resolved') OR attempts = 1)",
            name="ck_notif_outbox_attempts",
        ),
        sa.CheckConstraint(
            "(state = 'resolved' AND review_decision IN ('confirmed_delivered','confirmed_not_sent','unknown_no_retry') "
            "AND review_decision IS NOT NULL AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL) OR "
            "(state <> 'resolved' AND review_decision IS NULL AND reviewed_by IS NULL AND reviewed_at IS NULL)",
            name="ck_notif_outbox_review",
        ),
        sa.CheckConstraint(
            "(state = 'processing' AND lease_token IS NOT NULL AND lease_until IS NOT NULL) OR (state <> 'processing' AND lease_token IS NULL AND lease_until IS NULL)",
            name="ck_notif_outbox_lease",
        ),
        sa.CheckConstraint(
            "state <> 'accepted' OR (provider_message_id IS NOT NULL AND length(provider_message_id)>0)",
            name="ck_notif_outbox_accepted",
        ),
        sa.CheckConstraint(
            "recipient_fingerprint ~ '^[0-9a-f]{64}$'", name="ck_notif_outbox_fingerprint"
        ),
        sa.CheckConstraint(
            "phone_number_id ~ '^[0-9]{1,32}$' AND template_name ~ '^[a-z0-9_]{1,200}$'",
            name="ck_notif_outbox_channel",
        ),
        schema="public",
    )
    for name, columns, unique in (
        ("uq_notif_outbox_request", ["tenant_id", "request_key"], True),
        ("uq_notif_outbox_sequence", ["sequence"], True),
        ("uq_notif_outbox_transition", ["source_transition_id"], True),
        ("ix_notif_outbox_queue", ["state", "created_at"], False),
        ("ix_notif_outbox_dossier", ["tenant_id", "dossier_id", "sequence"], False),
    ):
        op.create_index(name, "notification_outbox_events", columns, unique=unique, schema="public")

    op.create_table(
        "notification_transitions",
        sa.Column("id", sa.UUID(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "tenant_id",
            sa.UUID(),
            sa.ForeignKey("public.tenants.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("history_id", sa.UUID(), nullable=False),
        sa.Column("dossier_id", sa.UUID(), nullable=False),
        sa.Column("sync_log_id", sa.UUID(), nullable=False),
        sa.Column("old_status", sa.String(32), nullable=False),
        sa.Column("new_status", sa.String(32), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("failure_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("retry_after", sa.DateTime(timezone=True)),
        sa.Column("reason_code", sa.String(64)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "state IN ('pending','review','completed','skipped')", name="ck_notif_transition_state"
        ),
        sa.CheckConstraint("old_status <> new_status", name="ck_notif_transition_changed"),
        sa.CheckConstraint("failure_count BETWEEN 0 AND 3", name="ck_notif_transition_failures"),
        schema="public",
    )
    op.create_index(
        "uq_notif_transition_history",
        "notification_transitions",
        ["tenant_id", "history_id"],
        unique=True,
        schema="public",
    )
    op.create_index(
        "ix_notif_transition_queue",
        "notification_transitions",
        ["state", "created_at"],
        schema="public",
    )
    op.create_foreign_key(
        "fk_notif_outbox_transition",
        "notification_outbox_events",
        "notification_transitions",
        ["source_transition_id"],
        ["id"],
        source_schema="public",
        referent_schema="public",
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup before removing the notification outbox")
