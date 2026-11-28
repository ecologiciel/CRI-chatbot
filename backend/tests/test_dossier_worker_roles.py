"""Production roles minimize worker secrets without weakening the API."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.main import create_app
from app.workers import import_dossier, notification_outbox


def _settings(**changes):
    values = {
        "_env_file": None,
        "environment": "production",
        "backoffice_url": "https://fixture.test",
        "postgres_password": "fixture-db",
        "redis_password": "fixture-redis",
        "minio_root_password": "",
        "kms_master_key": "12" * 32,
        "gemini_api_key": "",
        "whatsapp_app_secret": "",
        "whatsapp_verify_token": "",
        "jwt_secret_key": "CHANGE-ME-IN-PRODUCTION",
    }
    values.update(changes)
    return Settings(**values)


def test_outbox_role_does_not_require_unrelated_secrets():
    settings = _settings(runtime_role="dossier_outbox")
    assert settings.gemini_api_key == "" and settings.minio_root_password == ""


def test_import_role_requires_storage_secret():
    with pytest.raises(ValidationError):
        _settings(runtime_role="dossier_import")
    assert _settings(
        runtime_role="dossier_import", minio_root_password="fixture-storage"
    ).is_production


def test_api_role_still_requires_all_production_secrets():
    with pytest.raises(ValidationError):
        _settings(runtime_role="api", minio_root_password="fixture-storage")


def test_api_rejects_worker_runtime_role(monkeypatch):
    monkeypatch.setattr("app.main.get_settings", lambda: MagicMock(runtime_role="dossier_outbox"))
    with pytest.raises(RuntimeError, match="API requires"):
        create_app()


@pytest.mark.asyncio
@pytest.mark.parametrize("module", [import_dossier, notification_outbox])
async def test_worker_rejects_wrong_production_role(monkeypatch, module):
    monkeypatch.setattr(
        module, "get_settings", lambda: MagicMock(is_production=True, runtime_role="api")
    )
    with pytest.raises(RuntimeError, match="dedicated runtime role"):
        await module.startup({})


@pytest.mark.asyncio
async def test_outbox_worker_starts_with_only_its_required_secrets(monkeypatch):
    settings = _settings(runtime_role="dossier_outbox")
    monkeypatch.setattr(notification_outbox, "get_settings", lambda: settings)
    monkeypatch.setattr(notification_outbox, "infrastructure_startup", AsyncMock())
    monkeypatch.setattr(notification_outbox, "infrastructure_shutdown", AsyncMock())
    ctx = {}
    await notification_outbox.startup(ctx)
    assert "dossier_notification_presence" in ctx
    await notification_outbox.shutdown(ctx)
    assert "dossier_notification_presence" not in ctx


@pytest.mark.asyncio
async def test_import_worker_starts_with_only_its_required_secrets(monkeypatch):
    settings = _settings(runtime_role="dossier_import", minio_root_password="fixture-storage")
    monkeypatch.setattr(import_dossier, "get_settings", lambda: settings)
    monkeypatch.setattr("app.core.logging.setup_logging", MagicMock())
    monkeypatch.setattr("app.core.database.get_engine", MagicMock())
    monkeypatch.setattr("app.services.crypto.startup_guard.verify_kms_on_startup", AsyncMock())
    monkeypatch.setattr("app.core.redis.init_redis", AsyncMock())
    monkeypatch.setattr("app.core.redis.close_redis", AsyncMock())
    monkeypatch.setattr("app.core.database.close_engine", AsyncMock())
    monkeypatch.setattr("app.core.minio.init_minio", MagicMock())
    ctx = {"redis": MagicMock(set=AsyncMock())}
    await import_dossier.startup(ctx)
    assert "dossier_import_heartbeat" in ctx
    await import_dossier.shutdown(ctx)
    assert "dossier_import_heartbeat" not in ctx


@pytest.mark.asyncio
async def test_durable_import_worker_requires_durable_notifications(monkeypatch):
    settings = _settings(
        runtime_role="dossier_import",
        minio_root_password="fixture-storage",
        dossier_durable_import_enabled=True,
        notification_outbox_enabled=False,
    )
    monkeypatch.setattr(import_dossier, "get_settings", lambda: settings)
    redis = MagicMock(set=AsyncMock())
    with pytest.raises(RuntimeError, match="require durable notifications"):
        await import_dossier.startup({"redis": redis})
    redis.set.assert_not_awaited()
