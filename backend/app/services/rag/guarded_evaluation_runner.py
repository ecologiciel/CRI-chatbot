"""Run explicit cases only while observed retrieval fingerprints remain stable.

This is an experimental building block; callers must keep the result private.
Snapshot checks detect differences at read boundaries, not transient changes
between checks or changes in provider behavior. They do not validate answers.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any


def _cases_fingerprint(cases: list[dict[str, Any]]) -> str:
    data = json.dumps(cases, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _validate_snapshot(snapshot: Any) -> dict[str, Any]:
    if not isinstance(snapshot, dict) or type(snapshot.get("schema_version")) is not int or snapshot["schema_version"] != 1:
        raise ValueError("Invalid retrieval snapshot")
    if type(snapshot.get("point_count")) is not int or snapshot["point_count"] < 1:
        raise ValueError("Invalid retrieval snapshot")
    for name in ("chunks_sha256", "points_sha256"):
        value = snapshot.get(name)
        if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
            raise ValueError("Invalid retrieval snapshot")
    keys = ["schema_version", "point_count", "chunks_sha256", "points_sha256"]
    for name in ("runtime_sha256", "implementation_sha256"):
        if name in snapshot:
            value = snapshot[name]
            if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
                raise ValueError("Invalid retrieval snapshot")
            keys.append(name)
    return {key: snapshot[key] for key in keys}


async def run_guarded_cases(
    cases: list[dict[str, Any]],
    capture: Callable[[], Awaitable[dict[str, Any]]],
    run_case: Callable[[dict[str, Any]], Awaitable[Any]],
) -> dict[str, Any]:
    """Stop on unstable capture, mutated case, cancellation or execution error."""
    if not isinstance(cases, list) or not cases or not all(isinstance(row, dict) for row in cases):
        raise ValueError("A nonempty case list is required")
    frozen = copy.deepcopy(cases)
    identifiers = [row.get("id") for row in frozen]
    if any(not isinstance(item, str) or not item.strip() for item in identifiers):
        raise ValueError("Every case requires an identifier")
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("Duplicate case identifiers")
    question_fingerprint = _cases_fingerprint(frozen)
    initial = _validate_snapshot(await capture())
    results = []
    for case in frozen:
        supplied = copy.deepcopy(case)
        case_fingerprint = _cases_fingerprint([supplied])
        result = await run_case(supplied)
        if _cases_fingerprint([supplied]) != case_fingerprint:
            raise ValueError("Evaluation case changed during execution")
        if _validate_snapshot(await capture()) != initial:
            raise ValueError("Retrieval inputs changed during evaluation")
        results.append({"id": case["id"], "result": result})
    return {"cases_sha256": question_fingerprint, "retrieval_snapshot": initial,
            "results": results,
            "notice": "Inputs matched at observation points; answers are not validated."}
