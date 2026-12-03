"""Exercise multipart byte limits, including chunked requests and cleanup."""
import tempfile
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from httpx import ASGITransport, AsyncClient

from app.core.contact_upload_limit import (
    CONTACT_IMPORT_PATH,
    MAX_CONTACT_IMPORT_BODY_BYTES,
    MAX_CONTACT_IMPORT_BYTES,
    ContactUploadLimitMiddleware,
)


def fixture_app():
    app = FastAPI()
    app.add_middleware(ContactUploadLimitMiddleware)
    app.add_middleware(CORSMiddleware, allow_origins=["https://fixture.invalid"])

    @app.post(CONTACT_IMPORT_PATH)
    async def upload(file: UploadFile):
        return {"size": len(await file.read(MAX_CONTACT_IMPORT_BYTES + 1))}

    @app.post("/other")
    async def other(request: Request):
        return {"size": len(await request.body())}

    return app


@pytest.mark.asyncio
async def test_declared_oversized_body_rejected_before_read_with_cors():
    read = False

    async def body():
        nonlocal read
        read = True
        yield b"synthetic"

    async with AsyncClient(transport=ASGITransport(app=fixture_app()), base_url="http://test") as client:
        result = await client.post(CONTACT_IMPORT_PATH, content=body(), headers={
            "Content-Length": str(MAX_CONTACT_IMPORT_BODY_BYTES + 1),
            "Origin": "https://fixture.invalid",
        })
    assert result.status_code == 413
    assert result.headers["access-control-allow-origin"] == "https://fixture.invalid"
    assert not read


@pytest.mark.asyncio
async def test_chunked_overflow_closes_spooled_file_and_stops_reading():
    created = []
    yielded = 0

    def spool(*args, **kwargs):
        file = tempfile.SpooledTemporaryFile(*args, **kwargs)  # noqa: SIM115 - parser owns and closes it
        created.append(file)
        return file

    async def chunks():
        nonlocal yielded
        yield b'--fixture\r\nContent-Disposition: form-data; name="file"; filename="fixture.csv"\r\n\r\n'
        for _ in range(20):
            yielded += 1
            yield b"x" * (1024 * 1024)
        yield b"\r\n--fixture--\r\n"

    with patch("starlette.formparsers.SpooledTemporaryFile", side_effect=spool):
        async with AsyncClient(transport=ASGITransport(app=fixture_app()), base_url="http://test") as client:
            result = await client.post(CONTACT_IMPORT_PATH, content=chunks(),
                                       headers={"Content-Type": "multipart/form-data; boundary=fixture"})
    assert result.status_code == 413
    assert 1 < yielded < 20
    assert created and all(file.closed for file in created)


@pytest.mark.asyncio
async def test_valid_file_and_other_routes_are_not_blocked():
    async with AsyncClient(transport=ASGITransport(app=fixture_app()), base_url="http://test") as client:
        result = await client.post(CONTACT_IMPORT_PATH, files={"file": ("fixture.csv", b"phone\n", "text/csv")})
        assert result.status_code == 200 and result.json()["size"] == 6
        other = await client.post("/other", content=b"x" * (MAX_CONTACT_IMPORT_BODY_BYTES + 1))
        assert other.status_code == 200
