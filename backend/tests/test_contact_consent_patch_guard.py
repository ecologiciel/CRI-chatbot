"""General contact updates must not bypass the dedicated consent endpoint."""
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError as PydanticValidationError

from app.core.exceptions import ValidationError
from app.models.enums import OptInStatus
from app.schemas.contact import ContactUpdate
from app.services.contact.service import ContactService


@pytest.mark.parametrize("status", ["opted_in", "opted_out", "pending"])
def test_general_patch_rejects_any_consent_change(status):
    with pytest.raises(PydanticValidationError):
        ContactUpdate(name="fixture", opt_in_status=status)


def test_general_patch_allows_ordinary_updates_and_null_consent():
    assert ContactUpdate(name="fixture", opt_in_status=None).name == "fixture"


@pytest.mark.asyncio
async def test_service_rejects_constructed_consent_payload_before_database_access():
    tenant = MagicMock()
    bypassed_validation = ContactUpdate.model_construct(name="fixture", opt_in_status=OptInStatus.opted_in)
    with pytest.raises(ValidationError):
        await ContactService().update_contact(tenant, uuid.uuid4(), bypassed_validation)
    tenant.db_session.assert_not_called()


@pytest.mark.asyncio
async def test_http_patch_rejects_consent_without_mutating_contact():
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from app.api.v1.contacts import router
    from app.core.rbac import get_current_admin
    from app.core.tenant import get_current_tenant

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_admin] = lambda: SimpleNamespace(role="admin_tenant")
    app.dependency_overrides[get_current_tenant] = lambda: SimpleNamespace(slug="fixture")
    service = MagicMock()
    service.update_contact = AsyncMock()
    with patch("app.api.v1.contacts.get_contact_service", return_value=service):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
            response = await client.patch(f"/contacts/{uuid.uuid4()}", json={"opt_in_status": "opted_out"})
    assert response.status_code == 422
    service.update_contact.assert_not_awaited()
