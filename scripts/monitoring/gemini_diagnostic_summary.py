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


def _failure_category(value, type_field):
    status = value.get("provider_status")
    error_type = value.get(type_field)
    if type(status) is int and status == 429 or error_type == "ResourceExhausted":
        return "provider_429"
    if type(status) is int and status == 503 or error_type == "ServiceUnavailable":
        return "provider_503"
    if error_type in ("TimeoutError", "DeadlineExceeded"):
        return "timeout"
    if isinstance(error_type, str) and error_type in NETWORK_TYPES:
        return "network_error"
    return "other_or_unknown"


def summarize(lines):
    events = Counter()
    errors = Counter()
    fallback_reasons = Counter()
    daily_quota_fallbacks = 0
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
            errors[_failure_category(value, "error_type")] += 1
        elif event == "gemini_fallback":
            category = _failure_category(value, "cause")
            fallback_reasons[category] += 1
            if category == "provider_429" and value.get("quota_scope") == "daily_requests":
                daily_quota_fallbacks += 1
        duration = value.get("latency_ms")
        if event in {"gemini_generate", "gemini_error", "gemini_empty", "gemini_fallback"} and type(duration) in (int, float) and 0 <= duration <= 3_600_000 and math.isfinite(duration):
            upper = next((str(limit) for limit in LATENCY_LIMITS_MS if duration <= limit), "over_30000")
            latency[f"{event}:{upper}"] += 1
    return {
        "schema_version": 2,
        "events": dict(sorted(events.items())),
        "terminal_error_categories": dict(sorted(errors.items())),
        "fallback_trigger_categories": dict(sorted(fallback_reasons.items())),
        "daily_request_quota_fallbacks": daily_quota_fallbacks,
        "latency_ms_non_cumulative_buckets": dict(sorted(latency.items())),
        "unparsed_lines": parse_failures,
    }


if __name__ == "__main__":
    json.dump(summarize(sys.stdin), sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
