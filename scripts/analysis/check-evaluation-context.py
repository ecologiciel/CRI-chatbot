"""Compare declared evaluation contexts without printing their contents.

Matching metadata is a prerequisite for comparison, not proof that a run used
the declared inputs. Keep manifests and their underlying datasets protected.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

HASH_FIELDS = ("questions_sha256", "corpus_sha256", "retrieval_config_sha256")
TEXT_FIELDS = ("tenant", "channel", "generation_model", "embedding_model")
FIELDS = ("schema_version", *HASH_FIELDS, *TEXT_FIELDS)


def compare_contexts(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    """Return names and counts only; never echo input values."""
    missing, invalid, different = [], [], []
    for name in FIELDS:
        values = (left.get(name), right.get(name))
        if any(value is None or value == "" for value in values):
            missing.append(name)
            continue
        if name == "schema_version":
            valid = all(type(value) is int and value == 1 for value in values)
        elif name in HASH_FIELDS:
            valid = all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in values)
        else:
            valid = all(isinstance(value, str) and value.strip() == value and value for value in values)
        if not valid:
            invalid.append(name)
        elif values[0] != values[1]:
            different.append(name)
    return {
        "declared_contexts_match": not (missing or invalid or different),
        "missing_fields": missing,
        "invalid_fields": invalid,
        "different_fields": different,
        "notice": "Declared metadata only; execution, model behavior and answer accuracy are not verified.",
    }


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _read(path: Path) -> dict[str, Any]:
    result = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_no_duplicate_keys)
    if not isinstance(result, dict):
        raise ValueError("Expected a JSON object")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    try:
        result = compare_contexts(_read(args.baseline), _read(args.candidate))
    except (OSError, ValueError):
        print("Unable to read valid evaluation context manifests", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["declared_contexts_match"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
