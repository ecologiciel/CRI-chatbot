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
    assert _existing_document_action({"status": status}, {"state": review}) == expected
