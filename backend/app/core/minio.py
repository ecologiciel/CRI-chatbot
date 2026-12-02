"""Async MinIO (S3-compatible) client.

All operations MUST target tenant's bucket: cri-{tenant.slug}
"""

import asyncio

import aiohttp
from miniopy_async import Minio

from app.core.config import get_settings

_minio: Minio | None = None


def init_minio() -> Minio:
    """Initialize MinIO client."""
    global _minio  # noqa: PLW0603
    settings = get_settings()
    _minio = Minio(
        endpoint=settings.minio_endpoint,
        access_key=settings.minio_root_user,
        secret_key=settings.minio_root_password,
        secure=settings.minio_use_ssl,
    )
    return _minio


def get_minio() -> Minio:
    """Get the MinIO client."""
    if _minio is None:
        raise RuntimeError("MinIO not initialized. Call init_minio() in app lifespan.")
    return _minio


async def get_object_bytes(bucket_name: str, object_name: str) -> bytes:
    """Read an object while owning the aiohttp session required by miniopy_async."""
    async with aiohttp.ClientSession() as session:
        response = await get_minio().get_object(bucket_name, object_name, session)
        try:
            return await response.read()
        finally:
            response.release()


class ObjectSizeLimitError(Exception):
    """Object exceeds a caller-supplied byte limit."""


async def get_object_bytes_limited(
    bucket_name: str, object_name: str, *, max_bytes: int, timeout_seconds: float = 30.0,
) -> bytes:
    """Read a bounded stream and release the response on success or failure."""
    if max_bytes <= 0 or timeout_seconds <= 0:
        raise ValueError("Read limit and timeout must be positive")
    async with asyncio.timeout(timeout_seconds), aiohttp.ClientSession() as session:
        response = await get_minio().get_object(bucket_name, object_name, session)
        try:
            result = bytearray()
            async for chunk in response.content.iter_chunked(min(max_bytes + 1, 65536)):
                if len(chunk) > max_bytes - len(result):
                    raise ObjectSizeLimitError("Object exceeds read limit")
                result.extend(chunk)
            return bytes(result)
        finally:
            response.release()
