"""Bounded public trial behavior with synthetic requests only."""

import importlib.util
import io
import json
import urllib.error
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("priority_check", Path(__file__).with_name("onssa-public-priority-check.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_stop_after_first_failure_and_record_remaining_unattempted(monkeypatch):
    calls = []

    def fake(_opener, endpoint, body):
        calls.append(endpoint)
        if endpoint == "session":
            return {"tenant_slug": "onssa"}
        raise urllib.error.HTTPError("https://fixture.invalid", 429, "private provider detail", {}, None)

    monkeypatch.setattr(module.single, "post", fake)
    output = io.StringIO()
    module.run([{"id": "v05", "question": "fixture", "language": "fr"},
                {"id": "v12", "question": "fixture", "language": "fr"}], output)
    rows = [json.loads(line) for line in output.getvalue().splitlines()]
    assert calls == ["session", "messages"]
    assert [r["status"] for r in rows] == ["started", "technical_failure", "not_attempted"]
    assert rows[1]["http_status"] == 429 and "private" not in output.getvalue()


def test_success_uses_separate_sessions_and_preserves_responses(monkeypatch):
    openers = []

    def fake(opener, endpoint, body):
        if endpoint == "session":
            openers.append(opener)
            return {"tenant_slug": "onssa"}
        return {"answer": "synthetic", "sources": []}

    monkeypatch.setattr(module.single, "post", fake)
    output = io.StringIO()
    module.run([{"id": "a", "question": "one", "language": "fr"},
                {"id": "b", "question": "two", "language": "fr"}], output)
    rows = [json.loads(line) for line in output.getvalue().splitlines()]
    assert [r["status"] for r in rows] == ["started", "response_received", "started", "response_received"]
    assert len(openers) == 2 and openers[0] is not openers[1]


def test_select_rejects_duplicates(tmp_path):
    path = tmp_path / "cases.json"
    path.write_text(json.dumps({"cases": [{"id": "v05", "question": "a"}, {"id": "v05", "question": "b"}]}))
    with pytest.raises(ValueError):
        module.select(path)


def test_selection_is_bounded_and_unique(tmp_path):
    path = tmp_path / "cases.json"
    path.write_text(json.dumps({"cases": [{"id": "fr01", "question": "fixture"}]}))
    assert module.select(path, ("fr01",))[0]["id"] == "fr01"
    with pytest.raises(ValueError):
        module.select(path, ("fr01", "fr01"))
    with pytest.raises(ValueError):
        module.select(path, ("unapproved",))
