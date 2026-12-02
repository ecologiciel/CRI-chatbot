"""Read actual fixture MinIO streams without contacting production storage."""

import io
import os
import uuid
from unittest.mock import patch

import pytest
from miniopy_async import Minio

from app.core.minio import ObjectSizeLimitError, get_object_bytes_limited


@pytest.mark.asyncio
async def test_real_minio_stream_is_bounded():
    endpoint = os.getenv("TEST_BOUNDED_MINIO_ENDPOINT")
    if not endpoint:
        pytest.skip("requires isolated MinIO")
    if endpoint != "fixture-minio:9000":
        raise RuntimeError("Refusing non-fixture MinIO")
    client = Minio(endpoint, access_key="fixtureuser", secret_key="fixture-pass", secure=False)
    bucket = "bounded-" + uuid.uuid4().hex
    await client.make_bucket(bucket)
    try:
        data = b"x" * 100_000
        await client.put_object(bucket, "fixture", io.BytesIO(data), len(data))
        with patch("app.core.minio.get_minio", return_value=client):
            assert await get_object_bytes_limited(bucket, "fixture", max_bytes=len(data)) == data
            with pytest.raises(ObjectSizeLimitError):
                await get_object_bytes_limited(bucket, "fixture", max_bytes=len(data) - 1)
    finally:
        await client.remove_object(bucket, "fixture")
        await client.remove_bucket(bucket)
