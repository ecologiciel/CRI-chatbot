from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.models import KBChunk, KBDocument
from app.models.enums import KBDocumentStatus
from app.services.tenant import presentation_reset
from app.services.tenant.presentation_reset import (
    TENANT_CLEANUP_MODELS,
    ManifestSource,
    PresentationPlan,
    PresentationPreparationError,
    _classify_documents,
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


def test_quarantine_only_withdraws_reviewed_documents_outside_manifest():
    source = ManifestSource("Official", "https://www.onssa.gov.ma/")
    official = SimpleNamespace(
        id=uuid.uuid4(), title=source.title, source_url=source.url, status=KBDocumentStatus.indexed
    )
    fixture = SimpleNamespace(
        id=uuid.uuid4(), title="Test fixture", source_url=source.url, status=KBDocumentStatus.indexed
    )
    documents = [official, fixture]
    assert _classify_documents(documents, (source,), ()) == (
        [str(official.id)], [str(fixture.id)], [], [],
    )
    assert _classify_documents(documents, (source,), (fixture.id,)) == (
        [str(official.id)], [], [str(fixture.id)], [],
    )
    with pytest.raises(PresentationPreparationError, match="hors manifeste"):
        _classify_documents(documents, (source,), (official.id,))
    fixture.status = KBDocumentStatus.rejected
    assert _classify_documents(documents, (source,), ()) == ([str(official.id)], [], [], [])


def test_missing_storage_refuses_apply_before_database_access(monkeypatch):
    plan = PresentationPlan(
        tenant_id=str(uuid.uuid4()),
        slug="onssa",
        preserved_document_ids=(str(uuid.uuid4()),),
        unexpected_document_ids=(),
        missing_manifest_sources=(),
        tenant_row_counts={},
        public_row_counts={},
        active_admin_ids=(),
        digest="digest",
    )
    db_factory = Mock(side_effect=AssertionError("write phase should not start"))
    bucket_exists = AsyncMock(return_value=False)
    monkeypatch.setattr(presentation_reset, "get_session_factory", db_factory)
    monkeypatch.setattr(presentation_reset, "get_redis", lambda: Mock(ping=AsyncMock(return_value=True)))
    monkeypatch.setattr(presentation_reset, "get_minio", lambda: Mock(bucket_exists=bucket_exists))
    monkeypatch.setattr(presentation_reset.AuthService, "hash_password", lambda _: "fixture-hash")

    with pytest.raises(PresentationPreparationError, match="bucket ONSSA"):
        asyncio.run(
            presentation_reset.apply_presentation_plan(
                plan,
                confirmation_digest=plan.digest,
                admin_email="demo@example.com",
                admin_full_name="Demo ONSSA",
                password="Fixture-Password-123",
            )
        )

    bucket_exists.assert_awaited_once_with("cri-onssa")
    db_factory.assert_not_called()
