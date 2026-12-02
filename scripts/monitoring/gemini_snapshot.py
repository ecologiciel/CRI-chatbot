#!/usr/bin/env python3
"""Emit one sanitized, overlapping observation of the current API logs."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta

from gemini_diagnostic_summary import summarize

CONTAINER = "chatbot-demo-backend-1"
WINDOW_SECONDS = 90
TAIL_LIMIT = 20000


def _inspect():
    result = subprocess.run(
        ["docker", "inspect", "-f", "{{.Id}} {{.State.Running}} {{.State.StartedAt}}", CONTAINER],
        capture_output=True, text=True, timeout=10, check=True,
    )
    parts = result.stdout.strip().split()
    if len(parts) != 3 or not re.fullmatch(r"[0-9a-f]{64}", parts[0]) or parts[1] != "true":
        raise ValueError("API container unavailable")
    started = datetime.fromisoformat(parts[2].replace("Z", "+00:00"))
    if started.utcoffset() is None:
        raise ValueError("Missing start timezone")
    return parts[0], started


def snapshot(now=None):
    end = now or datetime.now(UTC)
    if end.utcoffset() is None:
        raise ValueError("Missing snapshot timezone")
    start = end - timedelta(seconds=WINDOW_SECONDS)
    before, started = _inspect()
    result = subprocess.run(
        ["docker", "logs", "--since", start.isoformat(), "--until", end.isoformat(),
         "--tail", str(TAIL_LIMIT), CONTAINER],
        capture_output=True, text=True, errors="replace", timeout=20, check=True,
    )
    after, _ = _inspect()
    lines = result.stdout.splitlines() + result.stderr.splitlines()
    return {
        "snapshot_version": 1,
        "window_start_utc": start.astimezone(UTC).isoformat(),
        "window_end_utc": end.astimezone(UTC).isoformat(),
        "coverage": "unverified",
        "container_started_in_window": started > start,
        "container_changed_during_collection": before != after,
        "tail_limit_may_have_been_reached": len(lines) >= TAIL_LIMIT,
        "summary": summarize(lines),
    }


def main():
    try:
        result = snapshot()
    except Exception:
        # Docker errors can contain environment-specific or sensitive data.
        print('{"event":"gemini_snapshot_failed"}')
        return 1
    print(json.dumps({"event": "gemini_snapshot", **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
