"""Create an isolated campaign outbox; sending remains disabled.

Revision ID: 0019h_campaign
Revises: 0019g_mapping
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0019h_campaign"
down_revision = "0019g_mapping"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "campaign_outbox_events",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("public.tenants.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("campaign_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("recipient_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("contact_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("sequence", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("lease_token", postgresql.UUID(as_uuid=True)),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("dispatch_started_at", sa.DateTime(timezone=True)),
        sa.Column("provider_message_id", sa.String(255)),
        sa.Column("outcome_code", sa.String(64)),
        sa.Column("review_decision", sa.String(32)),
        sa.Column("reviewed_by", postgresql.UUID(as_uuid=True)),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "state IN ('pending','processing','accepted','uncertain','follow_up','resolved','canceled')",
            name="ck_campaign_outbox_state",
        ),
        sa.CheckConstraint(
            "attempts IN (0,1) AND (state <> 'pending' OR attempts = 0) AND (state NOT IN ('processing','accepted','uncertain','follow_up','resolved') OR attempts = 1)",
            name="ck_campaign_outbox_attempts",
        ),
        sa.CheckConstraint(
            "(state = 'processing' AND lease_token IS NOT NULL AND lease_until IS NOT NULL) OR (state <> 'processing' AND lease_token IS NULL AND lease_until IS NULL)",
            name="ck_campaign_outbox_lease",
        ),
        sa.CheckConstraint(
            "state <> 'accepted' OR (provider_message_id IS NOT NULL AND length(provider_message_id) > 0 AND dispatch_started_at IS NOT NULL)",
            name="ck_campaign_outbox_accepted",
        ),
        sa.CheckConstraint(
            "(state = 'resolved' AND review_decision IN ('confirmed_delivered','confirmed_not_sent','unknown_no_retry') AND review_decision IS NOT NULL AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL) OR (state <> 'resolved' AND review_decision IS NULL AND reviewed_by IS NULL AND reviewed_at IS NULL)",
            name="ck_campaign_outbox_review",
        ),
        schema="public",
    )
    for name, columns, unique in (
        ("uq_campaign_outbox_recipient", ["tenant_id", "campaign_id", "recipient_id"], True),
        ("uq_campaign_outbox_contact", ["tenant_id", "campaign_id", "contact_id"], True),
        ("uq_campaign_outbox_sequence", ["sequence"], True),
        ("ix_campaign_outbox_queue", ["state", "sequence"], False),
    ):
        op.create_index(name, "campaign_outbox_events", columns, unique=unique, schema="public")


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup before removing campaign outbox records")
