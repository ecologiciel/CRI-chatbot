"""Stage durable dossier import intentions.

Revision ID: 0019f_import
Revises: 0019e_notif
"""

import sqlalchemy as sa

from alembic import op

revision = "0019f_import"
down_revision = "0019e_notif"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dossier_import_requests",
        sa.Column("id", sa.UUID(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "tenant_id",
            sa.UUID(),
            sa.ForeignKey("public.tenants.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("actor_id", sa.UUID(), nullable=False),
        sa.Column("request_key", sa.UUID(), nullable=False),
        sa.Column("sync_config_id", sa.UUID()),
        sa.Column("object_key", sa.String(80), nullable=False),
        sa.Column("extension", sa.String(5), nullable=False),
        sa.Column("file_sha256", sa.String(64), nullable=False),
        sa.Column("file_size", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="uploading"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("lease_token", sa.UUID()),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("execution_started_at", sa.DateTime(timezone=True)),
        sa.Column("sync_log_id", sa.UUID()),
        sa.Column("outcome_code", sa.String(64)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "state IN ('uploading','queued','processing','completed','failed','review','canceled')",
            name="ck_dossier_import_state",
        ),
        sa.CheckConstraint(
            "file_size BETWEEN 1 AND 10485760 AND file_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_dossier_import_file",
        ),
        sa.CheckConstraint(
            "extension IN ('.csv','.xlsx','.xls') AND object_key = 'imports/manual/' || replace(id::text, '-', '') || extension",
            name="ck_dossier_import_object",
        ),
        sa.CheckConstraint(
            "(state = 'processing' AND lease_token IS NOT NULL AND lease_until IS NOT NULL) OR (state <> 'processing' AND lease_token IS NULL AND lease_until IS NULL)",
            name="ck_dossier_import_lease",
        ),
        sa.CheckConstraint("attempts BETWEEN 0 AND 3", name="ck_dossier_import_attempts"),
        sa.CheckConstraint(
            "state <> 'processing' OR sync_log_id IS NOT NULL", name="ck_dossier_import_sync"
        ),
        schema="public",
    )
    op.create_index(
        "uq_dossier_import_request",
        "dossier_import_requests",
        ["tenant_id", "request_key"],
        unique=True,
        schema="public",
    )
    op.create_index(
        "uq_dossier_import_object",
        "dossier_import_requests",
        ["tenant_id", "object_key"],
        unique=True,
        schema="public",
    )
    op.create_index(
        "ix_dossier_import_queue",
        "dossier_import_requests",
        ["state", "created_at"],
        schema="public",
    )


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup before removing dossier import intentions")
