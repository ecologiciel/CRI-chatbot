"""Deployment configuration keeps new dossier workers opt-in and isolated."""

from pathlib import Path

import pytest
import yaml


def test_dossier_workers_are_opt_in_and_use_separate_images():
    root = Path(__file__).resolve().parents[2]
    if not (root / "docker-compose.hostinger.yml").is_file():
        pytest.skip("requires repository deployment files")
    stack = yaml.safe_load((root / "docker-compose.hostinger.yml").read_text(encoding="utf-8"))
    local = yaml.safe_load(
        (root / "docker-compose.hostinger.local.yml").read_text(encoding="utf-8")
    )
    services = stack["services"]
    import_worker = services["dossier-import-worker"]
    outbox_worker = services["dossier-outbox-worker"]
    assert import_worker["profiles"] == ["dossier-import"]
    assert outbox_worker["profiles"] == ["dossier-outbox"]
    assert len({import_worker["image"], outbox_worker["image"], services["backend"]["image"]}) == 3
    assert import_worker["networks"] == ["demo-data"]
    assert outbox_worker["networks"] == ["demo-data", "demo-edge"]
    for worker in (import_worker, outbox_worker):
        assert worker["cap_drop"] == ["ALL"]
        assert "no-new-privileges:true" in worker["security_opt"]
        assert (
            worker["environment"]["NOTIFICATION_OUTBOX_ENABLED"]
            == "${NOTIFICATION_OUTBOX_ENABLED:-false}"
        )
        assert "ports" not in worker
        for secret in (
            "GEMINI_API_KEY",
            "JWT_SECRET_KEY",
            "WHATSAPP_APP_SECRET",
            "WHATSAPP_VERIFY_TOKEN",
            "WEBHOOK_PROXY_SHARED_SECRET",
        ):
            assert secret not in worker["environment"]
    assert import_worker["environment"]["RUNTIME_ROLE"] == "dossier_import"
    assert outbox_worker["environment"]["RUNTIME_ROLE"] == "dossier_outbox"
    assert outbox_worker["environment"]["MINIO_ROOT_PASSWORD"] == ""
    for name in ("dossier-import-worker", "dossier-outbox-worker"):
        assert local["services"][name]["build"]["context"] == "."
