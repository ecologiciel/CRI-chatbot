"""Unit checks for admin consent and the audit record in the same session."""
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.consent_audit_outbox import ConsentAuditOutbox
from app.models.enums import OptInStatus
from app.core.exceptions import CRIDecryptionError
from app.services.crypto.versioned_envelope import VersionedEnvelope
from app.services.contact.service import ContactService


def fixture(status=OptInStatus.pending):
    contact = SimpleNamespace(id=uuid.uuid4(), opt_in_status=status)
    response = MagicMock()
    response.scalar_one_or_none.return_value = contact
    session = AsyncMock()
    session.add = MagicMock()
    session.execute.return_value = response
    tenant = MagicMock(slug="fixture")
    tenant.slug = "fixture"
    tenant.db_session.return_value.__aenter__ = AsyncMock(return_value=session)
    tenant.db_session.return_value.__aexit__ = AsyncMock(return_value=False)
    return tenant, contact, session


@pytest.mark.asyncio
async def test_admin_change_adds_audit_before_same_session_flush():
    tenant, contact, session = fixture()
    admin = uuid.uuid4()
    cipher = MagicMock()
    cipher.encrypt = AsyncMock(return_value=VersionedEnvelope(version=2, ciphertext="encrypted-fixture"))
    with patch("app.services.contact.service.get_consent_reason_cipher", return_value=cipher):
        result, previous, reason_status = await ContactService().change_opt_in_status(
            tenant, contact.id, new_status=OptInStatus.opted_in, reason="private fixture", admin_id=str(admin)
        )
    assert result is contact and previous == "pending" and reason_status == "encrypted"
    record = session.add.call_args.args[0]
    assert isinstance(record, ConsentAuditOutbox)
    assert record.tenant_slug == "fixture" and record.actor_id == admin
    assert record.contact_id == contact.id and record.details["new_status"] == "opted_in"
    assert "reason" not in record.details and record.reason_ciphertext == "encrypted-fixture"
    assert record.reason_key_version == 2 and record.reason_state == "encrypted"
    assert session.add.call_count == 1 and session.flush.await_count == 1
    assert session.execute.call_args.args[0]._for_update_arg is not None


@pytest.mark.asyncio
async def test_unchanged_status_does_not_add_audit():
    tenant, contact, session = fixture(OptInStatus.opted_out)
    _, previous, reason_status = await ContactService().change_opt_in_status(
        tenant, contact.id, new_status=OptInStatus.opted_out, reason="fixture"
    )
    assert previous == "opted_out" and reason_status == "not_recorded_no_change"
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_failed_flush_does_not_report_success():
    tenant, contact, session = fixture()
    session.flush.side_effect = RuntimeError("synthetic database failure")
    with pytest.raises(RuntimeError):
        await ContactService().change_opt_in_status(
            tenant, contact.id, new_status=OptInStatus.opted_out, reason="fixture"
        )


@pytest.mark.asyncio
async def test_key_failure_keeps_opt_out_without_storing_reason():
    tenant, contact, session = fixture(OptInStatus.opted_in)
    cipher = MagicMock()
    cipher.encrypt = AsyncMock(side_effect=CRIDecryptionError("fixture private reason"))
    with patch("app.services.contact.service.get_consent_reason_cipher", return_value=cipher):
        result, previous, reason_status = await ContactService().change_opt_in_status(
            tenant, contact.id, new_status=OptInStatus.opted_out, reason="fixture private reason"
        )
    event = session.add.call_args.args[0]
    assert result.opt_in_status == OptInStatus.opted_out and previous == "opted_in"
    assert reason_status == "key_unavailable" and event.reason_state == "key_unavailable"
    assert event.reason_ciphertext is None and event.reason_key_version is None
    assert "fixture private reason" not in repr(event.details)


@pytest.mark.asyncio
async def test_key_failure_prevents_opt_in():
    tenant, contact, session = fixture(OptInStatus.opted_out)
    cipher = MagicMock()
    cipher.encrypt = AsyncMock(side_effect=CRIDecryptionError("fixture private reason"))
    with patch("app.services.contact.service.get_consent_reason_cipher", return_value=cipher):
        with pytest.raises(CRIDecryptionError):
            await ContactService().change_opt_in_status(
                tenant, contact.id, new_status=OptInStatus.opted_in, reason="fixture private reason"
            )
    assert contact.opt_in_status == OptInStatus.opted_out
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_api_reports_when_opt_out_reason_was_not_retained():
    from fastapi.responses import Response
    from app.api.v1.contacts import change_opt_in_status
    from app.schemas.contacts_extended import OptInChangeRequest

    contact = SimpleNamespace(opt_in_status=OptInStatus.opted_out, updated_at=datetime.now(UTC))
    service = MagicMock()
    service.change_opt_in_status = AsyncMock(return_value=(contact, "opted_in", "key_unavailable"))
    request = OptInChangeRequest(new_status=OptInStatus.opted_out, reason="fixture")
    http_response = Response()
    with patch("app.api.v1.contacts.get_contact_service", return_value=service):
        response = await change_opt_in_status(uuid.uuid4(), request, http_response, SimpleNamespace(), SimpleNamespace(sub=str(uuid.uuid4())))
    assert response.new_status == OptInStatus.opted_out
    assert response.audit_reason_status == "key_unavailable"
    assert http_response.headers["cache-control"] == "no-store"


def test_reason_cannot_be_only_whitespace():
    from pydantic import ValidationError
    from app.schemas.contacts_extended import OptInChangeRequest

    with pytest.raises(ValidationError):
        OptInChangeRequest(new_status="opted_out", reason="  \n  ")
    assert OptInChangeRequest(new_status="opted_out", reason="  demande  ").reason == "demande"
