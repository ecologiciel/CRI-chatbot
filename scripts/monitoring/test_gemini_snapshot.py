import importlib.util
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("gemini_snapshot", HERE / "gemini_snapshot.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_snapshot_marks_restart_and_keeps_only_aggregate():
    now = datetime(2026, 12, 1, 12, tzinfo=UTC)
    started = now - timedelta(seconds=30)
    secret = "private-prompt-or-error"
    logs = subprocess.CompletedProcess([], 0, json.dumps({"event": "gemini_error", "provider_status": 429, "error": secret}) + "\n", "")
    with patch.object(module, "_inspect", side_effect=[("a" * 64, started), ("b" * 64, started)]), patch.object(module.subprocess, "run", return_value=logs) as run:
        result = module.snapshot(now)
    assert result["coverage"] == "unverified"
    assert result["container_started_in_window"] is True
    assert result["container_changed_during_collection"] is True
    assert result["tail_limit_may_have_been_reached"] is False
    assert result["summary"]["terminal_error_categories"] == {"provider_429": 1}
    assert secret not in json.dumps(result)
    assert run.call_args.args[0][0:2] == ["docker", "logs"]
    assert result["window_end_utc"] == now.isoformat()


def test_snapshot_limit_and_no_restart():
    now = datetime(2026, 12, 1, 12, tzinfo=UTC)
    with patch.object(module, "_inspect", return_value=("a" * 64, now - timedelta(days=1))), patch.object(module.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "{}\n" * module.TAIL_LIMIT, "")):
        result = module.snapshot(now)
    assert result["tail_limit_may_have_been_reached"] is True
    assert result["container_started_in_window"] is False
    assert result["container_changed_during_collection"] is False


def test_failure_does_not_print_exception_or_raw_logs(capsys):
    with patch.object(module, "snapshot", side_effect=RuntimeError("private-token")):
        assert module.main() == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"event": "gemini_snapshot_failed"}
    assert "private-token" not in captured.out + captured.err
