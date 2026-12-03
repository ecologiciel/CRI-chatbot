"""Public-check control flow tested without contacting any service."""

import datetime as dt
import importlib.util
import json
import sys
import urllib.error
from pathlib import Path

import pytest

path = Path(__file__).with_name("onssa-public-single-check.py")
spec = importlib.util.spec_from_file_location("single_check", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_dry_run_never_calls_network(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["check"])
    monkeypatch.setattr(module, "post", lambda *args: pytest.fail("network invoked"))
    assert module.main() == 0
    assert "no session" in capsys.readouterr().out


def test_time_gate_runs_before_reserving_output_or_network(monkeypatch, tmp_path):
    target = tmp_path / "result.json"
    monkeypatch.setattr(module, "EARLIEST", dt.datetime.max.replace(tzinfo=dt.UTC))
    monkeypatch.setattr(sys, "argv", ["check", "--execute", "--output", str(target)])
    monkeypatch.setattr(module, "post", lambda *args: pytest.fail("network invoked"))
    assert module.main() == 2 and not target.exists()


def test_success_records_one_synthetic_message_without_cookie(monkeypatch, tmp_path, capsys):
    target = tmp_path / "result.json"
    calls = []

    def fake_post(_opener, endpoint, data):
        calls.append((endpoint, data))
        return {"tenant_slug": "onssa"} if endpoint == "session" else {"answer": "fixture", "sources": []}

    monkeypatch.setattr(module, "EARLIEST", dt.datetime.min.replace(tzinfo=dt.UTC))
    monkeypatch.setattr(module, "post", fake_post)
    monkeypatch.setattr(sys, "argv", ["check", "--execute", "--output", str(target)])
    assert module.main() == 0
    assert [item[0] for item in calls] == ["session", "messages"]
    assert "fixture" not in capsys.readouterr().out
    result = json.loads(target.read_text(encoding="utf-8"))
    assert result["id"] == "fr04" and result["response"]["answer"] == "fixture"
    assert "cookie" not in result


def test_existing_output_refuses_network(monkeypatch, tmp_path):
    target = tmp_path / "result.json"
    target.write_text("keep")
    monkeypatch.setattr(module, "EARLIEST", dt.datetime.min.replace(tzinfo=dt.UTC))
    monkeypatch.setattr(module, "post", lambda *args: pytest.fail("network invoked"))
    monkeypatch.setattr(sys, "argv", ["check", "--execute", "--output", str(target)])
    assert module.main() == 2 and target.read_text() == "keep"


def test_failure_does_not_retry_or_print_provider_body(monkeypatch, tmp_path, capsys):
    target = tmp_path / "result.json"
    calls = []

    def failed(*args):
        calls.append(1)
        raise urllib.error.HTTPError("https://fixture.invalid", 429, "private fixture", {}, None)

    monkeypatch.setattr(module, "EARLIEST", dt.datetime.min.replace(tzinfo=dt.UTC))
    monkeypatch.setattr(module, "post", failed)
    monkeypatch.setattr(sys, "argv", ["check", "--execute", "--output", str(target)])
    assert module.main() == 1 and len(calls) == 1
    assert "private fixture" not in capsys.readouterr().err
