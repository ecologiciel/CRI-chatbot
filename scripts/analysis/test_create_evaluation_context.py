"""Exercise exact-input fingerprints without contacting the provider."""

import importlib.util
import json
from pathlib import Path

import pytest

path = Path(__file__).with_name("create-evaluation-context.py")
spec = importlib.util.spec_from_file_location("create_evaluation_context", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


@pytest.fixture
def inputs(tmp_path):
    paths = {}
    for name in ("questions", "corpus", "retrieval"):
        path = tmp_path / name
        path.write_text(f"synthetic {name}", encoding="utf-8")
        paths[name] = path
    return paths


def context(paths):
    return module.build_context(**paths, tenant="onssa-test", channel="web",
                                generation_model="model", embedding_model="embed")


def test_fingerprints_exact_inputs_and_does_not_store_contents(inputs):
    before = context(inputs)
    assert before == context(inputs)
    assert "synthetic" not in json.dumps(before)
    inputs["corpus"].write_text("changed", encoding="utf-8")
    after = context(inputs)
    assert before["corpus_sha256"] != after["corpus_sha256"]
    assert before["questions_sha256"] == after["questions_sha256"]
    assert before["retrieval_config_sha256"] == after["retrieval_config_sha256"]


def test_rejects_empty_inputs(inputs):
    inputs["questions"].write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        context(inputs)


def test_rejects_oversize_inputs(inputs, monkeypatch):
    monkeypatch.setattr(module, "MAX_INPUT_BYTES", 5)
    with pytest.raises(ValueError, match="too large"):
        context(inputs)


def test_existing_output_never_overwritten(inputs, tmp_path):
    target = tmp_path / "manifest.json"
    target.write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError):
        module.write_exclusive(target, context(inputs))
    assert target.read_text(encoding="utf-8") == "keep"


def test_new_output_round_trips(inputs, tmp_path):
    target = tmp_path / "manifest.json"
    expected = context(inputs)
    module.write_exclusive(target, expected)
    assert json.loads(target.read_text(encoding="utf-8")) == expected
