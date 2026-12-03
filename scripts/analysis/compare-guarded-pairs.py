"""Summarize single-question guarded pairs; do not expose questions or answers.

The caller is responsible for collecting independent single-case runs. This
utility verifies observed fingerprints, not run order or the absence of changes
between snapshot boundaries. It does not validate the substance of responses.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

_spec = importlib.util.spec_from_file_location("guarded_comparison", Path(__file__).with_name("compare-guarded-evaluations.py"))
_comparison = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_comparison)
MAX_PAIRS = 40


def compare_pairs(pairs: list[tuple[dict[str, Any], dict[str, Any]]]) -> dict[str, Any]:
    if not isinstance(pairs, list) or not 1 <= len(pairs) <= MAX_PAIRS:
        raise ValueError("Invalid number of pairs")
    references: dict[str, tuple[Any, ...]] = {}
    tenants: set[str] = set()
    cases: set[str] = set()
    case_hashes: set[str] = set()
    rows: dict[str, list[dict[str, Any]]] = {"baseline": [], "candidate": []}
    for pair in pairs:
        if not isinstance(pair, tuple) or len(pair) != 2:
            raise ValueError("Invalid pair")
        left, right = pair
        _comparison.compare(left, right)
        if len(left["results"]) != 1 or len(right["results"]) != 1:
            raise ValueError("Each run must contain exactly one result")
        case_id = left["results"][0]["id"]
        if case_id in cases or left["cases_sha256"] in case_hashes:
            raise ValueError("Duplicate case")
        cases.add(case_id)
        case_hashes.add(left["cases_sha256"])
        tenants.add(left["tenant"])
        for condition, run in (("baseline", left), ("candidate", right)):
            snapshot = run["retrieval_snapshot"]
            fingerprints = tuple(snapshot[name] for name in (
                "schema_version", "point_count", "chunks_sha256", "points_sha256",
                "runtime_sha256", "implementation_sha256",
            ))
            if condition in references and references[condition] != fingerprints:
                raise ValueError("Observed context changed between pairs")
            references[condition] = fingerprints
            rows[condition].append(run["results"][0])
    if len(tenants) != 1:
        raise ValueError("Tenant changed between pairs")
    return {
        "implementation_files_match": references["baseline"][-1] == references["candidate"][-1],
        "paired": _comparison._summary.compare_paired(rows["baseline"] + rows["candidate"], "baseline", "candidate"),
        "diagnostics": {condition: _comparison._diagnostics(values) for condition, values in rows.items()},
        "notice": ("Observed fingerprints only; execution order and transient changes are not proven. "
                   "No answer accuracy or source validation is inferred."),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pair", action="append", nargs=2, metavar=("BASELINE", "CANDIDATE"), required=True)
    args = parser.parse_args()
    try:
        if not 1 <= len(args.pair) <= MAX_PAIRS:
            raise ValueError("Invalid number of pairs")
        result = compare_pairs([(_comparison._read(Path(left)), _comparison._read(Path(right)))
                                for left, right in args.pair])
    except (OSError, UnicodeError, ValueError, TypeError, KeyError):
        print("Guarded pairs cannot be compared", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
