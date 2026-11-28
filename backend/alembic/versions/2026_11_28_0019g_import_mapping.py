"""Snapshot import mappings; pre-existing requests require manual review.

Revision ID: 0019g_mapping
Revises: 0019f_import
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0019g_mapping"
down_revision = "0019f_import"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "dossier_import_requests", sa.Column("column_mapping_snapshot", JSONB()), schema="public"
    )


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup before removing import mapping snapshots")
