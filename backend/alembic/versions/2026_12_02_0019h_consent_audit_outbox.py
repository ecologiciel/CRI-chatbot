"""Stage a durable consent audit queue; does not enable a worker."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from alembic import op

revision = "0019h_consent"
down_revision = "0019g_mapping"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "consent_audit_outbox",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("sequence", sa.BigInteger(), sa.Identity(), nullable=False, unique=True),
        sa.Column("tenant_id", sa.UUID(), sa.ForeignKey("public.tenants.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("tenant_slug", sa.String(50), nullable=False),
        sa.Column("actor_id", sa.UUID()),
        sa.Column("user_type", sa.String(20), nullable=False),
        sa.Column("contact_id", sa.UUID(), nullable=False),
        sa.Column("details", JSONB(), nullable=False),
        sa.Column("reason_state", sa.String(24), nullable=False),
        sa.Column("reason_ciphertext", sa.Text()),
        sa.Column("reason_key_version", sa.Integer()),
        sa.Column("occurred_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("failure_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_error_type", sa.String(100)),
        sa.CheckConstraint("failure_count >= 0", name="ck_consent_audit_failures"),
        sa.CheckConstraint("(reason_state = 'encrypted' AND reason_ciphertext IS NOT NULL AND reason_key_version IS NOT NULL AND reason_key_version > 0) OR "
                           "(reason_state = 'key_unavailable' AND reason_ciphertext IS NULL AND reason_key_version IS NULL)",
                           name="ck_consent_audit_reason"),
        schema="public",
    )
    op.create_index("ix_consent_audit_pending_sequence", "consent_audit_outbox", ["sequence"], schema="public")


def downgrade() -> None:
    raise RuntimeError("Pending consent audits must be reconciled before removing this queue")
