"""Explicit evaluation with guarded inputs and private output.

Default is a dry run. --execute may call AI and trigger conversation side
effects, so run only against approved data in an isolated evaluation tenant.
This script does not install or activate a candidate variant.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

MAX_CASE_FILE = 1_048_576


def select_cases(path: Path, ids: list[str]) -> list[dict[str, str]]:
    if not 1 <= len(ids) <= 10 or len(set(ids)) != len(ids):
        raise ValueError("Select 1 to 10 distinct cases")
    with path.open("rb") as source:
        raw = source.read(MAX_CASE_FILE + 1)
    if len(raw) > MAX_CASE_FILE:
        raise ValueError("Case file too large")
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list):
        raise ValueError("Invalid case file")
    by_id = {}
    for item in data["cases"]:
        if not isinstance(item, dict):
            raise ValueError("Invalid case")
        key, question = item.get("id"), item.get("question")
        if (not isinstance(key, str) or not key.strip() or key in by_id
                or not isinstance(question, str) or not question.strip() or len(question) > 4000):
            raise ValueError("Invalid or duplicate case")
        by_id[key] = {"id": key, "question": question}
    if any(key not in by_id for key in ids):
        raise ValueError("Unknown case")
    return [by_id[key] for key in ids]


def runtime_fingerprint(settings: Any) -> str:
    """Hash a documented subset only; never serialize keys or credentials."""
    fields = ("gemini_model", "gemini_fallback_model", "gemini_max_output_tokens",
              "gemini_temperature", "gemini_timeout", "embedding_model", "embedding_dimension", "embedding_batch_size",
              "rag_hybrid_search_enabled")
    values = {name: getattr(settings, name) for name in fields}
    encoded = json.dumps(values, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def implementation_fingerprint(root: Path) -> str:
    """Fingerprint bounded Python source files, not loaded bytecode or images."""
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Invalid source root")
    entries = []
    total = 0

    def onerror(error):
        raise error

    for directory, dirs, files in os.walk(root, followlinks=False, onerror=onerror):
        for name in dirs:
            if (Path(directory) / name).is_symlink():
                raise ValueError("Source tree contains a symlink")
        for name in files:
            if not name.endswith(".py"):
                continue
            path = Path(directory) / name
            if path.is_symlink() or not path.is_file():
                raise ValueError("Invalid source file")
            file_hash = hashlib.sha256()
            with path.open("rb") as stream:
                while block := stream.read(65536):
                    total += len(block)
                    if total > 64 * 1024 * 1024:
                        raise ValueError("Source tree too large")
                    file_hash.update(block)
            entries.append((path.relative_to(root).as_posix(), file_hash.hexdigest()))
    if not entries:
        raise ValueError("Empty source tree")
    return hashlib.sha256(json.dumps(sorted(entries), separators=(",", ":")).encode()).hexdigest()


async def execute(cases: list[dict[str, str]], slug: str, condition: str) -> dict[str, Any]:
    from app.core.evaluation_telemetry import install

    install()
    from app.core.config import get_settings
    from app.core.evaluation_outbound_guard import block_whatsapp_sender, guard_graph
    from app.core.qdrant import close_qdrant, get_qdrant, init_qdrant
    from app.core.redis import close_redis, init_redis
    from app.core.tenant import TenantResolver
    from app.services.orchestrator.graph import run_conversation
    from app.services.rag.evaluation_context_snapshot import capture_retrieval_context
    from app.services.rag.guarded_web_evaluation import run_guarded_web_evaluation
    from app.services.rag.retrieval import RetrievalService

    await init_redis()
    try:
        await init_qdrant()
        try:
            tenant = await TenantResolver.from_slug(slug)
            retrieval, qdrant = RetrievalService(), get_qdrant()

            async def capture():
                result = await capture_retrieval_context(retrieval, tenant, qdrant)
                result["runtime_sha256"] = runtime_fingerprint(get_settings())
                result["implementation_sha256"] = implementation_fingerprint(Path(__file__).resolve().parents[1])
                return result

            with block_whatsapp_sender() as blocked_attempts:
                result = await run_guarded_web_evaluation(
                    cases, tenant, capture, condition=condition,
                    graph=guard_graph(run_conversation, blocked_attempts),
                )
            result["tenant"] = slug
            result["condition"] = condition
            result["warning"] = "Context checked at boundaries only; no human validation."
            return result
        finally:
            await close_qdrant()
    finally:
        await close_redis()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--case-id", action="append", required=True)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--condition", choices=("baseline", "candidate"), default="baseline")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    if re.fullmatch(r"[a-z0-9_]{1,48}", args.tenant) is None:
        parser.error("Invalid tenant slug")
    if args.execute and args.output is None:
        parser.error("--output is required with --execute")
    try:
        cases = select_cases(args.cases, args.case_id)
        if not args.execute:
            print(f"Dry run: {len(cases)} cases selected; no network calls made.")
            return 0
        fd = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output, open(os.devnull, "w") as quiet:
            with contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
                result = asyncio.run(execute(cases, args.tenant, args.condition))
            encoded = json.dumps(result, ensure_ascii=False, allow_nan=False)
            output.write(encoded + "\n")
        print("Evaluation output saved privately; human review is still required.")
        return 0
    except Exception:
        print("Evaluation could not be completed; any reserved output may be empty.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
