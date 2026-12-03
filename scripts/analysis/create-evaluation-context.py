"""Fingerprint supplied evaluation inputs; does not inspect a live service."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

MAX_INPUT_BYTES = 16 * 1024 * 1024


def digest(path: Path) -> str:
    """Hash exact bytes with a bound; never print input paths or content."""
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as source:
        while block := source.read(65536):
            total += len(block)
            if total > MAX_INPUT_BYTES:
                raise ValueError("Evaluation input too large")
            digest.update(block)
    if not total:
        raise ValueError("Evaluation input is empty")
    return digest.hexdigest()


def build_context(*, questions: Path, corpus: Path, retrieval: Path, tenant: str,
                  channel: str, generation_model: str, embedding_model: str) -> dict:
    values = (tenant, channel, generation_model, embedding_model)
    if any(not isinstance(value, str) or not value or value.strip() != value for value in values):
        raise ValueError("Invalid context")
    return {
        "schema_version": 1,
        "questions_sha256": digest(questions),
        "corpus_sha256": digest(corpus),
        "retrieval_config_sha256": digest(retrieval),
        "tenant": tenant,
        "channel": channel,
        "generation_model": generation_model,
        "embedding_model": embedding_model,
    }


def write_exclusive(path: Path, context: dict) -> None:
    data = (json.dumps(context, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as output:
        output.write(data)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--corpus-inventory", type=Path, required=True)
    parser.add_argument("--retrieval-config", type=Path, required=True)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--channel", required=True)
    parser.add_argument("--generation-model", required=True)
    parser.add_argument("--embedding-model", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        context = build_context(
            questions=args.questions, corpus=args.corpus_inventory, retrieval=args.retrieval_config,
            tenant=args.tenant, channel=args.channel, generation_model=args.generation_model,
            embedding_model=args.embedding_model,
        )
        write_exclusive(args.output, context)
    except (OSError, ValueError):
        print("Unable to create evaluation context", file=sys.stderr)
        return 2
    print("Evaluation context created from supplied files; live execution is not verified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
