"""Unit tests only: persistence and boundary enforcement require integration tests."""

import hashlib
import uuid
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from app.services.rag.ai_authorization import DocumentAIGrant


@pytest.fixture
def grant():
    return DocumentAIGrant(
        tenant_id=uuid.uuid4(), document_id=uuid.uuid4(), reviewed_by=uuid.uuid4(),
        reviewed_at=datetime.now(UTC), file_sha256=hashlib.sha256(b"reviewed").hexdigest(),
        provider="gemini", purposes=frozenset({"embedding", "generation"}),
    )


def check(grant, **overrides):
    args = dict(tenant_id=grant.tenant_id, document_id=grant.document_id,
                provider="gemini", purpose="embedding", file_bytes=b"reviewed")
    args.update(overrides)
    return grant.permits(**args)


def test_grant_allows_exact_content_for_both_purposes(grant):
    assert check(grant)
    assert check(grant, purpose="generation")


@pytest.mark.parametrize("change", [
    {"file_bytes": b"reviewed "},
    {"file_bytes": b""},
    {"file_bytes": None},
    {"tenant_id": uuid.uuid4()},
    {"document_id": uuid.uuid4()},
    {"provider": "other"},
    {"purpose": "training"},
])
def test_grant_fails_closed_when_binding_changes(grant, change):
    assert not check(grant, **change)


def test_revoked_grant_cannot_be_used(grant):
    assert not check(replace(grant, revoked_at=datetime.now(UTC)))


def test_one_purpose_does_not_grant_another(grant):
    embedding_only = replace(grant, purposes=frozenset({"embedding"}))
    assert check(embedding_only)
    assert not check(embedding_only, purpose="generation")


@pytest.mark.parametrize("change", [
    {"file_sha256": "A" * 64},
    {"file_sha256": "bad"},
    {"reviewed_at": datetime(2026, 1, 1)},
    {"revoked_at": datetime(2026, 1, 1)},
    {"tenant_id": "not-a-uuid"},
    {"provider": "Gemini"},
    {"provider": ""},
    {"purposes": frozenset()},
    {"purposes": frozenset({"training"})},
    {"purposes": {"embedding"}},
])
def test_malformed_grant_is_rejected(grant, change):
    with pytest.raises(ValueError):
        replace(grant, **change)
