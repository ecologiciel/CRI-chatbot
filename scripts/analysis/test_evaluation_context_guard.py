"""Check that unlike or incomplete contexts cannot pass silently."""

import importlib.util
import json
from pathlib import Path

import pytest

path = Path(__file__).with_name("check-evaluation-context.py")
spec = importlib.util.spec_from_file_location("evaluation_context_guard", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


@pytest.fixture
def context():
    return {
        "schema_version": 1,
        "questions_sha256": "1" * 64,
        "corpus_sha256": "2" * 64,
        "retrieval_config_sha256": "3" * 64,
        "tenant": "synthetic-institution",
        "channel": "web",
        "generation_model": "model-a",
        "embedding_model": "embedding-a",
    }


def test_matching_context_is_only_declared_match(context):
    result = module.compare_contexts(context, dict(context))
    assert result["declared_contexts_match"] is True
    assert "not verified" in result["notice"]
    assert "synthetic-institution" not in json.dumps(result)


@pytest.mark.parametrize("field", module.FIELDS)
def test_missing_required_context_prevents_match(context, field):
    candidate = dict(context)
    del candidate[field]
    result = module.compare_contexts(context, candidate)
    assert result["declared_contexts_match"] is False
    assert result["missing_fields"] == [field]


@pytest.mark.parametrize("field", module.HASH_FIELDS + module.TEXT_FIELDS)
def test_different_declared_context_prevents_match(context, field):
    candidate = dict(context)
    candidate[field] = "9" * 64 if field in module.HASH_FIELDS else "different"
    result = module.compare_contexts(context, candidate)
    assert result["declared_contexts_match"] is False
    assert result["different_fields"] == [field]
    assert "different" not in json.dumps(result).replace("different_fields", "")


@pytest.mark.parametrize("value", [True, 1.0, "1", 2, [], {}])
def test_invalid_schema_version_rejected(context, value):
    candidate = dict(context, schema_version=value)
    assert module.compare_contexts(context, candidate)["invalid_fields"] == ["schema_version"]


@pytest.mark.parametrize("value", ["not-a-hash", "A" * 64, 1, [], {}])
def test_invalid_hash_rejected(context, value):
    candidate = dict(context, corpus_sha256=value)
    assert module.compare_contexts(context, candidate)["invalid_fields"] == ["corpus_sha256"]


def test_duplicate_json_keys_rejected(tmp_path):
    path = tmp_path / "invalid.json"
    path.write_text('{"tenant":"a", "tenant":"b"}', encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate"):
        module._read(path)
