"""Worker boundary tests; database locking is covered on PostgreSQL separately."""

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.exceptions import IngestionError, ValidationError
from app.core.tenant import TenantContext
from app.services.rag.extractors import ExtractedDocument
from app.workers.ingestion import ingest_document_task, reindex_document_task

TENANT = TenantContext(uuid.uuid4(), "fixture", "Fixture", "active", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("task", [ingest_document_task, reindex_document_task])
async def test_worker_never_extracts_or_sends_when_guard_denies(task):
    @asynccontextmanager
    async def deny(*args):
        raise ValidationError("not authorized")
        yield

    service = MagicMock(ingest_document=AsyncMock(), reindex_document=AsyncMock())
    with patch("app.core.tenant.TenantResolver.from_slug", AsyncMock(return_value=TENANT)), \
         patch("app.services.rag.ai_authorization.authorized_document_for_ingestion", deny), \
         patch("app.services.rag.ingestion.get_ingestion_service", return_value=service), \
         patch("app.workers.ingestion.extract_document") as extract, \
         patch("app.workers.ingestion._mark_document_error", AsyncMock()):
        with pytest.raises(IngestionError):
            await task({}, TENANT.slug, str(uuid.uuid4()))
    extract.assert_not_called()
    service.ingest_document.assert_not_awaited()
    service.reindex_document.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("task", [ingest_document_task, reindex_document_task])
async def test_authorized_worker_keeps_guard_until_service_returns(task):
    state = {"inside": False}
    @asynccontextmanager
    async def allow(*args):
        state["inside"] = True
        try:
            yield SimpleNamespace(file_path="kb/file.txt", title="Fixture"), b"fixture"
        finally:
            state["inside"] = False

    async def process(*args, **kwargs):
        assert state["inside"]
        return 1
    service = MagicMock(ingest_document=AsyncMock(side_effect=process), reindex_document=AsyncMock(side_effect=process))
    with patch("app.core.tenant.TenantResolver.from_slug", AsyncMock(return_value=TENANT)), \
         patch("app.services.rag.ai_authorization.authorized_document_for_ingestion", allow), \
         patch("app.services.antivirus.scan_document", AsyncMock()), \
         patch("app.services.rag.ingestion.get_ingestion_service", return_value=service), \
         patch("app.workers.ingestion.extract_document", return_value=ExtractedDocument("fixture")), \
         patch("app.workers.ingestion.get_settings", return_value=SimpleNamespace(extraction_service_url=None)):
        assert (await task({}, TENANT.slug, str(uuid.uuid4())))["status"] == "ok"
    assert not state["inside"]


@pytest.mark.asyncio
async def test_remote_extractor_is_not_called_under_gemini_only_grant():
    @asynccontextmanager
    async def allow(*args):
        yield SimpleNamespace(file_path="kb/file.txt", title="Fixture"), b"fixture"
    service = MagicMock(ingest_document=AsyncMock())
    with patch("app.core.tenant.TenantResolver.from_slug", AsyncMock(return_value=TENANT)), \
         patch("app.services.rag.ai_authorization.authorized_document_for_ingestion", allow), \
         patch("app.services.antivirus.scan_document", AsyncMock()), \
         patch("app.services.rag.ingestion.get_ingestion_service", return_value=service), \
         patch("app.workers.ingestion.get_settings", return_value=SimpleNamespace(extraction_service_url="http://other")), \
         patch("app.workers.ingestion._mark_document_error", AsyncMock()):
        with pytest.raises(IngestionError):
            await ingest_document_task({}, TENANT.slug, str(uuid.uuid4()))
    service.ingest_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_ingestion_without_guard_is_refused_before_processing():
    from app.services.rag.ingestion import IngestionService

    service = object.__new__(IngestionService)
    with patch.object(service, "_ingest_locked", new_callable=AsyncMock) as process:
        with pytest.raises(ValidationError):
            await service.ingest_document(TENANT, uuid.uuid4(), "fixture", "Fixture")
    process.assert_not_awaited()
