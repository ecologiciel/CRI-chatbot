"""Summaries must not leak content or mislabel unknown provider errors."""
import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).with_name("gemini_diagnostic_summary.py")


def test_aggregate_whitelist_and_sanitize():
    records = [
        {"event": "gemini_error", "provider_status": 429, "error_type": "ClientError", "latency_ms": 6400, "error": "private-provider-message", "trace_id": "private-trace", "tenant": "private-tenant"},
        {"event": "gemini_error", "provider_status": 503, "latency_ms": 201},
        {"event": "gemini_error", "error_type": "TimeoutError", "latency_ms": 15000},
        {"event": "gemini_error", "error_type": "ConnectError"},
        {"event": "gemini_error", "provider_status": True, "error": "429"},
        {"event": "gemini_generate", "latency_ms": 1000, "prompt": "private-question"},
        {"event": "gemini_empty", "latency_ms": 1001},
        {"event": "gemini_retry", "provider_status": 429},
        {"event": "ai_usage_tracking_failed", "operation": "embedding"},
        {"event": "unrelated", "text": "private-response"},
    ]
    content = "\n".join(map(json.dumps, records)) + "\nnot-json-private\n"
    result = subprocess.run([sys.executable, str(SCRIPT)], input=content, text=True, capture_output=True, check=True)
    assert "private" not in result.stdout + result.stderr
    summary = json.loads(result.stdout)
    assert summary["events"] == {"gemini_empty": 1, "gemini_error": 5, "gemini_generate": 1, "gemini_retry": 1}
    assert summary["terminal_error_categories"] == {"network_error": 1, "other_or_unknown": 1, "provider_429": 1, "provider_503": 1, "timeout": 1}
    assert summary["latency_ms_non_cumulative_buckets"] == {"gemini_empty:2000": 1, "gemini_error:10000": 1, "gemini_error:30000": 1, "gemini_error:500": 1, "gemini_generate:1000": 1}
    assert summary["unparsed_lines"] == 1


def test_invalid_latency_and_non_object_input_are_ignored():
    lines = ['null', '[]', '{"event":[]}', '{"event":"gemini_empty","latency_ms":-1}', '{"event":"gemini_error","latency_ms":true,"error_type":[]}']
    result = subprocess.run([sys.executable, str(SCRIPT)], input="\n".join(lines), text=True, capture_output=True, check=True)
    summary = json.loads(result.stdout)
    assert summary["events"] == {"gemini_empty": 1, "gemini_error": 1}
    assert summary["latency_ms_non_cumulative_buckets"] == {}
    assert summary["terminal_error_categories"] == {"other_or_unknown": 1}
