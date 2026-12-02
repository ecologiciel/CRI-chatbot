"""Worker health checks are bounded, isolated, and never reveal credentials."""
import ast
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.scripts.worker_heartbeat import check, heartbeat_key, main


@pytest.fixture(autouse=True)
def isolated_identity_directory(tmp_path, monkeypatch):
    monkeypatch.setattr("app.scripts.worker_heartbeat.tempfile.gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr("app.scripts.worker_heartbeat._process_start_identity", lambda: "100")


@pytest.mark.parametrize(("ttl", "expected"), [(31, True), (1, True), (0, False), (-1, False), (-2, False), (32, False), (True, False)])
def test_only_recent_expiring_heartbeat_is_accepted(ttl, expected):
    redis = MagicMock()
    redis.ttl.return_value = ttl
    expected_key = heartbeat_key("ingestion")
    assert check(redis, "ingestion") is expected
    redis.ttl.assert_called_once_with(expected_key)


def test_worker_instances_have_distinct_heartbeat_keys(tmp_path, monkeypatch):
    first_dir, second_dir = tmp_path / "a", tmp_path / "b"
    first_dir.mkdir()
    second_dir.mkdir()
    monkeypatch.setattr("app.scripts.worker_heartbeat.tempfile.gettempdir", lambda: str(first_dir))
    first = heartbeat_key("ingestion")
    assert heartbeat_key("ingestion", create=False) == first
    monkeypatch.setattr("app.scripts.worker_heartbeat.tempfile.gettempdir", lambda: str(second_dir))
    second = heartbeat_key("ingestion")
    assert first != second


def test_probe_cannot_create_missing_identity(monkeypatch):
    monkeypatch.setenv("REDIS_PASSWORD", "fixture")
    with patch("app.scripts.worker_heartbeat.redis.Redis") as client:
        assert main(["ingestion"]) == 1
        client.return_value.ttl.assert_not_called()


def test_new_container_process_does_not_reuse_old_identity(monkeypatch):
    first = heartbeat_key("ingestion")
    monkeypatch.setattr("app.scripts.worker_heartbeat._process_start_identity", lambda: "101")
    with pytest.raises(FileNotFoundError):
        heartbeat_key("ingestion", create=False)
    second = heartbeat_key("ingestion")
    assert first != second


def test_invalid_identity_is_rejected(tmp_path):
    (tmp_path / "cri-worker-ingestion-100.id").write_text("invalid", encoding="ascii")
    with pytest.raises(ValueError):
        heartbeat_key("ingestion", create=False)


def test_unknown_worker_is_rejected_without_connecting():
    with patch("app.scripts.worker_heartbeat.redis.Redis") as client:
        assert main(["unknown"]) == 2
        client.assert_not_called()
    with pytest.raises(ValueError):
        heartbeat_key("unknown")


def test_failure_does_not_print_secret(monkeypatch, capsys):
    monkeypatch.setenv("REDIS_PASSWORD", "secret-fixture")
    with patch("app.scripts.worker_heartbeat.redis.Redis", side_effect=RuntimeError("secret-fixture")):
        assert main(["ingestion"]) == 1
    captured = capsys.readouterr()
    assert "secret-fixture" not in (captured.out + captured.err)


def test_main_closes_connection(monkeypatch):
    monkeypatch.setenv("REDIS_PASSWORD", "fixture")
    heartbeat_key("purge")
    client = MagicMock()
    client.ttl.return_value = 10
    with patch("app.scripts.worker_heartbeat.redis.Redis", return_value=client):
        assert main(["purge"]) == 0
    client.close.assert_called_once()


@pytest.mark.parametrize(("module", "worker"), [
    ("ingestion", "ingestion"), ("purge", "purge"), ("learning", "learning"),
    ("import_dossier", "dossier-import"), ("notification_outbox", "dossier-outbox"),
    ("agent_reply_outbox", "agent-reply"), ("whatsapp_inbox", "whatsapp-inbox"),
])
def test_worker_settings_match_health_probe(module, worker):
    source = Path(__file__).parents[1] / "app" / "workers" / f"{module}.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "WorkerSettings")
    attrs = {node.targets[0].id: node.value for node in cls.body
             if isinstance(node, ast.Assign) and len(node.targets) == 1
             and isinstance(node.targets[0], ast.Name)
             and node.targets[0].id in {"health_check_interval", "health_check_key"}}
    assert ast.literal_eval(attrs["health_check_interval"]) == 30
    call = attrs["health_check_key"]
    assert isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "heartbeat_key"
    assert len(call.args) == 1 and ast.literal_eval(call.args[0]) == worker


def test_compose_probes_match_all_worker_keys():
    yaml = pytest.importorskip("yaml")
    path = Path(__file__).parents[2] / "docker-compose.hostinger.yml"
    services = yaml.safe_load(path.read_text(encoding="utf-8"))["services"]
    mapping = {"ingestion-worker": "ingestion", "purge-worker": "purge", "learning-worker": "learning",
               "dossier-import-worker": "dossier-import", "dossier-outbox-worker": "dossier-outbox",
               "agent-reply-worker": "agent-reply", "whatsapp-inbox-worker": "whatsapp-inbox"}
    for service, worker in mapping.items():
        probe = services[service]["healthcheck"]
        assert probe["test"] == ["CMD", "python", "-m", "app.scripts.worker_heartbeat", worker]
        assert probe["start_period"] == "90s"
