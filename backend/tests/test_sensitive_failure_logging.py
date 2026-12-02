"""Failure metadata must not serialize sensitive exception text or tracebacks."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.enums import OptInStatus
from app.services.contact.segmentation import SegmentationService


def fake_tenant():
    contact = SimpleNamespace(id=uuid.uuid4(), opt_in_status=OptInStatus.pending)
    result = MagicMock()
    result.scalar_one_or_none.return_value = contact
    session = AsyncMock()
    session.execute.return_value = result
    tenant = MagicMock()
    tenant.slug = "fixture"
    tenant.db_session.return_value.__aenter__ = AsyncMock(return_value=session)
    tenant.db_session.return_value.__aexit__ = AsyncMock(return_value=False)
    return tenant, contact


@pytest.mark.asyncio
async def test_stop_audit_failure_reports_only_exception_type():
    tenant, contact = fake_tenant()
    service = SegmentationService()
    service._logger = MagicMock()
    audit = MagicMock()
    audit.log_action = AsyncMock(side_effect=RuntimeError("fixture-secret-email@example.org"))
    with patch("app.services.audit.service.get_audit_service", return_value=audit):
        assert await service.process_stop_command(tenant, "+212600000001") is True
    call = service._logger.error.call_args
    assert call.kwargs == {"error_type": "RuntimeError"}
    assert "fixture-secret" not in repr(call)


@pytest.mark.asyncio
async def test_learning_enqueue_failure_reports_only_exception_type():
    from app.api.v1.learning import approve_question
    from app.schemas.learning import ApproveRequest

    tenant = SimpleNamespace(slug="fixture")
    admin = SimpleNamespace(sub=str(uuid.uuid4()))
    service = MagicMock()
    service.approve_question = AsyncMock(return_value=object())
    pool = MagicMock()
    pool.enqueue_job = AsyncMock(side_effect=RuntimeError("fixture-secret-url"))
    logger = MagicMock()
    with patch("app.api.v1.learning.get_learning_service", return_value=service), \
         patch("app.api.v1.learning.get_arq_pool", return_value=pool), \
         patch("app.api.v1.learning.logger", logger), \
         patch("app.api.v1.learning.UnansweredQuestionResponse.model_validate", return_value="ok"):
        assert await approve_question(uuid.uuid4(), ApproveRequest(), tenant, admin) == "ok"
    call = logger.warning.call_args
    assert call.kwargs["error_type"] == "RuntimeError"
    assert "exc_info" not in call.kwargs and "fixture-secret" not in repr(call)
