"""Count review-grid states without exposing questions or answers.

The results count filled cells, not the correctness of any human decision.
The source CSV is opened read-only and never modified.
"""

from __future__ import annotations

import argparse
import collections
import csv
import json
import sys
from pathlib import Path
from typing import Any

REQUIRED = {"id", "condition", "langue", "reponse_chatbot", "sources_retournees",
            "erreur_technique", "decision_humaine", "relecteur", "date_validation"}
MAX_ROWS = 100_000


def _present(value: str | None) -> bool:
    return bool(value and value.strip().casefold() not in {"", "none", "null", "[]", "{}"})


def audit(rows: list[dict[str, str]]) -> dict[str, Any]:
    counts: collections.Counter[str] = collections.Counter()
    seen = set()
    for row in rows:
        if not REQUIRED.issubset(row) or any(not isinstance(row[name], str) for name in REQUIRED):
            raise ValueError("Missing required fields")
        key = (row["id"], row["condition"])
        if not all(_present(value) for value in key):
            raise ValueError("Missing row identifier")
        if key in seen:
            counts["duplicate_identifiers"] += 1
        seen.add(key)
        counts["rows"] += 1
        language = row["langue"].strip().casefold()
        counts["french_rows" if language == "fr" else "arabic_rows" if language == "ar" else "other_language_rows"] += 1
        technical_error = _present(row["erreur_technique"])
        answer_present = _present(row["reponse_chatbot"])
        review = [_present(row[name]) for name in ("decision_humaine", "relecteur", "date_validation")]
        counts["technical_error_field_filled"] += technical_error
        counts["error_field_and_answer_filled"] += technical_error and answer_present
        counts["answer_field_empty"] += not answer_present
        counts["source_field_empty"] += not _present(row["sources_retournees"])
        counts["no_human_decision"] += not review[0]
        counts["all_review_fields_filled"] += all(review)
        counts["review_fields_incomplete"] += any(review) and not all(review)
        counts["error_field_and_decision_filled"] += technical_error and review[0]
        counts["formula_like_cells"] += sum(
            bool(value and value.lstrip().startswith(("=", "+", "-", "@")))
            for value in row.values() if isinstance(value, str)
        )
    names = ("rows", "french_rows", "arabic_rows", "other_language_rows", "technical_error_field_filled",
             "error_field_and_answer_filled", "answer_field_empty", "source_field_empty",
             "no_human_decision", "all_review_fields_filled", "review_fields_incomplete",
             "error_field_and_decision_filled", "duplicate_identifiers", "formula_like_cells")
    return {**{name: counts[name] for name in names},
            "notice": "Counts only: completed fields do not prove correctness or institutional approval."}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("review_grid", type=Path)
    args = parser.parse_args()
    try:
        with args.review_grid.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            if (not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames)
                    or not REQUIRED.issubset(reader.fieldnames)):
                raise ValueError("Invalid headers")
            rows = []
            for row in reader:
                if len(rows) >= MAX_ROWS or None in row:
                    raise ValueError("Invalid grid")
                rows.append(row)
        result = audit(rows)
    except (OSError, UnicodeError, csv.Error, ValueError):
        print("Unable to read a valid review grid", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
