"""Verify the actual Docker ignore rules using a synthetic build context."""

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("TEST_DOCKER_CONTEXT") != "1", reason="requires a local Docker fixture"
)


def test_backend_context_includes_source_and_excludes_secrets(tmp_path):
    repo = Path(__file__).resolve().parents[2]
    backend = tmp_path / "backend"
    (backend / "app" / "nested").mkdir(parents=True)
    (backend / "alembic" / "versions").mkdir(parents=True)
    (tmp_path / "docs" / "demos" / "onssa").mkdir(parents=True)
    (tmp_path / "doc").mkdir()
    (backend / "Dockerfile.dockerignore").write_bytes(
        (repo / "backend" / "Dockerfile.dockerignore").read_bytes()
    )
    (backend / "Dockerfile").write_text(
        "FROM redis:7-alpine\n"
        "COPY . /fixture/\n"
        "RUN test -f /fixture/backend/app/nested/service.py "
        "&& test -f /fixture/backend/alembic/versions/migration.py "
        "&& test -f /fixture/docs/demos/onssa/source.md "
        "&& test ! -e /fixture/.env.demo "
        "&& test ! -e /fixture/backend/app/.env.production "
        "&& test ! -e /fixture/backend/app/nested/cache.pyc "
        "&& test ! -e /fixture/backend/app/nested/private.key "
        "&& test ! -e /fixture/doc/private.txt\n",
        encoding="utf-8",
    )
    for relative in (
        "backend/app/nested/service.py",
        "backend/alembic/versions/migration.py",
        "docs/demos/onssa/source.md",
        ".env.demo",
        "backend/app/.env.production",
        "backend/app/nested/cache.pyc",
        "backend/app/nested/private.key",
        "doc/private.txt",
    ):
        (tmp_path / relative).write_text("synthetic fixture", encoding="utf-8")
    if sys.platform == "win32":
        drive = tmp_path.drive[0].lower()
        linux_path = "/mnt/" + drive + "/" + "/".join(tmp_path.parts[1:])
        command = [
            "wsl",
            "-d",
            "Ubuntu",
            "--",
            "sh",
            "-lc",
            f"cd {shlex.quote(linux_path)} && docker build -q -f backend/Dockerfile .",
        ]
    else:
        command = ["docker", "build", "-q", "-f", "backend/Dockerfile", str(tmp_path)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
    assert result.returncode == 0, result.stderr[-4000:]
