#!/usr/bin/env python3
"""Check local snapshot timer and freshness without printing journal content."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime

MAX_AGE_SECONDS = 180
MAX_FUTURE_SKEW_SECONDS = 10


def evaluate(lines, now):
    latest = None
    for line in lines:
        try:
            value = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict) and value.get("event") in ("gemini_snapshot", "gemini_snapshot_failed"):
            latest = value
    if latest is None:
        return "no_snapshot"
    if latest["event"] == "gemini_snapshot_failed":
        return "collection_failed"
    summary = latest.get("summary")
    if type(latest.get("snapshot_version")) is not int or latest["snapshot_version"] != 1 or not isinstance(summary, dict) or not isinstance(summary.get("events"), dict):
        return "invalid_snapshot"
    try:
        end = datetime.fromisoformat(latest["window_end_utc"].replace("Z", "+00:00"))
        if end.utcoffset() is None:
            return "invalid_snapshot"
        age = (now - end).total_seconds()
    except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
        return "invalid_snapshot"
    if age < -MAX_FUTURE_SKEW_SECONDS:
        return "future_snapshot"
    if age > MAX_AGE_SECONDS:
        return "stale_snapshot"
    return "fresh_snapshot"


def check():
    for verb in ("is-enabled", "is-active"):
        subprocess.run(["systemctl", verb, "--quiet", "chatbot-gemini-snapshot.timer"],
                       capture_output=True, timeout=10, check=True)
    result = subprocess.run(
        ["journalctl", "-u", "chatbot-gemini-snapshot.service", "--since", "10 minutes ago",
         "-n", "100", "-o", "cat", "--no-pager"],
        capture_output=True, text=True, errors="replace", timeout=15, check=True,
    )
    return evaluate(result.stdout.splitlines(), datetime.now(UTC))


def main():
    try:
        status = check()
    except Exception:
        status = "health_check_failed"
    print(json.dumps({"event": "gemini_snapshot_health", "status": status}))
    return 0 if status == "fresh_snapshot" else 1


if __name__ == "__main__":
    sys.exit(main())
