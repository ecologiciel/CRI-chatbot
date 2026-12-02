"""Summarize experimental response trials without exposing answers or errors."""

from __future__ import annotations

import argparse
import collections
import json
import math
import statistics
from pathlib import Path
from typing import Any


def _duration(value: Any) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("Invalid duration")
    return float(value)


def _status(row: dict[str, Any]) -> tuple[str, str | None]:
    if row.get("not_attempted") is True or row.get("skipped_reason"):
        return "not_attempted", None
    if row.get("exception"):
        return "technical_error", "exception"
    error = row.get("error")
    if error:
        component = str(error).split(":", 1)[0]
        if component not in {"intent_detector", "faq_agent"}:
            component = "other"
        return "technical_error", component
    answer = row.get("response", row.get("answer"))
    if "error" not in row or not isinstance(answer, str) or not answer.strip():
        return "outcome_unknown", None
    return "no_error_reported", None


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    groups: dict[str, dict[str, Any]] = {}
    seen: set[tuple[str, str]] = set()
    for row in rows:
        condition, case_id = row.get("condition"), row.get("id")
        if (
            not isinstance(condition, str)
            or not condition
            or not isinstance(case_id, str)
            or not case_id
        ):
            raise ValueError("Missing condition or case ID")
        if (condition, case_id) in seen:
            raise ValueError("Duplicate case within condition")
        seen.add((condition, case_id))
        status, component = _status(row)
        group = groups.setdefault(
            condition,
            {
                "cases": 0,
                "outcomes": collections.Counter(),
                "error_components": collections.Counter(),
                "durations": collections.defaultdict(list),
                "missing_durations": collections.Counter(),
            },
        )
        group["cases"] += 1
        group["outcomes"][status] += 1
        if component:
            group["error_components"][component] += 1
        duration = _duration(row.get("seconds"))
        if duration is None:
            group["missing_durations"][status] += 1
        else:
            group["durations"][status].append(duration)
    result = {}
    for condition, group in groups.items():
        timings = {}
        for status, values in group["durations"].items():
            ordered = sorted(values)
            timings[status] = {
                "count": len(ordered),
                "median_seconds": round(statistics.median(ordered), 3),
                "p95_seconds": round(ordered[math.ceil(len(ordered) * 0.95) - 1], 3),
            }
        result[condition] = {
            "cases": group["cases"],
            "outcomes": dict(group["outcomes"]),
            "error_components": dict(group["error_components"]),
            "duration_samples": timings,
            "missing_durations": dict(group["missing_durations"]),
        }
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path, help="JSON array of one experimental run")
    args = parser.parse_args()
    rows = json.loads(args.results.read_text(encoding="utf-8-sig"))
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("Expected a JSON array of result objects")
    print(json.dumps(summarize(rows), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
