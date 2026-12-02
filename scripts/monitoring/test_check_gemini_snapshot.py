import importlib.util
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("check_gemini_snapshot", Path(__file__).with_name("check_gemini_snapshot.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
NOW = datetime(2026, 12, 2, 12, tzinfo=UTC)


def record(end):
    return json.dumps({"event": "gemini_snapshot", "snapshot_version": 1,
                       "window_end_utc": end.isoformat(), "summary": {"events": {}}})


def test_fresh_stale_future_and_absent():
    assert module.evaluate([record(NOW - timedelta(seconds=90))], NOW) == "fresh_snapshot"
    assert module.evaluate([record(NOW - timedelta(seconds=181))], NOW) == "stale_snapshot"
    assert module.evaluate([record(NOW + timedelta(seconds=11))], NOW) == "future_snapshot"
    assert module.evaluate(["private arbitrary line"], NOW) == "no_snapshot"


def test_latest_failure_and_later_recovery():
    failure = '{"event":"gemini_snapshot_failed"}'
    assert module.evaluate([record(NOW), failure], NOW) == "collection_failed"
    assert module.evaluate([failure, record(NOW)], NOW) == "fresh_snapshot"
    assert module.evaluate([record(NOW), '{"event":"gemini_snapshot"}'], NOW) == "invalid_snapshot"


def test_error_output_cannot_leak_exception(capsys):
    with patch.object(module, "check", side_effect=RuntimeError("private-secret")):
        assert module.main() == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"event": "gemini_snapshot_health", "status": "health_check_failed"}
    assert "private-secret" not in captured.out + captured.err


def test_disabled_timer_fails_without_reading_journal():
    with patch.object(module.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "systemctl", stderr="private-secret")) as run:
        try:
            module.check()
            assert False, "disabled timer must fail"
        except subprocess.CalledProcessError:
            pass
    assert run.call_count == 1


def test_success_output_is_aggregate_only(capsys):
    with patch.object(module, "check", return_value="fresh_snapshot"):
        assert module.main() == 0
    assert json.loads(capsys.readouterr().out) == {"event": "gemini_snapshot_health", "status": "fresh_snapshot"}
