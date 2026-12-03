"""Compare guarded runs after checking recorded inputs; emit counts only."""

from __future__ import annotations

import argparse
import collections
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

_path = Path(__file__).with_name("summarize-response-evaluation.py")
_spec = importlib.util.spec_from_file_location("response_evaluation_summary", _path)
_summary = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_summary)
HASH = re.compile(r"[0-9a-f]{64}")
EVENTS = frozenset({"gemini_generate", "gemini_retry", "gemini_fallback", "gemini_error",
                    "gemini_empty", "gemini_incomplete", "gemini_return_to_primary",
                    "embeddings_generated", "embedding_retry", "embedding_error",
                    "ai_usage_tracking_failed", "node_error", "retrieval_complete",
                    "generation_claim_scope_abstention", "generation_masked_amount_abstention",
                    "generation_unsupported_free_abstention",
                    "generation_language_repair_started", "generation_language_repair_failed",
                    "generation_language_repair_succeeded", "generation_language_abstention"})
STATUSES = frozenset({"400", "401", "403", "404", "408", "429", "500", "502", "503", "504"})


def _diagnostics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    events: collections.Counter[str] = collections.Counter()
    statuses: collections.Counter[str] = collections.Counter()
    with_telemetry = missing_telemetry = skipped = 0
    for row in rows:
        if row.get("not_attempted") is True:
            skipped += 1
            continue
        data = row.get("telemetry")
        if data is None:
            missing_telemetry += 1
            continue
        if not isinstance(data, dict):
            raise ValueError("Invalid telemetry")
        with_telemetry += 1
        for name, accepted, target in (("events", EVENTS, events), ("provider_statuses", STATUSES, statuses)):
            values = data.get(name)
            if not isinstance(values, dict):
                raise ValueError("Incomplete telemetry")
            for key, count in values.items():
                if key not in accepted or type(count) is not int or not 0 <= count <= 1_000_000:
                    raise ValueError("Invalid telemetry counter")
                target[key] += count
    return {"attempts_with_telemetry": with_telemetry, "attempts_without_telemetry": missing_telemetry,
            "not_attempted": skipped, "event_counts": dict(events), "provider_status_events": dict(statuses),
            "notice": "Events can overlap and do not count distinct calls; missing events do not prove absence of errors."}


def compare(baseline: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    if baseline.get("condition") != "baseline" or candidate.get("condition") != "candidate":
        raise ValueError("Invalid conditions")
    if not isinstance(baseline.get("tenant"), str) or not baseline["tenant"] or baseline["tenant"] != candidate.get("tenant"):
        raise ValueError("Incompatible tenant")
    for field in ("cases_sha256",):
        left, right = baseline.get(field), candidate.get(field)
        if not isinstance(left, str) or not HASH.fullmatch(left) or left != right:
            raise ValueError("Incompatible cases")
    a, b = baseline.get("retrieval_snapshot"), candidate.get("retrieval_snapshot")
    if not isinstance(a, dict) or not isinstance(b, dict):
        raise ValueError("Missing retrieval snapshot")
    if (type(a.get("schema_version")) is not int or a["schema_version"] != 1
            or type(b.get("schema_version")) is not int or b["schema_version"] != 1
            or type(a.get("point_count")) is not int or a["point_count"] < 1
            or a["point_count"] != b.get("point_count") or type(b.get("point_count")) is not int):
        raise ValueError("Invalid or different snapshots")
    for name in ("chunks_sha256", "points_sha256", "runtime_sha256", "implementation_sha256"):
        if any(not isinstance(item.get(name), str) or not HASH.fullmatch(item[name]) for item in (a, b)):
            raise ValueError("Incomplete snapshot")
        if name != "implementation_sha256" and a[name] != b[name]:
            raise ValueError("Different observed inputs")
    left, right = baseline.get("results"), candidate.get("results")
    if not isinstance(left, list) or not isinstance(right, list) or not 1 <= len(left) <= 10 or not 1 <= len(right) <= 10:
        raise ValueError("Missing results")
    if any(not isinstance(row, dict) or row.get("condition") != "baseline" for row in left):
        raise ValueError("Invalid baseline results")
    if any(not isinstance(row, dict) or row.get("condition") != "candidate" for row in right):
        raise ValueError("Invalid candidate results")
    paired = _summary.compare_paired(left + right, "baseline", "candidate")
    if paired["unique_cases"] != paired["present_in_both"]:
        raise ValueError("Different result case sets")
    return {"implementation_files_match": a["implementation_sha256"] == b["implementation_sha256"],
            "paired": paired, "diagnostics": {"baseline": _diagnostics(left), "candidate": _diagnostics(right)},
            "notice": "Observed inputs only; source hashes do not prove loaded code, model behavior or answer accuracy."}


def _read(path: Path) -> dict[str, Any]:
    def no_duplicates(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result

    with path.open("rb") as stream:
        raw = stream.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("Result too large")
    result = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=no_duplicates)
    if not isinstance(result, dict):
        raise ValueError("Invalid results")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    try:
        baseline = _read(args.baseline)
        candidate = _read(args.candidate)
        report = compare(baseline, candidate)
    except (OSError, UnicodeError, ValueError, TypeError, KeyError):
        print("Guarded results cannot be compared", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
