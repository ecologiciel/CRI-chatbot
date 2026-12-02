"""Fail-closed checks before a quiesced dossier cutover."""

from copy import deepcopy

import pytest

from app.scripts.validate_cutover_containers import validate


def container(service, *, project="demo", network="data", command=None, running=True):
    return {
        "State": {"Running": running},
        "Config": {
            "Labels": {
                "com.docker.compose.project": project,
                "com.docker.compose.service": service,
            },
            "Entrypoint": [],
            "Cmd": command or [],
        },
        "NetworkSettings": {"Networks": {network: {}}},
    }


@pytest.fixture
def inventory():
    return [
        container(name)
        for name in ("postgres", "redis", "qdrant", "minio", "backend", "agent-reply-worker")
    ]


def test_expected_infrastructure_before_and_after_api_stop(inventory):
    validate(inventory, "demo", "data", api_stopped=False)
    inventory[4]["State"]["Running"] = False
    validate(inventory, "demo", "data", api_stopped=True)
    with pytest.raises(ValueError, match="API state"):
        validate(inventory, "demo", "data", api_stopped=False)


@pytest.mark.parametrize(
    "extra",
    [
        container("unknown", project="other"),
        container("dossier-import-worker"),
        container("notification-worker", network="different"),
        container("redis"),
        container("purge-worker", command=["arq", "app.workers.import_dossier.WorkerSettings"]),
    ],
)
def test_rejects_unexpected_producers_and_shared_data_access(inventory, extra):
    with pytest.raises(ValueError):
        validate(inventory + [extra], "demo", "data", api_stopped=False)


def test_rejects_missing_data_service_and_malformed_command(inventory):
    missing = [
        item
        for item in inventory
        if item["Config"]["Labels"]["com.docker.compose.service"] != "redis"
    ]
    with pytest.raises(ValueError, match="data service"):
        validate(missing, "demo", "data", api_stopped=False)
    bad = deepcopy(inventory)
    bad[0]["Config"]["Cmd"] = "postgres"
    with pytest.raises(ValueError, match="command"):
        validate(bad, "demo", "data", api_stopped=False)


def test_durable_recovery_allows_only_expected_worker_commands(inventory):
    importer = container(
        "dossier-import-worker", command=["arq", "app.workers.import_dossier.WorkerSettings"]
    )
    outbox = container(
        "dossier-outbox-worker", command=["arq", "app.workers.notification_outbox.WorkerSettings"]
    )
    validate(
        inventory + [importer, outbox],
        "demo",
        "data",
        api_stopped=False,
        durable=True,
        api_either=True,
    )
    importer["Config"]["Cmd"] = ["arq", "app.workers.notification.WorkerSettings"]
    with pytest.raises(ValueError, match="worker command"):
        validate(
            inventory + [importer, outbox],
            "demo",
            "data",
            api_stopped=False,
            durable=True,
            api_either=True,
        )
    with pytest.raises(ValueError):
        validate(
            inventory + [container("unknown", project="other")],
            "demo",
            "data",
            api_stopped=False,
            durable=True,
            api_either=True,
        )
