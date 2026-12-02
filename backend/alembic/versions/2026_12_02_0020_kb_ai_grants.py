"""Create empty, tenant-scoped AI authorization records.

Revision ID: 0020_kb_ai_grants
Revises: 0019g_mapping
"""

import re

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "0020_kb_ai_grants"
down_revision = "0019g_mapping"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    slugs = bind.execute(sa.text("SELECT slug FROM public.tenants ORDER BY slug")).scalars().all()
    schemas = ["tenant_template"]
    for slug in slugs:
        if not isinstance(slug, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_]*", slug):
            raise ValueError("Invalid tenant slug")
        schema = f"tenant_{slug}"
        if schema == "tenant_template" or len(schema) > 63:
            raise ValueError("Invalid tenant schema")
        exists = bind.execute(
            sa.text("SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname=:name)"),
            {"name": schema},
        ).scalar_one()
        if not exists:
            raise RuntimeError(f"Missing tenant schema: {schema}")
        schemas.append(schema)
    for schema in schemas:
        op.create_table(
            "kb_document_ai_grants",
            sa.Column("document_id", UUID(as_uuid=True), sa.ForeignKey(f"{schema}.kb_documents.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("file_sha256", sa.String(64), nullable=False),
            sa.Column("provider", sa.String(64), nullable=False),
            sa.Column("allow_embedding", sa.Boolean(), nullable=False),
            sa.Column("allow_generation", sa.Boolean(), nullable=False),
            sa.Column("reviewed_by", UUID(as_uuid=True), nullable=False),
            sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True)),
            sa.Column("index_version", sa.Integer()),
            sa.CheckConstraint("file_sha256 ~ '^[0-9a-f]{64}$'", name="ck_kb_ai_grant_sha256"),
            sa.CheckConstraint("provider ~ '^[a-z0-9][a-z0-9_-]{0,63}$'", name="ck_kb_ai_grant_provider"),
            sa.CheckConstraint("allow_embedding OR allow_generation", name="ck_kb_ai_grant_purpose"),
            sa.CheckConstraint("revoked_at IS NULL OR revoked_at >= reviewed_at", name="ck_kb_ai_grant_revocation"),
            sa.CheckConstraint("index_version IS NULL OR index_version > 0", name="ck_kb_ai_grant_index_version"),
            schema=schema,
        )


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup before removing AI authorization records")
