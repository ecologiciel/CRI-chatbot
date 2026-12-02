"""Run the actual worker image on an isolated, synthetic fixture queue only."""
import asyncio
import os
from unittest.mock import AsyncMock, MagicMock, patch

from arq import create_pool
from arq.connections import RedisSettings
from arq.worker import Worker
from miniopy_async import Minio
from qdrant_client import AsyncQdrantClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.services.rag.ingestion import IngestionService
from app.workers.ingestion import ingest_document_task


async def main():
    # Fixed fixture hostnames and credentials ensure no production resources are addressed.
    engine = create_async_engine("postgresql+asyncpg://fixture:fixture-pass@fixture-db:5432/ragtest_kb")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    queue = await create_pool(RedisSettings(host="fixture-redis", port=6379))
    qdrant = AsyncQdrantClient(url="http://fixture-qdrant:6333")
    storage = Minio("fixture-minio:9000", access_key="fixtureuser", secret_key="fixture-pass", secure=False)
    embedding = AsyncMock()
    embedding.embed_batch.side_effect = lambda texts, tenant: [[0.1] * 768 for _ in texts]
    try:
        async def wait_for_jobs_and_collections():
            while True:
                jobs = await queue.queued_jobs()
                if len(jobs) == 2:
                    names = {c.name for c in (await qdrant.get_collections()).collections}
                    if {f"kb_{job.args[0]}" for job in jobs} <= names:
                        return
                await asyncio.sleep(0.2)
        await asyncio.wait_for(wait_for_jobs_and_collections(), timeout=50)
        with patch("app.core.tenant.get_session_factory", return_value=factory), \
             patch("app.core.tenant_lifecycle.get_session_factory", return_value=factory), \
             patch("app.core.minio.get_minio", return_value=storage), \
             patch("app.services.rag.ingestion.get_qdrant", return_value=qdrant), \
             patch("app.services.rag.ingestion.get_embedding_service", return_value=embedding), \
             patch("app.services.rag.ingestion.get_gemini_service", return_value=AsyncMock()), \
             patch("app.services.antivirus.scan_document", AsyncMock()), \
             patch("app.workers.ingestion.get_settings", return_value=MagicMock(extraction_service_url="")):
            service = IngestionService()
            service._enrich_metadata = AsyncMock(side_effect=lambda texts, tenant: [{} for _ in texts])
            with patch("app.services.rag.ingestion.get_ingestion_service", return_value=service):
                worker = Worker([ingest_document_task], redis_pool=queue, burst=True,
                                handle_signals=False, poll_delay=0.01)
                await worker.async_run()
                assert worker.jobs_complete == 2 and worker.jobs_failed == 0
                if os.getenv("TEST_FIXTURE_BOOTSTRAP") == "1":
                    async def wait_for_bootstrap():
                        while True:
                            if await queue.get("fixture:bootstrap-ready"):
                                jobs = await queue.queued_jobs()
                                if len(jobs) == 1 and jobs[0].args[0] == "onssa":
                                    return
                            await asyncio.sleep(0.2)
                    await asyncio.wait_for(wait_for_bootstrap(), timeout=75)
                    second_worker = Worker([ingest_document_task], redis_pool=queue, burst=True,
                                           handle_signals=False, poll_delay=0.01)
                    await second_worker.async_run()
                    assert second_worker.jobs_complete == 1 and second_worker.jobs_failed == 0
                    print("EXTERNAL_WORKER_COMPLETED_BOOTSTRAP")
        print("EXTERNAL_WORKER_COMPLETED_TWO_JOBS")
    finally:
        await queue.aclose()
        await qdrant.close()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
