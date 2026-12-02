"""The review endpoint accepts only explicit, content-bound decisions."""

import pytest
from pydantic import ValidationError

from app.schemas.kb import KBDocumentAIReviewRequest


def payload():
    return {"confirmed": True, "file_sha256": "a" * 64, "provider": "gemini",
            "allow_embedding": True, "allow_generation": False}


def test_explicit_valid_review():
    assert KBDocumentAIReviewRequest(**payload()).confirmed is True


@pytest.mark.parametrize("override", [
    {"confirmed": False}, {"confirmed": 1}, {"confirmed": "true"},
    {"file_sha256": "a" * 63}, {"file_sha256": "A" * 64},
    {"provider": "other"}, {"allow_embedding": "true"},
    {"allow_embedding": False, "allow_generation": False},
    {"unknown": "field"},
])
def test_invalid_review_is_rejected(override):
    with pytest.raises(ValidationError):
        KBDocumentAIReviewRequest(**(payload() | override))
