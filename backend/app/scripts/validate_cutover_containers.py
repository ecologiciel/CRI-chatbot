"""Validate a Docker inventory before fencing old dossier producers.

This validates an instantaneous Docker snapshot, not a distributed lock. It
must be repeated after stopping the API and while deployment/backup locks are
held. Host processes and privileged operators are outside Docker's inventory.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter

_ALLOWED_DATA_SERVICES = frozenset(
    {
        "postgres",
        "redis",
        "qdrant",
        "minio",
        "backend",
        "ingestion-worker",
        "learning-worker",
        "purge-worker",
        "agent-reply-worker",
        "whatsapp-inbox-worker",
    }
)
_REQUIRED_INFRA = frozenset({"postgres", "redis", "qdrant", "minio"})


def validate(
    containers: list[dict],
    project: str,
    data_network: str,
    *,
    api_stopped: bool,
    durable: bool = False,
    api_either: bool = False,
) -> None:
    if not project or not data_network or not isinstance(containers, list):
        raise ValueError("Invalid container inventory")
    counts: Counter[str] = Counter()
    for container in containers:
        if not isinstance(container, dict):
            raise ValueError("Invalid container entry")
        state = container.get("State")
        if not isinstance(state, dict) or not state.get("Running"):
            continue
        config = container.get("Config") or {}
        labels = config.get("Labels") or {}
        networks = (container.get("NetworkSettings") or {}).get("Networks") or {}
        if not isinstance(labels, dict) or not isinstance(networks, dict):
            raise ValueError("Invalid container metadata")
        service = labels.get("com.docker.compose.service")
        owner = labels.get("com.docker.compose.project")
        if data_network not in networks:
            # A known old worker is forbidden even if it uses another network.
            if owner == project and service in {
                "dossier-import-worker",
                "dossier-outbox-worker",
                "notification-worker",
            }:
                raise ValueError("Dossier worker must be stopped")
            continue
        durable_services = {"dossier-import-worker", "dossier-outbox-worker"} if durable else set()
        if owner != project or service not in _ALLOWED_DATA_SERVICES | durable_services:
            raise ValueError("Unrecognised container on data network")
        counts[service] += 1
        if counts[service] > 1:
            raise ValueError("Multiple containers for a data service")
        # The identity label alone must not hide another worker behind a known service.
        entrypoint, command_args = config.get("Entrypoint") or [], config.get("Cmd") or []
        if not isinstance(entrypoint, list) or not isinstance(command_args, list):
            raise ValueError("Invalid container command")
        command = " ".join(str(x) for x in entrypoint + command_args)
        if service == "dossier-import-worker":
            if "app.workers.import_dossier.WorkerSettings" not in command:
                raise ValueError("Unexpected dossier worker command")
        elif service == "dossier-outbox-worker":
            if "app.workers.notification_outbox.WorkerSettings" not in command:
                raise ValueError("Unexpected dossier worker command")
        elif "app.workers.import_dossier" in command or "app.workers.notification" in command:
            raise ValueError("Unexpected dossier worker")
    if not _REQUIRED_INFRA.issubset(counts):
        raise ValueError("Required data service unavailable")
    if not api_either and counts["backend"] != (0 if api_stopped else 1):
        raise ValueError("Unexpected API state")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", required=True)
    parser.add_argument("--network", required=True)
    parser.add_argument("--api-stopped", action="store_true")
    parser.add_argument("--durable", action="store_true")
    parser.add_argument("--api-either", action="store_true")
    args = parser.parse_args()
    try:
        if args.api_either and not args.durable:
            raise ValueError("Flexible API state requires durable recovery")
        validate(
            json.load(sys.stdin),
            args.project,
            args.network,
            api_stopped=args.api_stopped,
            durable=args.durable,
            api_either=args.api_either,
        )
    except (ValueError, TypeError, json.JSONDecodeError):
        print("CUTOVER_CONTAINER_INVENTORY_REJECTED", file=sys.stderr)
        return 1
    print("CUTOVER_CONTAINER_INVENTORY_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
