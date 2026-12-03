"""One explicit public ONSSA demo test after the selected quota reset time.

This writes one real demo conversation and invokes the AI provider. It is not
an isolated or paired evaluation and cannot validate factual accuracy. The
session cookie is held only in memory, and no phone or personal data is sent.
Default mode performs no network request.
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.cookiejar
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = "https://2-25-21-84.sslip.io/api/v1/public/onssa"
QUESTION = "Quel contrôle est réalisé aux points d’entrée du pays ?"
EARLIEST = dt.datetime(2026, 12, 3, 8, 0, tzinfo=dt.UTC)
MAX_BODY = 2 * 1024 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Redirect refused", headers, fp)


def post(opener, endpoint: str, body: dict) -> dict:
    request = urllib.request.Request(
        f"{BASE}/{endpoint}", data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"}, method="POST",
    )
    with opener.open(request, timeout=50) as response:
        raw = response.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise ValueError("Response too large")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Invalid response")
        return data


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not args.execute:
        print("Dry run: no session or provider request created.")
        return 0
    if args.output is None or dt.datetime.now(dt.UTC) < EARLIEST:
        print("Execution requires an output path and the selected reset time.", file=sys.stderr)
        return 2
    try:
        fd = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        print("Output cannot be reserved; no request sent.", file=sys.stderr)
        return 2
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            session = post(opener, "session", {})
            if session.get("tenant_slug") != "onssa":
                raise ValueError("Unexpected tenant")
            start = time.monotonic()
            result = post(opener, "messages", {"message": QUESTION, "language": "fr"})
            elapsed = round(time.monotonic() - start, 3)
            if not isinstance(result.get("answer"), str) or not isinstance(result.get("sources"), list):
                raise ValueError("Invalid response")
            json.dump({"id": "fr04", "condition": "public_baseline", "seconds": elapsed,
                       "response": result, "notice": "One public attempt; accuracy not validated."},
                      output, ensure_ascii=False, allow_nan=False)
            output.write("\n")
        print("Public attempt recorded; accuracy and sources need review.")
        return 0
    except urllib.error.HTTPError as exc:
        print(f"Public attempt failed: HTTP {exc.code}; outcome may be uncertain.", file=sys.stderr)
    except (OSError, UnicodeError, ValueError, TimeoutError):
        print("Public attempt failed or timed out; outcome may be uncertain.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
