"""Bootstrap does not infer authorizations or duplicate active jobs."""

import pytest

from app.scripts.import_onssa_demo import _existing_document_action


@pytest.mark.parametrize("status,review,expected", [
    ("indexed", "missing", "review"),
    ("error", "revoked", "review"),
    ("error", "recorded", "reindex"),
    ("pending_validation", "recorded", "validate"),
    ("pending", "recorded", "skip"),
    ("indexing", "recorded", "skip"),
    ("indexed", "recorded", "skip"),
    ("rejected", "recorded", "review"),
    ("expired", "recorded", "review"),
])
def test_existing_document_action(status, review, expected):
    assert _existing_document_action({"status": status}, {
        "state": review, "provider": "gemini", "allow_embedding": True, "allow_generation": True,
    }) == expected


@pytest.mark.parametrize("changes", [
    {"allow_embedding": False}, {"allow_generation": False},
    {"provider": "other"}, {"allow_embedding": "true"},
    {"allow_generation": None},
])
def test_partial_or_unverified_authorization_never_queues(changes):
    review = {"state": "recorded", "provider": "gemini", "allow_embedding": True, "allow_generation": True}
    review.update(changes)
    assert _existing_document_action({"status": "error"}, review) == "review"


def test_legacy_review_response_fails_closed():
    assert _existing_document_action({"status": "error"}, {"state": "recorded"}) == "review"
