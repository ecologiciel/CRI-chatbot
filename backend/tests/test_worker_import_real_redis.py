"""Cutover refuses a real legacy ARQ job without consuming it."""

import os
import uuid

import pytest
from arq.connections import RedisSettings, create_pool
from arq.constants import job_key_prefix

from app.core.arq import DOSSIER_IMPORT_QUEUE
from app.workers.import_dossier import assert_durable_queue_ready


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_IMPORT_ARQ") != "1", reason="requires isolated Redis fixture")
async def test_real_queue_legacy_job_is_preserved_during_cutover():
    redis = await create_pool(
        RedisSettings(host="127.0.0.1", port=16389, password="fixture-redis-2026")
    )
    job_id = f"fixture-legacy-{uuid.uuid4().hex}"
    try:
        job = await redis.enqueue_job(
            "task_import_dossier",
            "imports/pending/fixture.csv",
            None,
            "fixture",
            _queue_name=DOSSIER_IMPORT_QUEUE,
            _job_id=job_id,
        )
        assert job is not None
        with pytest.raises(RuntimeError, match="reconciliation"):
            await assert_durable_queue_ready(redis)
        assert await redis.zscore(DOSSIER_IMPORT_QUEUE, job_id) is not None
        assert await redis.exists(job_key_prefix + job_id)
    finally:
        await redis.zrem(DOSSIER_IMPORT_QUEUE, job_id)
        await redis.delete(job_key_prefix + job_id)
        await redis.aclose()
