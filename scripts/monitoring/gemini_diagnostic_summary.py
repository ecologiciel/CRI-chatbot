#!/usr/bin/env python3
"""Aggregate selected Gemini log events from stdin without copying log content.

This is a diagnostic summary of the supplied lines, not an availability or
accuracy measurement. The caller is responsible for the collection window.
"""
from __future__ import annotations

import json
import math
import sys
from collections import Counter

EVENTS = frozenset({
    "gemini_generate", "gemini_error", "gemini_empty", "gemini_incomplete",
    "gemini_retry", "gemini_fallback", "gemini_return_to_primary",
    "ai_usage_tracking_failed",
})
NETWORK_TYPES = frozenset({"ConnectError", "ConnectTimeout", "ReadTimeout", "WriteTimeout", "ReadError", "RemoteProtocolError", "ConnectionError"})
LATENCY_LIMITS_MS = (500, 1000, 2000, 5000, 10000, 30000)


def summarize(lines):
    events = Counter()
    errors = Counter()
    latency = Counter()
    parse_failures = 0
    for line in lines:
        try:
            value = json.loads(line)
        except (TypeError, ValueError):
            parse_failures += 1
            continue
        if not isinstance(value, dict):
            continue
        event = value.get("event")
        if not isinstance(event, str) or event not in EVENTS:
            continue
        if event == "ai_usage_tracking_failed" and value.get("operation") != "generation":
            continue
        events[event] += 1
        if event == "gemini_error":
            status = value.get("provider_status")
            error_type = value.get("error_type")
            if type(status) is int and status == 429:
                category = "provider_429"
            elif type(status) is int and status == 503:
                category = "provider_503"
            elif error_type == "TimeoutError":
                category = "timeout"
            elif isinstance(error_type, str) and error_type in NETWORK_TYPES:
                category = "network_error"
            else:
                category = "other_or_unknown"
            errors[category] += 1
        duration = value.get("latency_ms")
        if event in {"gemini_generate", "gemini_error", "gemini_empty"} and type(duration) in (int, float) and 0 <= duration <= 3_600_000 and math.isfinite(duration):
            upper = next((str(limit) for limit in LATENCY_LIMITS_MS if duration <= limit), "over_30000")
            latency[f"{event}:{upper}"] += 1
    return {
        "schema_version": 1,
        "events": dict(sorted(events.items())),
        "terminal_error_categories": dict(sorted(errors.items())),
        "latency_ms_non_cumulative_buckets": dict(sorted(latency.items())),
        "unparsed_lines": parse_failures,
    }


if __name__ == "__main__":
    json.dump(summarize(sys.stdin), sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
