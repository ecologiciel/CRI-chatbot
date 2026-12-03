"""Exercise multipart byte limits, including chunked requests and cleanup."""
import asyncio
import socket
import tempfile
from unittest.mock import patch

import pytest
import uvicorn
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
    async def upload(file: UploadFile, request: Request):
        return {"size": len(await file.read(MAX_CONTACT_IMPORT_BYTES + 1)),
                "proxy_proof": request.headers.get("X-Internal-Client-IP-Proof")}

    @app.post("/api/fixture-other")
    async def other_api(request: Request):
        return {"size": len(await request.body()),
                "proxy_proof": request.headers.get("X-Internal-Client-IP-Proof")}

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
        boundary = await client.post(CONTACT_IMPORT_PATH, files={"file": ("fixture.csv", b"x" * MAX_CONTACT_IMPORT_BYTES, "text/csv")})
        assert boundary.status_code == 200 and boundary.json()["size"] == MAX_CONTACT_IMPORT_BYTES
        other = await client.post("/other", content=b"x" * (MAX_CONTACT_IMPORT_BODY_BYTES + 1))
        assert other.status_code == 200


@pytest.mark.asyncio
async def test_chunked_overflow_over_real_loopback_http():
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(32)
    listener.setblocking(False)
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(fixture_app(), lifespan="off", access_log=False, log_level="critical"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    writer = None
    created = []

    def spool(*args, **kwargs):
        file = tempfile.SpooledTemporaryFile(*args, **kwargs)  # noqa: SIM115 - parser owns it
        created.append(file)
        return file

    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.01)
        assert server.started
        with patch("starlette.formparsers.SpooledTemporaryFile", side_effect=spool):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write((f"POST {CONTACT_IMPORT_PATH} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                          "Content-Type: multipart/form-data; boundary=fixture\r\n"
                          "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n").encode())
            prefix = b'--fixture\r\nContent-Disposition: form-data; name="file"; filename="fixture.csv"\r\n\r\n'
            writer.write(f"{len(prefix):x}\r\n".encode() + prefix + b"\r\n")
            block = b"x" * (1024 * 1024)
            for _ in range(11):
                writer.write(f"{len(block):x}\r\n".encode() + block + b"\r\n")
                await writer.drain()
            response = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
            assert response.startswith(b"HTTP/1.1 413 ")
            assert created and all(file.closed for file in created)
    finally:
        if writer is not None:
            writer.close()
            await writer.wait_closed()
        server.should_exit = True
        await asyncio.wait_for(task, timeout=10)
