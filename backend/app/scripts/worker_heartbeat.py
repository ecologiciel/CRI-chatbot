"""Check a recent ARQ heartbeat without logging Redis credentials or job data."""
from __future__ import annotations

import os
import re
import secrets
import sys
import tempfile
from pathlib import Path

import redis

WORKERS = frozenset({
    "ingestion", "purge", "learning", "dossier-import", "dossier-outbox",
    "agent-reply", "whatsapp-inbox",
})


def _process_start_identity() -> str:
    """Distinguish restarts of PID 1 within the same Linux container."""
    if os.name != "posix":
        # Local non-container tests run in one process; Docker production is Linux.
        return str(os.getpid())
    stat = Path("/proc/1/stat").read_text(encoding="ascii")
    fields = stat.rpartition(")")[2].split()
    if len(fields) <= 19 or not fields[19].isdigit():
        raise ValueError("Unable to identify container process")
    return fields[19]


def heartbeat_key(worker: str, *, create: bool = True) -> str:
    """Use a container-local random identity, shared only with its own probe.

    A new PID 1 start receives a new identity even if the writable layer is
    retained. A health probe must never create an identity on its own.
    """
    if worker not in WORKERS:
        raise ValueError("Unknown worker")
    start = _process_start_identity()
    path = Path(tempfile.gettempdir()) / f"cri-worker-{worker}-{start}.id"
    if create:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "w", encoding="ascii") as file:
                file.write(secrets.token_hex(16))
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "r", encoding="ascii") as file:
        token = file.read(33)
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Invalid container heartbeat identity")
    return f"platform:worker:{worker}:{token}:heartbeat-v2"


def check(client, worker: str) -> bool:
    """Only a bounded, expiring heartbeat proves a recent worker poll."""
    ttl = client.ttl(heartbeat_key(worker, create=False))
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
