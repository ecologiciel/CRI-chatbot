"""Bounded public demo trial; real execution creates demo conversations.

Each case has a fresh public session. Stop after the first technical failure;
there are no automatic retries. Results require specialist and source review.
The default is an offline dry run and session cookies remain in memory.
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.cookiejar
import importlib.util
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

spec = importlib.util.spec_from_file_location("onssa_public_single_check", Path(__file__).with_name("onssa-public-single-check.py"))
single = importlib.util.module_from_spec(spec)
spec.loader.exec_module(single)
IDS = ("v05", "v12", "v13", "v14", "ar01", "v20")
ADDITIONAL_IDS = ("fr01", "fr02", "fr03", "fr05", "ar02", "ar05")
PROCEDURE_IDS = ("fr07", "fr09", "fr10", "ar04")
ALLOWED_IDS = IDS + ADDITIONAL_IDS + PROCEDURE_IDS


def select(path: Path, ids: tuple[str, ...] = IDS) -> list[dict[str, str]]:
    if not 1 <= len(ids) <= 6 or len(set(ids)) != len(ids) or any(key not in ALLOWED_IDS for key in ids):
        raise ValueError("Invalid selection")
    with path.open("rb") as stream:
        raw = stream.read(1_048_577)
    if len(raw) > 1_048_576:
        raise ValueError("Case file too large")
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list):
        raise ValueError("Invalid cases")
    selected = {}
    for case in data["cases"]:
        if not isinstance(case, dict) or not isinstance(case.get("id"), str):
            raise ValueError("Invalid case")
        key = case["id"]
        if key in selected:
            raise ValueError("Duplicate case")
        selected[key] = case
    rows = []
    for key in ids:
        case = selected[key]
        question = case.get("question")
        if not isinstance(question, str) or not question.strip() or len(question) > 2000:
            raise ValueError("Invalid question")
        rows.append({"id": key, "question": question,
                     "language": "ar" if key.startswith("ar") or key == "v20" else "fr"})
    return rows


def run(cases: list[dict[str, str]], output) -> None:
    stopped = False
    for case in cases:
        if stopped:
            output.write(json.dumps({"id": case["id"], "status": "not_attempted"}) + "\n")
            output.flush()
            continue
        output.write(json.dumps({"id": case["id"], "status": "started"}) + "\n")
        output.flush()
        try:
            opener = urllib.request.build_opener(single.NoRedirect(), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            if single.post(opener, "session", {}).get("tenant_slug") != "onssa":
                raise ValueError("Unexpected tenant")
            start = time.monotonic()
            result = single.post(opener, "messages", {"message": case["question"], "language": case["language"]})
            duration = round(time.monotonic() - start, 3)
            if not isinstance(result.get("answer"), str) or not isinstance(result.get("sources"), list):
                raise ValueError("Invalid response")
            row = {"id": case["id"], "status": "response_received", "seconds": duration, "response": result}
        except urllib.error.HTTPError as exc:
            stopped = True
            row = {"id": case["id"], "status": "technical_failure", "http_status": exc.code}
        except (OSError, UnicodeError, ValueError, TimeoutError):
            stopped = True
            row = {"id": case["id"], "status": "technical_failure"}
        output.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
        output.flush()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", required=True, type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--case-id", choices=ALLOWED_IDS, action="append")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    try:
        cases = select(args.cases, tuple(args.case_id) if args.case_id else IDS)
        if not args.execute:
            print(f"Dry run: {len(cases)} cases; no network requests.")
            return 0
        if args.output is None or dt.datetime.now(dt.UTC) < single.EARLIEST:
            raise ValueError("Execution not ready")
        descriptor = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            run(cases, output)
        print("Trial recorded; inspect failures and review answers and sources.")
        return 0
    except (OSError, UnicodeError, ValueError, TypeError, KeyError):
        print("Trial could not be started; no automatic retry.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
