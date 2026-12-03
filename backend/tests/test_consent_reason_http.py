"""Exercise endpoint role gate and cache headers with synthetic dependencies."""
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from app.api.v1.contacts import router
from app.core.exceptions import AuthorizationError
from app.core.rbac import get_current_admin
from app.core.tenant import get_current_tenant


@pytest.mark.asyncio
async def test_reason_endpoint_role_gate_and_no_store():
    app = FastAPI()
    app.include_router(router)
    role = {"value": "viewer"}
    actor_id, tenant_id = uuid.uuid4(), uuid.uuid4()
    app.dependency_overrides[get_current_admin] = lambda: SimpleNamespace(sub=str(actor_id), role=role["value"])
    app.dependency_overrides[get_current_tenant] = lambda: SimpleNamespace(id=tenant_id, slug="fixture")

    @app.exception_handler(AuthorizationError)
    async def denied(_request: Request, _error: AuthorizationError):
        return JSONResponse({"detail": "forbidden"}, status_code=403)

    read = AsyncMock(return_value="fixture reason")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
        path = f"/contacts/{uuid.uuid4()}/consent-audits/{uuid.uuid4()}/reason"
        with patch("app.api.v1.contacts.read_consent_reason", read):
            denied_response = await client.get(path)
            assert denied_response.status_code == 403
            read.assert_not_awaited()
            role["value"] = "admin_tenant"
            accepted_response = await client.get(path)
            assert accepted_response.status_code == 200
            assert accepted_response.json() == {"reason": "fixture reason"}
            assert accepted_response.headers["cache-control"] == "no-store"
            assert read.await_args.args[0].id == tenant_id


@pytest.mark.asyncio
async def test_consent_list_role_gate_and_no_store():
    app = FastAPI()
    app.include_router(router)
    role = {"value": "viewer"}
    tenant_id = uuid.uuid4()
    app.dependency_overrides[get_current_admin] = lambda: SimpleNamespace(sub=str(uuid.uuid4()), role=role["value"])
    app.dependency_overrides[get_current_tenant] = lambda: SimpleNamespace(id=tenant_id, slug="fixture")

    @app.exception_handler(AuthorizationError)
    async def denied(_request: Request, _error: AuthorizationError):
        return JSONResponse({"detail": "forbidden"}, status_code=403)

    listing = AsyncMock(return_value={"items": [], "truncated": False})
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
        path = f"/contacts/{uuid.uuid4()}/consent-audits"
        with patch("app.api.v1.contacts.list_consent_audits", listing):
            assert (await client.get(path)).status_code == 403
            listing.assert_not_awaited()
            role["value"] = "admin_tenant"
            response = await client.get(path)
            assert response.status_code == 200
            assert response.json() == {"items": [], "truncated": False}
            assert response.headers["cache-control"] == "no-store"
            assert listing.await_args.args[0].id == tenant_id
