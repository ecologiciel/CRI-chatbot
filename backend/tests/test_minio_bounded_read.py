"""Limits apply to the actual response stream, not object metadata."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.minio import ObjectSizeLimitError, get_object_bytes_limited


@pytest.mark.asyncio
@pytest.mark.parametrize("chunks,limit,expected", [([b"abc", b"de"], 5, b"abcde"), ([], 1, b"")])
async def test_read_within_limit(chunks, limit, expected):
    async def iterator(_size):
        for chunk in chunks:
            yield chunk
    response = MagicMock()
    response.content.iter_chunked = iterator
    with patch("app.core.minio.get_minio") as get_minio:
        get_minio.return_value.get_object = AsyncMock(return_value=response)
        assert await get_object_bytes_limited("bucket", "file", max_bytes=limit) == expected
    response.release.assert_called_once()


@pytest.mark.asyncio
async def test_rejects_oversize_stream_and_releases_response():
    async def iterator(_size):
        yield b"abc"
        yield b"def"
        raise AssertionError("must stop reading")
    response = MagicMock()
    response.content.iter_chunked = iterator
    with patch("app.core.minio.get_minio") as get_minio:
        get_minio.return_value.get_object = AsyncMock(return_value=response)
        with pytest.raises(ObjectSizeLimitError):
            await get_object_bytes_limited("bucket", "file", max_bytes=5)
    response.release.assert_called_once()


@pytest.mark.asyncio
async def test_timeout_releases_response():
    async def iterator(_size):
        yield b"a"
        await asyncio.Event().wait()
    response = MagicMock()
    response.content.iter_chunked = iterator
    with patch("app.core.minio.get_minio") as get_minio:
        get_minio.return_value.get_object = AsyncMock(return_value=response)
        with pytest.raises(TimeoutError):
            await get_object_bytes_limited("bucket", "file", max_bytes=5, timeout_seconds=0.02)
    response.release.assert_called_once()


@pytest.mark.asyncio
async def test_get_object_timeout_is_bounded():
    async def slow(*args):
        await asyncio.Event().wait()
    with patch("app.core.minio.get_minio") as get_minio:
        get_minio.return_value.get_object = AsyncMock(side_effect=slow)
        with pytest.raises(TimeoutError):
            await get_object_bytes_limited("bucket", "file", max_bytes=5, timeout_seconds=0.02)
