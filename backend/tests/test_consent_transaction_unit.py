"""Unit checks for admin consent and the audit record in the same session."""
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.consent_audit_outbox import ConsentAuditOutbox
from app.models.enums import OptInStatus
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
    result, previous = await ContactService().change_opt_in_status(
        tenant, contact.id, new_status=OptInStatus.opted_in, reason="fixture", admin_id=str(admin)
    )
    assert result is contact and previous == "pending"
    record = session.add.call_args.args[0]
    assert isinstance(record, ConsentAuditOutbox)
    assert record.tenant_slug == "fixture" and record.actor_id == admin
    assert record.contact_id == contact.id and record.details["new_status"] == "opted_in"
    assert session.add.call_count == 1 and session.flush.await_count == 1
    assert session.execute.call_args.args[0]._for_update_arg is not None


@pytest.mark.asyncio
async def test_unchanged_status_does_not_add_audit():
    tenant, contact, session = fixture(OptInStatus.opted_out)
    _, previous = await ContactService().change_opt_in_status(
        tenant, contact.id, new_status=OptInStatus.opted_out, reason="fixture"
    )
    assert previous == "opted_out"
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_failed_flush_does_not_report_success():
    tenant, contact, session = fixture()
    session.flush.side_effect = RuntimeError("synthetic database failure")
    with pytest.raises(RuntimeError):
        await ContactService().change_opt_in_status(
            tenant, contact.id, new_status=OptInStatus.opted_out, reason="fixture"
        )
