"""Check a recent ARQ heartbeat without logging Redis credentials or job data."""
from __future__ import annotations

import os
import socket
import sys

import redis

WORKERS = frozenset({
    "ingestion", "purge", "learning", "dossier-import", "dossier-outbox",
    "agent-reply", "whatsapp-inbox",
})


def heartbeat_key(worker: str) -> str:
    if worker not in WORKERS:
        raise ValueError("Unknown worker")
    return f"platform:worker:{worker}:{socket.gethostname()}:heartbeat-v1"


def check(client, worker: str) -> bool:
    """Only a bounded, expiring heartbeat proves a recent worker poll."""
    ttl = client.ttl(heartbeat_key(worker))
    return type(ttl) is int and 0 < ttl <= 31


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] not in WORKERS:
        return 2
    try:
        client = redis.Redis(
            host=os.environ.get("REDIS_HOST", "redis"),
            port=int(os.environ.get("REDIS_PORT", "6379")),
            password=os.environ["REDIS_PASSWORD"],
            socket_connect_timeout=2,
            socket_timeout=2,
        )
        try:
            return 0 if check(client, args[0]) else 1
        finally:
            client.close()
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
