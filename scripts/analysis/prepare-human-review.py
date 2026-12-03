"""Create a privacy-minimized review index from an existing ONSSA review grid.

It copies no questions, answers, errors, source contents, or reviewer names.
It does not evaluate correctness or mark any entry as reviewed.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
from pathlib import Path

PRIORITY_IDS = frozenset({"fr04", "fr08", "v05", "v12", "v13", "v14", "ar01", "ar04", "v19", "v20"})
CONDITIONS = frozenset({"baseline", "candidate", "baseline reprise", "candidate reprise"})
REQUIRED = frozenset({"id", "condition", "langue", "sources_retournees", "erreur_technique",
                      "reference_a_verifier", "decision_humaine", "relecteur", "date_validation"})
FIELDS = ("ligne_grille", "id", "condition", "langue", "etat", "source_absente",
          "reference_absente", "cas_signale", "relecture_arabophone", "decision_presente")


def build_index(rows: list[dict[str, str]]) -> list[dict[str, str | int]]:
    if not rows or len(rows) > 10_000:
        raise ValueError("Invalid grid size")
    result = []
    seen = set()
    for line, row in enumerate(rows, start=2):
        if not REQUIRED.issubset(row):
            raise ValueError("Missing columns")
        if any(not isinstance(row[k], str) for k in REQUIRED):
            raise ValueError("Invalid cell")
        case, condition, language = (row[k].strip() for k in ("id", "condition", "langue"))
        if re.fullmatch(r"(?:fr|ar|v)\d{2}", case) is None or condition not in CONDITIONS or language not in {"fr", "ar"}:
            raise ValueError("Invalid case metadata")
        key = case, condition
        if key in seen:
            raise ValueError("Duplicate case")
        seen.add(key)
        error = bool(row["erreur_technique"].strip())
        source_missing = not row["sources_retournees"].strip()
        decision = any(row[k].strip() for k in ("decision_humaine", "relecteur", "date_validation"))
        result.append({"ligne_grille": line, "id": case, "condition": condition, "langue": language,
                       "etat": "relancer" if error else "relecture_a_faire",
                       "source_absente": "oui" if source_missing else "non",
                       "reference_absente": "oui" if not row["reference_a_verifier"].strip() else "non",
                       "cas_signale": "oui" if case in PRIORITY_IDS else "non",
                       "relecture_arabophone": "oui" if language == "ar" else "non",
                       "decision_presente": "oui" if decision else "non"})
    return sorted(result, key=lambda item: (
        item["etat"] == "relancer", item["decision_presente"] == "oui",
        item["source_absente"] == "non", item["cas_signale"] == "non",
        item["relecture_arabophone"] == "non", item["ligne_grille"],
    ))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("grid", type=Path)
    parser.add_argument("index", type=Path)
    args = parser.parse_args()
    try:
        with args.grid.open(encoding="utf-8-sig", newline="") as source:
            reader = csv.DictReader(source)
            if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
                raise ValueError("Invalid header")
            rows = list(reader)
        index = build_index(rows)
        descriptor = os.open(args.index, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8-sig", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(index)
        print(f"Review index created: {len(index)} rows; no validation inferred.")
        return 0
    except (OSError, UnicodeError, csv.Error, ValueError, TypeError):
        print("Unable to create review index", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
