"""Tests for ARQ ingestion worker tasks."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.exceptions import IngestionError
from app.core.tenant import TenantContext
from app.models.enums import KBDocumentStatus
from app.services.rag.extractors import ExtractedDocument, PageSpan

TEST_TENANT = TenantContext(
    id=uuid.uuid4(),
    slug="rabat",
    name="CRI Rabat",
    status="active",
    whatsapp_config=None,
)


def _make_doc_orm(
    doc_id: uuid.UUID,
    file_path: str = "kb/abc/guide.pdf",
    title: str = "Guide Investisseur",
    status: KBDocumentStatus = KBDocumentStatus.pending,
) -> MagicMock:
    mock = MagicMock()
    mock.id = doc_id
    mock.file_path = file_path
    mock.title = title
    mock.status = status
    mock.error_message = None
    return mock


def _mock_tenant_session(doc_orm=None):
    """Create a mock for tenant.db_session() context manager."""
    mock_session = AsyncMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=False)

    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = doc_orm
    mock_session.execute = AsyncMock(return_value=mock_result)
    mock_session.commit = AsyncMock()

    return mock_session


def _mock_minio_response(content: bytes = b"Document text content") -> tuple:
    """Create mock MinIO client + response."""
    mock_response = AsyncMock()
    mock_response.read = AsyncMock(return_value=content)
    mock_response.close = MagicMock()
    mock_response.release = AsyncMock()

    mock_minio = MagicMock()
    mock_minio.get_object = AsyncMock(return_value=mock_response)
    return mock_minio


def _mock_authorized_document(doc, content=b"Document text content"):
    @asynccontextmanager
    async def guard(*args):
        yield doc, content
    return guard


class TestIngestDocumentTask:
    @pytest.mark.asyncio
    async def test_worker_refuses_unapproved_remote_extractor(self):
        from types import SimpleNamespace

        from app.workers.ingestion import ingest_document_task

        doc_id = uuid.uuid4()
        doc = _make_doc_orm(doc_id, file_path="kb/file.txt")
        session = _mock_tenant_session(doc)
        service = MagicMock(ingest_document=AsyncMock(return_value=1))
        with (
            patch(
                "app.core.tenant.TenantResolver.from_slug",
                new_callable=AsyncMock,
                return_value=TEST_TENANT,
            ),
            patch.object(TenantContext, "db_session", return_value=session),
            patch(
                "app.core.minio.get_object_bytes", new_callable=AsyncMock, return_value=b"document"
            ),
            patch("app.services.antivirus.scan_document", new_callable=AsyncMock),
            patch("app.services.rag.ingestion.get_ingestion_service", return_value=service),
            patch(
                "app.workers.ingestion.get_settings",
                return_value=SimpleNamespace(extraction_service_url="https://external.example/extract"),
            ),
            patch("app.services.rag.ai_authorization.authorized_document_for_ingestion", _mock_authorized_document(doc, b"document")),
            patch("app.workers.ingestion.extract_document") as local,
            patch("app.workers.ingestion._mark_document_error", AsyncMock()),
        ):
            with pytest.raises(IngestionError):
                await ingest_document_task({}, "rabat", str(doc_id))
        service.ingest_document.assert_not_awaited()
        local.assert_not_called()

    @pytest.mark.asyncio
    async def test_isolated_compose_extractor_is_allowed(self):
        from types import SimpleNamespace
        from app.workers.ingestion import _extract_approved_file

        result = object()
        with (patch("app.workers.ingestion.get_settings", return_value=SimpleNamespace(extraction_service_url="http://extractor:8080")),
              patch("app.workers.ingestion.extract_remotely", new_callable=AsyncMock, return_value=result) as remote):
            assert await _extract_approved_file(b"fixture", "fixture.txt") is result
        remote.assert_awaited_once_with(b"fixture", "fixture.txt", "http://extractor:8080")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("url", ["http://extractor:8080.evil.example", "http://extractor:8080@evil.example", "https://extractor:8080"])
    async def test_lookalike_extractors_are_rejected(self, url):
        from types import SimpleNamespace
        from app.workers.ingestion import _extract_approved_file

        with (patch("app.workers.ingestion.get_settings", return_value=SimpleNamespace(extraction_service_url=url)),
              patch("app.workers.ingestion.extract_remotely", new_callable=AsyncMock) as remote):
            with pytest.raises(IngestionError):
                await _extract_approved_file(b"fixture", "fixture.txt")
        remote.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_recovery_selects_approved_stale_jobs_with_stable_ids(self):
        from app.workers.ingestion import _recover_tenant_documents

        doc_id = uuid.uuid4()
        updated_at = datetime(2026, 1, 1, tzinfo=UTC)
        session = _mock_tenant_session()
        session.execute.return_value.all.return_value = [(doc_id, updated_at)]
        redis = MagicMock()
        redis.enqueue_job = AsyncMock(return_value=object())
        with patch.object(TenantContext, "db_session", return_value=session):
            assert (
                await _recover_tenant_documents(
                    {"redis": redis}, TEST_TENANT, updated_at + timedelta(hours=1)
                )
                == 1
            )
            assert (
                await _recover_tenant_documents(
                    {"redis": redis}, TEST_TENANT, updated_at + timedelta(hours=1)
                )
                == 1
            )
        first, second = redis.enqueue_job.await_args_list
        assert first.kwargs["_job_id"] == second.kwargs["_job_id"]
        assert first.args == ("ingest_document_task", TEST_TENANT.slug, str(doc_id))
        sql = str(session.execute.await_args.args[0])
        assert "validated_at IS NOT NULL" in sql and "expires_at" in sql
        assert "kb_document_ai_grants" in sql and "revoked_at IS NULL" in sql

    @pytest.mark.asyncio
    async def test_ingest_success(self):
        """Ingest task runs full pipeline and returns chunk count."""
        from app.workers.ingestion import ingest_document_task

        doc_id = uuid.uuid4()
        doc_orm = _make_doc_orm(doc_id)
        mock_minio = _mock_minio_response()
        mock_session = _mock_tenant_session(doc_orm)

        mock_service = MagicMock()
        mock_service.ingest_document = AsyncMock(return_value=8)

        with (
            patch(
                "app.core.tenant.TenantResolver.from_slug",
                new_callable=AsyncMock,
                return_value=TEST_TENANT,
            ),
            patch.object(TenantContext, "db_session", return_value=mock_session),
            patch("app.core.minio.get_minio", return_value=mock_minio),
            patch("app.services.rag.ai_authorization.authorized_document_for_ingestion", _mock_authorized_document(doc_orm)),
            patch("app.services.antivirus.scan_document", AsyncMock()),
            patch(
                "app.services.rag.ingestion.get_ingestion_service",
                return_value=mock_service,
            ),
            patch(
                "app.workers.ingestion.extract_document",
                return_value=ExtractedDocument("Extracted text content", (PageSpan(2, 0, 22),)),
            ),
        ):
            result = await ingest_document_task({}, "rabat", str(doc_id))

        assert result["status"] == "ok"
        assert result["chunk_count"] == 8
        mock_service.ingest_document.assert_called_once()
        assert mock_service.ingest_document.await_args.kwargs["pages"] == (PageSpan(2, 0, 22),)

    @pytest.mark.asyncio
    async def test_ingest_document_not_found(self):
        """A deleted document does not cause an endless retry."""
        from app.core.exceptions import ResourceNotFoundError
        from app.workers.ingestion import ingest_document_task

        doc_id = uuid.uuid4()
        mock_session = _mock_tenant_session(doc_orm=None)

        @asynccontextmanager
        async def missing(*args):
            raise ResourceNotFoundError("not found")
            yield

        with (
            patch(
                "app.core.tenant.TenantResolver.from_slug",
                new_callable=AsyncMock,
                return_value=TEST_TENANT,
            ),
            patch.object(TenantContext, "db_session", return_value=mock_session),
            patch("app.services.rag.ai_authorization.authorized_document_for_ingestion", missing),
            patch("app.workers.ingestion._mark_document_error", AsyncMock()),
        ):
            result = await ingest_document_task({}, "rabat", str(doc_id))
        assert result == {"status": "not_found"}

    @pytest.mark.asyncio
    async def test_ingest_extraction_error_raises(self):
        """Ingest task raises when extraction fails."""
        from app.workers.ingestion import ingest_document_task

        doc_id = uuid.uuid4()
        doc_orm = _make_doc_orm(doc_id)
        mock_minio = _mock_minio_response(b"bad content")

        # Two sessions: one for fetch, one for error status update
        mock_session_fetch = _mock_tenant_session(doc_orm)
        mock_session_error = _mock_tenant_session(doc_orm)
        session_calls = iter([mock_session_fetch, mock_session_error])

        def session_factory():
            return next(session_calls)

        with (
            patch(
                "app.core.tenant.TenantResolver.from_slug",
                new_callable=AsyncMock,
                return_value=TEST_TENANT,
            ),
            patch.object(
                TenantContext,
                "db_session",
                side_effect=session_factory,
            ),
            patch("app.core.minio.get_minio", return_value=mock_minio),
            patch("app.services.rag.ai_authorization.authorized_document_for_ingestion", _mock_authorized_document(doc_orm, b"bad content")),
            patch("app.services.antivirus.scan_document", AsyncMock()),
            patch(
                "app.workers.ingestion.extract_document",
                side_effect=IngestionError("Extraction failed"),
            ),
            pytest.raises(IngestionError),
        ):
            await ingest_document_task({}, "rabat", str(doc_id))


class TestReindexDocumentTask:
    @pytest.mark.asyncio
    async def test_error_handler_preserves_revoked_status(self):
        from app.workers.ingestion import _mark_document_error

        doc_id = uuid.uuid4()
        document = _make_doc_orm(doc_id, status=KBDocumentStatus.rejected)
        session = _mock_tenant_session(document)
        with (
            patch(
                "app.core.tenant.TenantResolver.from_slug",
                new_callable=AsyncMock,
                return_value=TEST_TENANT,
            ),
            patch.object(TenantContext, "db_session", return_value=session),
        ):
            await _mark_document_error("rabat", doc_id)
        assert document.status == KBDocumentStatus.rejected
        assert "FOR UPDATE" in str(session.execute.await_args.args[0])

    @pytest.mark.asyncio
    async def test_extraction_failure_sets_error_without_reindexing(self):
        from app.workers.ingestion import reindex_document_task

        doc_id = uuid.uuid4()
        document = _make_doc_orm(doc_id)
        session = _mock_tenant_session(document)
        service = MagicMock()
        service.reindex_document = AsyncMock()
        with (
            patch(
                "app.core.tenant.TenantResolver.from_slug",
                new_callable=AsyncMock,
                return_value=TEST_TENANT,
            ),
            patch.object(TenantContext, "db_session", return_value=session),
            patch(
                "app.core.minio.get_object_bytes", new_callable=AsyncMock, return_value=b"invalid"
            ),
            patch("app.services.rag.ai_authorization.authorized_document_for_ingestion", _mock_authorized_document(document, b"invalid")),
            patch("app.services.antivirus.scan_document", AsyncMock()),
            patch("app.services.rag.ingestion.get_ingestion_service", return_value=service),
            patch(
                "app.workers.ingestion.extract_document",
                side_effect=IngestionError("sensitive detail"),
            ),
            pytest.raises(IngestionError) as caught,
        ):
            await reindex_document_task({}, "rabat", str(doc_id))

        import traceback
        assert "sensitive detail" not in "".join(traceback.format_exception(caught.value))
        assert document.status == KBDocumentStatus.error
        assert "sensitive detail" not in document.error_message
        service.reindex_document.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reindex_success(self):
        """Reindex task runs full pipeline and returns chunk count."""
        from app.workers.ingestion import reindex_document_task

        doc_id = uuid.uuid4()
        doc_orm = _make_doc_orm(doc_id, status=KBDocumentStatus.indexed)
        mock_minio = _mock_minio_response()
        mock_session = _mock_tenant_session(doc_orm)

        mock_service = MagicMock()
        mock_service.reindex_document = AsyncMock(return_value=12)

        with (
            patch(
                "app.core.tenant.TenantResolver.from_slug",
                new_callable=AsyncMock,
                return_value=TEST_TENANT,
            ),
            patch.object(TenantContext, "db_session", return_value=mock_session),
            patch("app.core.minio.get_minio", return_value=mock_minio),
            patch("app.services.rag.ai_authorization.authorized_document_for_ingestion", _mock_authorized_document(doc_orm)),
            patch("app.services.antivirus.scan_document", AsyncMock()),
            patch(
                "app.services.rag.ingestion.get_ingestion_service",
                return_value=mock_service,
            ),
            patch(
                "app.workers.ingestion.extract_document",
                return_value=ExtractedDocument("Reindexed text", (PageSpan(3, 0, 14),)),
            ),
        ):
            result = await reindex_document_task({}, "rabat", str(doc_id))

        assert result["status"] == "ok"
        assert result["chunk_count"] == 12
        mock_service.reindex_document.assert_called_once()
        assert mock_service.reindex_document.await_args.kwargs["pages"] == (PageSpan(3, 0, 14),)


@pytest.mark.asyncio
@pytest.mark.parametrize("task_name", ["ingest_document_task", "reindex_document_task"])
async def test_antivirus_failure_prevents_extraction(task_name):
    import app.workers.ingestion as worker
    from app.services.antivirus import MalwareDetectedError

    doc_id = uuid.uuid4()
    doc = _make_doc_orm(doc_id)
    session = _mock_tenant_session(doc)
    with (
        patch(
            "app.core.tenant.TenantResolver.from_slug",
            new_callable=AsyncMock,
            return_value=TEST_TENANT,
        ),
        patch.object(TenantContext, "db_session", return_value=session),
        patch("app.core.minio.get_object_bytes", new_callable=AsyncMock, return_value=b"malicious"),
        patch("app.services.rag.ai_authorization.authorized_document_for_ingestion", _mock_authorized_document(doc, b"malicious")),
        patch(
            "app.services.antivirus.scan_document",
            new_callable=AsyncMock,
            side_effect=MalwareDetectedError("blocked"),
        ),
        patch("app.workers.ingestion.extract_document") as extract,
        patch("app.workers.ingestion._mark_document_error", new_callable=AsyncMock) as mark,
        pytest.raises(MalwareDetectedError),
    ):
        await getattr(worker, task_name)({}, "rabat", str(doc_id))
    extract.assert_not_called()
    mark.assert_awaited_once_with("rabat", doc_id, threat=True)


@pytest.mark.asyncio
async def test_detected_threat_rejects_previously_indexed_document():
    from app.core.ingestion_errors import MALWARE, public_ingestion_error
    from app.workers.ingestion import _mark_document_error

    doc_id = uuid.uuid4()
    doc = _make_doc_orm(doc_id, status=KBDocumentStatus.indexed)
    doc.active_index_version = 1
    doc.chunk_count = 3
    session = _mock_tenant_session(doc)
    with (
        patch(
            "app.core.tenant.TenantResolver.from_slug",
            new_callable=AsyncMock,
            return_value=TEST_TENANT,
        ),
        patch.object(TenantContext, "db_session", return_value=session),
    ):
        await _mark_document_error("rabat", doc_id, threat=True)
    assert doc.status == KBDocumentStatus.rejected
    assert doc.active_index_version is None
    assert doc.chunk_count == 0
    assert public_ingestion_error(doc.error_message) == MALWARE
