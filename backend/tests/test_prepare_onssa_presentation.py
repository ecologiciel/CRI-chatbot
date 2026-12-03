from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.models import KBChunk, KBDocument
from app.services.tenant.presentation_reset import (
    TENANT_CLEANUP_MODELS,
    PresentationPlan,
    PresentationPreparationError,
    load_official_manifest,
)


def test_repository_onssa_manifest_contains_only_official_sources():
    root = Path(__file__).resolve().parents[2]

    sources = load_official_manifest(root / "docs" / "demos" / "onssa" / "manifest.json")

    assert len(sources) == 7
    assert {source.url.split("/")[2] for source in sources} <= {
        "onssa.gov.ma",
        "www.onssa.gov.ma",
        "eservice.onssa.gov.ma",
    }


def test_manifest_rejects_non_official_sources(tmp_path: Path):
    invalid = tmp_path / "manifest.json"
    invalid.write_text(
        json.dumps({"sources": [{"title": "A", "url": "https://example.invalid/a"}]}),
        encoding="utf-8",
    )

    with pytest.raises(PresentationPreparationError, match="non officielle"):
        load_official_manifest(invalid)


def test_reset_never_includes_knowledge_base_tables():
    assert KBDocument not in TENANT_CLEANUP_MODELS
    assert KBChunk not in TENANT_CLEANUP_MODELS


def test_subset_of_manifest_sources_is_safe_when_no_unexpected_document_exists():
    plan = PresentationPlan(
        tenant_id="tenant-id",
        slug="onssa",
        preserved_document_ids=("document-id",),
        unexpected_document_ids=(),
        missing_manifest_sources=("Future approved source",),
        tenant_row_counts={},
        public_row_counts={},
        active_admin_ids=(),
        digest="digest",
    )

    assert plan.safe_to_apply is True
