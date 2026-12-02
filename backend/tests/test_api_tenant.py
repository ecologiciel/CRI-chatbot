"""Tests for tenant CRUD API endpoints (/api/v1/tenants/).

Uses httpx AsyncClient with dependency overrides for RBAC
and patched services for provisioning/DB operations.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.exceptions import DuplicateTenantError
from app.core.rbac import get_current_admin
from app.main import app
from app.models.enums import AdminRole, TenantStatus
from app.schemas.auth import AdminTokenPayload

# --- Factories ---


def _make_super_admin_payload(**overrides) -> AdminTokenPayload:
    """Create a super_admin token payload."""
    defaults = {
        "sub": str(uuid.uuid4()),
        "role": AdminRole.super_admin.value,
        "tenant_id": None,
        "exp": 9999999999,
        "iat": 1700000000,
        "jti": str(uuid.uuid4()),
        "type": "access",
    }
    defaults.update(overrides)
    return AdminTokenPayload(**defaults)


def _make_tenant_admin_payload(
    tenant_id: uuid.UUID | None = None, **overrides
) -> AdminTokenPayload:
    """Create an admin_tenant token payload."""
    defaults = {
        "sub": str(uuid.uuid4()),
        "role": AdminRole.admin_tenant.value,
        "tenant_id": str(tenant_id or uuid.uuid4()),
        "exp": 9999999999,
        "iat": 1700000000,
        "jti": str(uuid.uuid4()),
        "type": "access",
    }
    defaults.update(overrides)
    return AdminTokenPayload(**defaults)


def _make_tenant_orm(**overrides) -> MagicMock:
    """Create a mock Tenant ORM object."""
    defaults = {
        "id": uuid.uuid4(),
        "name": "CRI Rabat-Salé-Kénitra",
        "slug": "rabat",
        "region": "Rabat-Salé-Kénitra",
        "logo_url": None,
        "accent_color": None,
        "public_config": {},
        "is_demo": False,
        "conversation_retention_days": 90,
        "whatsapp_config": {
            "phone_number_id": "123456",
            "access_token": "secret-token",
            "verify_token": "verify-secret",
            "business_account_id": "biz-123",
            "custom_secret": "other-secret-value",
        },
        "status": TenantStatus.active,
        "max_contacts": 20000,
        "max_messages_per_year": 100000,
        "max_admins": 10,
        "created_at": datetime(2025, 1, 1, tzinfo=UTC),
        "updated_at": datetime(2025, 1, 1, tzinfo=UTC),
    }
    defaults.update(overrides)
    mock = MagicMock()
    for key, value in defaults.items():
        setattr(mock, key, value)
    return mock


def _mock_session_factory(result_value=None, scalar_value=None, scalars_value=None):
    """Create a mock session factory for tenant DB queries.

    Args:
        result_value: Value for result.scalar_one_or_none()
        scalar_value: Value for result.scalar_one()
        scalars_value: List for result.scalars().all()
    """
    mock_session = AsyncMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=False)

    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = result_value
    mock_result.scalar_one.return_value = scalar_value or result_value

    if scalars_value is not None:
        mock_scalars = MagicMock()
        mock_scalars.all.return_value = scalars_value
        mock_result.scalars.return_value = mock_scalars

    mock_session.execute = AsyncMock(return_value=mock_result)
    mock_session.commit = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.refresh = AsyncMock()

    mock_factory = MagicMock(return_value=mock_session)
    return mock_factory, mock_session


# --- Create tenant tests ---


class TestCreateTenantEndpoint:
    @pytest.mark.asyncio
    async def test_create_tenant_super_admin(self):
        """POST /tenants/ as super_admin returns 201."""
        payload = _make_super_admin_payload()
        tenant_orm = _make_tenant_orm()

        app.dependency_overrides[get_current_admin] = lambda: payload

        try:
            with patch("app.api.v1.tenant.TenantProvisioningService") as MockService:
                MockService.return_value.provision_tenant = AsyncMock(return_value=tenant_orm)

                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    response = await client.post(
                        "/api/v1/tenants/",
                        json={
                            "name": "CRI Rabat-Salé-Kénitra",
                            "slug": "rabat",
                            "region": "Rabat-Salé-Kénitra",
                        },
                        headers={"Authorization": "Bearer mock-token"},
                    )
        finally:
            app.dependency_overrides.pop(get_current_admin, None)

        assert response.status_code == 201
        data = response.json()
        assert data["name"] == "CRI Rabat-Salé-Kénitra"
        assert data["slug"] == "rabat"
        assert data["status"] == "active"
        # Channel identifiers are returned; all credentials are write-only.
        assert "whatsapp_config" in data
        assert data["whatsapp_config"] == {"phone_number_id": "123456", "business_account_id": "biz-123"}
        assert "secret-token" not in response.text
        assert "verify-secret" not in response.text
        assert "other-secret-value" not in response.text

    @pytest.mark.asyncio
    async def test_create_tenant_non_super_admin_forbidden(self):
        """POST /tenants/ as admin_tenant returns 403."""
        payload = _make_tenant_admin_payload()
        app.dependency_overrides[get_current_admin] = lambda: payload

        try:
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                response = await client.post(
                    "/api/v1/tenants/",
                    json={
                        "name": "CRI Test",
                        "slug": "test-slug",
                        "region": "Test Region",
                    },
                    headers={"Authorization": "Bearer mock-token"},
                )
        finally:
            app.dependency_overrides.pop(get_current_admin, None)

        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_create_tenant_duplicate_slug(self):
        """POST /tenants/ with existing slug returns 409."""
        payload = _make_super_admin_payload()
        app.dependency_overrides[get_current_admin] = lambda: payload

        try:
            with patch("app.api.v1.tenant.TenantProvisioningService") as MockService:
                MockService.return_value.provision_tenant = AsyncMock(
                    side_effect=DuplicateTenantError("rabat")
                )

                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    response = await client.post(
                        "/api/v1/tenants/",
                        json={
                            "name": "CRI Duplicate",
                            "slug": "rabat",
                            "region": "Duplicate Region",
                        },
                        headers={"Authorization": "Bearer mock-token"},
                    )
        finally:
            app.dependency_overrides.pop(get_current_admin, None)

        assert response.status_code == 409
        assert "rabat" in response.json()["message"]

    @pytest.mark.asyncio
    async def test_create_tenant_unauthenticated(self):
        """POST /tenants/ without token returns 401."""
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.post(
                "/api/v1/tenants/",
                json={
                    "name": "CRI Test",
                    "slug": "test-slug",
                    "region": "Test Region",
                },
            )

        assert response.status_code == 401


# --- List tenants tests ---


class TestListTenantsEndpoint:
    @pytest.mark.asyncio
    async def test_list_tenants_paginated(self):
        """GET /tenants/ as super_admin returns paginated list."""
        payload = _make_super_admin_payload()
        tenant1 = _make_tenant_orm(slug="rabat")
        tenant2 = _make_tenant_orm(slug="tanger")

        app.dependency_overrides[get_current_admin] = lambda: payload

        # Need two mock results: one for count, one for data query
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        # First call returns count, second call returns tenants
        count_result = MagicMock()
        count_result.scalar_one.return_value = 2

        data_result = MagicMock()
        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [tenant1, tenant2]
        data_result.scalars.return_value = mock_scalars

        mock_session.execute = AsyncMock(side_effect=[count_result, data_result])
        mock_factory = MagicMock(return_value=mock_session)

        try:
            with patch(
                "app.api.v1.tenant.get_session_factory",
                return_value=mock_factory,
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    response = await client.get(
                        "/api/v1/tenants/?page=1&page_size=10",
                        headers={"Authorization": "Bearer mock-token"},
                    )
        finally:
            app.dependency_overrides.pop(get_current_admin, None)

        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 2
        assert data["page"] == 1
        assert data["page_size"] == 10
        assert len(data["items"]) == 2
        # TenantResponse — no whatsapp_config
        assert "whatsapp_config" not in data["items"][0]

    @pytest.mark.asyncio
    async def test_list_tenants_non_super_admin_forbidden(self):
        """GET /tenants/ as viewer returns 403."""
        payload = _make_tenant_admin_payload()
        payload_viewer = AdminTokenPayload(
            sub=payload.sub,
            role=AdminRole.viewer.value,
            tenant_id=payload.tenant_id,
            exp=payload.exp,
            iat=payload.iat,
            jti=payload.jti,
            type="access",
        )
        app.dependency_overrides[get_current_admin] = lambda: payload_viewer

        try:
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                response = await client.get(
                    "/api/v1/tenants/",
                    headers={"Authorization": "Bearer mock-token"},
                )
        finally:
            app.dependency_overrides.pop(get_current_admin, None)

        assert response.status_code == 403


# --- Get tenant tests ---


class TestGetTenantEndpoint:
    @pytest.mark.asyncio
    async def test_get_tenant_super_admin(self):
        """GET /tenants/{id} as super_admin returns TenantAdminResponse with whatsapp_config."""
        tenant_id = uuid.uuid4()
        payload = _make_super_admin_payload()
        tenant_orm = _make_tenant_orm(id=tenant_id)

        app.dependency_overrides[get_current_admin] = lambda: payload

        mock_factory, _ = _mock_session_factory(result_value=tenant_orm)

        try:
            with patch(
                "app.api.v1.tenant.get_session_factory",
                return_value=mock_factory,
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    response = await client.get(
                        f"/api/v1/tenants/{tenant_id}",
                        headers={"Authorization": "Bearer mock-token"},
                    )
        finally:
            app.dependency_overrides.pop(get_current_admin, None)

        assert response.status_code == 200
        data = response.json()
        assert data["slug"] == "rabat"
        # Super-admin responses never include any credential or unknown key.
        assert "whatsapp_config" in data
        assert data["whatsapp_config"]["phone_number_id"] == "123456"
        assert set(data["whatsapp_config"]) == {"phone_number_id", "business_account_id"}
        assert "secret-token" not in response.text
        assert "verify-secret" not in response.text
        assert "other-secret-value" not in response.text

    @pytest.mark.asyncio
    async def test_get_tenant_own_admin(self):
        """GET /tenants/{id} as admin_tenant of that tenant returns TenantResponse (no secrets)."""
        tenant_id = uuid.uuid4()
        payload = _make_tenant_admin_payload(tenant_id=tenant_id)
        tenant_orm = _make_tenant_orm(id=tenant_id)

        app.dependency_overrides[get_current_admin] = lambda: payload

        mock_factory, _ = _mock_session_factory(result_value=tenant_orm)

        try:
            with patch(
                "app.api.v1.tenant.get_session_factory",
                return_value=mock_factory,
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    response = await client.get(
                        f"/api/v1/tenants/{tenant_id}",
                        headers={"Authorization": "Bearer mock-token"},
                    )
        finally:
            app.dependency_overrides.pop(get_current_admin, None)

        assert response.status_code == 200
        data = response.json()
        assert data["slug"] == "rabat"
        # Non-super_admin gets TenantResponse — no whatsapp_config
        assert "whatsapp_config" not in data

    @pytest.mark.asyncio
    async def test_get_other_tenant_forbidden(self):
        """GET /tenants/{id} as admin_tenant of different tenant returns 403."""
        tenant_id = uuid.uuid4()
        other_tenant_id = uuid.uuid4()
        payload = _make_tenant_admin_payload(tenant_id=other_tenant_id)

        app.dependency_overrides[get_current_admin] = lambda: payload

        try:
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                response = await client.get(
                    f"/api/v1/tenants/{tenant_id}",
                    headers={"Authorization": "Bearer mock-token"},
                )
        finally:
            app.dependency_overrides.pop(get_current_admin, None)

        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_get_nonexistent_tenant(self):
        """GET /tenants/{id} for nonexistent tenant returns 404."""
        tenant_id = uuid.uuid4()
        payload = _make_super_admin_payload()

        app.dependency_overrides[get_current_admin] = lambda: payload

        mock_factory, _ = _mock_session_factory(result_value=None)

        try:
            with patch(
                "app.api.v1.tenant.get_session_factory",
                return_value=mock_factory,
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    response = await client.get(
                        f"/api/v1/tenants/{tenant_id}",
                        headers={"Authorization": "Bearer mock-token"},
                    )
        finally:
            app.dependency_overrides.pop(get_current_admin, None)

        assert response.status_code == 404


# --- Update tenant tests ---


class TestUpdateTenantEndpoint:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("current,requested", [("provisioning", "active"), ("active", "provisioning")])
    async def test_provisioning_state_cannot_be_changed_by_patch(self, current, requested):
        tenant_id = uuid.uuid4()
        tenant_orm = _make_tenant_orm(id=tenant_id, status=TenantStatus(current))
        app.dependency_overrides[get_current_admin] = lambda: _make_super_admin_payload()
        factory, session = _mock_session_factory(result_value=tenant_orm)
        try:
            with patch("app.api.v1.tenant.get_session_factory", return_value=factory):
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                    response = await client.patch(f"/api/v1/tenants/{tenant_id}", json={"status": requested, "name": "Must not change"}, headers={"Authorization": "Bearer mock-token"})
            assert response.status_code == 409
            assert tenant_orm.name != "Must not change"
            session.commit.assert_not_awaited()
        finally:
            app.dependency_overrides.pop(get_current_admin, None)

    @pytest.mark.asyncio
    async def test_update_tenant_partial(self):
        """PATCH /tenants/{id} with partial data updates only provided fields."""
        tenant_id = uuid.uuid4()
        payload = _make_super_admin_payload()
        tenant_orm = _make_tenant_orm(id=tenant_id, name="CRI Rabat Updated")

        app.dependency_overrides[get_current_admin] = lambda: payload

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = tenant_orm
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_session.commit = AsyncMock()
        mock_session.add = MagicMock()
        mock_session.refresh = AsyncMock()
        mock_factory = MagicMock(return_value=mock_session)

        try:
            with patch(
                "app.api.v1.tenant.get_session_factory",
                return_value=mock_factory,
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    response = await client.patch(
                        f"/api/v1/tenants/{tenant_id}",
                        json={"name": "CRI Rabat Updated"},
                        headers={"Authorization": "Bearer mock-token"},
                    )
        finally:
            app.dependency_overrides.pop(get_current_admin, None)

        assert response.status_code == 200
        mock_session.commit.assert_called_once()
        assert set(response.json()["whatsapp_config"]) == {"phone_number_id", "business_account_id"}
        assert "secret-token" not in response.text
        assert "verify-secret" not in response.text
        assert "other-secret-value" not in response.text

    @pytest.mark.asyncio
    async def test_update_channel_credentials_are_not_echoed(self):
        tenant_id = uuid.uuid4()
        tenant_orm = _make_tenant_orm(id=tenant_id)
        app.dependency_overrides[get_current_admin] = lambda: _make_super_admin_payload()
        factory, _ = _mock_session_factory(result_value=tenant_orm)
        try:
            with patch("app.api.v1.tenant.get_session_factory", return_value=factory):
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                    response = await client.patch(
                        f"/api/v1/tenants/{tenant_id}",
                        json={"whatsapp_config": {"phone_number_id": "123456", "access_token": "new-private-token", "verify_token": "new-private-verifier", "custom_secret": "new-extra-secret"}},
                    )
        finally:
            app.dependency_overrides.pop(get_current_admin, None)
        assert response.status_code == 200
        assert tenant_orm.whatsapp_config["access_token"] == "new-private-token"
        assert set(response.json()["whatsapp_config"]) == {"phone_number_id", "business_account_id"}
        assert all(value not in response.text for value in ("new-private-token", "new-private-verifier", "new-extra-secret"))

    @pytest.mark.asyncio
    async def test_update_nonexistent_tenant(self):
        """PATCH /tenants/{id} for nonexistent tenant returns 404."""
        tenant_id = uuid.uuid4()
        payload = _make_super_admin_payload()

        app.dependency_overrides[get_current_admin] = lambda: payload

        mock_factory, _ = _mock_session_factory(result_value=None)

        try:
            with patch(
                "app.api.v1.tenant.get_session_factory",
                return_value=mock_factory,
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    response = await client.patch(
                        f"/api/v1/tenants/{tenant_id}",
                        json={"name": "Updated"},
                        headers={"Authorization": "Bearer mock-token"},
                    )
        finally:
            app.dependency_overrides.pop(get_current_admin, None)

        assert response.status_code == 404


# --- Delete tenant tests ---


class TestDeleteTenantEndpoint:
    @pytest.mark.asyncio
    async def test_retained_whatsapp_history_returns_conflict(self):
        from app.core.exceptions import TenantRetentionConflictError

        tenant_id = uuid.uuid4()
        payload = _make_super_admin_payload()
        app.dependency_overrides[get_current_admin] = lambda: payload
        mock_factory, _ = _mock_session_factory(result_value="rabat")
        try:
            with (
                patch("app.api.v1.tenant.get_session_factory", return_value=mock_factory),
                patch("app.api.v1.tenant.TenantProvisioningService") as service,
            ):
                service.return_value.deprovision_tenant = AsyncMock(
                    side_effect=TenantRetentionConflictError("suppression suspendue pour revue")
                )
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                    response = await client.delete(
                        f"/api/v1/tenants/{tenant_id}", headers={"Authorization": "Bearer mock-token"}
                    )
        finally:
            app.dependency_overrides.pop(get_current_admin, None)
        assert response.status_code == 409
        assert "suppression suspendue" in response.text

    @pytest.mark.asyncio
    async def test_delete_tenant_success(self):
        """DELETE /tenants/{id} as super_admin returns 204."""
        tenant_id = uuid.uuid4()
        payload = _make_super_admin_payload()

        app.dependency_overrides[get_current_admin] = lambda: payload

        mock_factory, _ = _mock_session_factory(result_value="rabat")

        try:
            with (
                patch(
                    "app.api.v1.tenant.get_session_factory",
                    return_value=mock_factory,
                ),
                patch("app.api.v1.tenant.TenantProvisioningService") as MockService,
            ):
                MockService.return_value.deprovision_tenant = AsyncMock()

                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    response = await client.delete(
                        f"/api/v1/tenants/{tenant_id}",
                        headers={"Authorization": "Bearer mock-token"},
                    )
        finally:
            app.dependency_overrides.pop(get_current_admin, None)

        assert response.status_code == 204
        MockService.return_value.deprovision_tenant.assert_awaited_once_with("rabat", tenant_id=tenant_id, actor_id=uuid.UUID(payload.sub))

    @pytest.mark.asyncio
    async def test_delete_nonexistent_tenant(self):
        """DELETE /tenants/{id} for nonexistent tenant returns 404."""
        tenant_id = uuid.uuid4()
        payload = _make_super_admin_payload()

        app.dependency_overrides[get_current_admin] = lambda: payload

        mock_factory, _ = _mock_session_factory(result_value=None)

        try:
            with patch(
                "app.api.v1.tenant.get_session_factory",
                return_value=mock_factory,
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    response = await client.delete(
                        f"/api/v1/tenants/{tenant_id}",
                        headers={"Authorization": "Bearer mock-token"},
                    )
        finally:
            app.dependency_overrides.pop(get_current_admin, None)

        assert response.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_demo_publication_changes_only_switch_and_audits(enabled):
    tenant_id = uuid.uuid4()
    tenant = _make_tenant_orm(id=tenant_id, public_config={"web_enabled": not enabled, "disclaimer": "keep", "custom": "keep"})
    app.dependency_overrides[get_current_admin] = lambda: _make_super_admin_payload()
    factory, session = _mock_session_factory(result_value=tenant)
    try:
        with patch("app.api.v1.tenant.get_session_factory", return_value=factory), \
             patch("app.api.v1.tenant.set_tenant_search_path", new_callable=AsyncMock), \
             patch("app.api.v1.tenant.get_qdrant"), \
             patch("app.services.rag.publication_readiness.has_retrievable_vector", new_callable=AsyncMock, return_value=True):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.patch(f"/api/v1/tenants/{tenant_id}/demo-publication", json={"enabled": enabled})
    finally:
        app.dependency_overrides.pop(get_current_admin, None)
    assert response.status_code == 200
    assert tenant.public_config == {"web_enabled": enabled, "disclaimer": "keep", "custom": "keep"}
    session.commit.assert_awaited_once()
    assert session.add.call_count == 1
    assert session.add.call_args.args[0].details == {"fields": ["public_config.web_enabled"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("status,config", [
    (TenantStatus.inactive, {}),
    (TenantStatus.provisioning, {}),
    (TenantStatus.active, {"_provisioning_failed": True}),
])
async def test_demo_publication_cannot_enable_incomplete_or_inactive_tenant(status, config):
    tenant_id = uuid.uuid4()
    tenant = _make_tenant_orm(id=tenant_id, status=status, public_config=config)
    app.dependency_overrides[get_current_admin] = lambda: _make_super_admin_payload()
    factory, session = _mock_session_factory(result_value=tenant)
    try:
        with patch("app.api.v1.tenant.get_session_factory", return_value=factory):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.patch(f"/api/v1/tenants/{tenant_id}/demo-publication", json={"enabled": True})
    finally:
        app.dependency_overrides.pop(get_current_admin, None)
    assert response.status_code == 409
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_demo_publication_requires_super_admin():
    tenant_id = uuid.uuid4()
    app.dependency_overrides[get_current_admin] = lambda: _make_tenant_admin_payload(tenant_id)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(f"/api/v1/tenants/{tenant_id}/demo-publication", json={"enabled": True})
    finally:
        app.dependency_overrides.pop(get_current_admin, None)
    assert response.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{"enabled": "true"}, {"enabled": True, "other": 1}, {}])
async def test_demo_publication_rejects_invalid_input(body):
    tenant_id = uuid.uuid4()
    app.dependency_overrides[get_current_admin] = lambda: _make_super_admin_payload()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(f"/api/v1/tenants/{tenant_id}/demo-publication", json=body)
    finally:
        app.dependency_overrides.pop(get_current_admin, None)
    assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("body,expected_status,expected_config", [
    ({"disclaimer": "new"}, 200, {"web_enabled": True, "disclaimer": "new"}),
    ({"web_enabled": True, "disclaimer": "new"}, 200, {"web_enabled": True, "disclaimer": "new"}),
    ({"web_enabled": False, "disclaimer": "stale"}, 409, {"web_enabled": True, "disclaimer": "current"}),
    ({"web_enabled": "true"}, 409, {"web_enabled": True, "disclaimer": "current"}),
])
async def test_generic_update_cannot_change_publication(body, expected_status, expected_config):
    tenant_id = uuid.uuid4()
    tenant = _make_tenant_orm(id=tenant_id, public_config={"web_enabled": True, "disclaimer": "current"})
    app.dependency_overrides[get_current_admin] = lambda: _make_super_admin_payload()
    factory, session = _mock_session_factory(result_value=tenant)
    try:
        with patch("app.api.v1.tenant.get_session_factory", return_value=factory):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.patch(f"/api/v1/tenants/{tenant_id}", json={"public_config": body})
    finally:
        app.dependency_overrides.pop(get_current_admin, None)
    assert response.status_code == expected_status
    assert tenant.public_config == expected_config
    if expected_status == 409:
        session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_publication_rejects_tenant_without_eligible_document():
    tenant_id = uuid.uuid4()
    tenant = _make_tenant_orm(id=tenant_id, public_config={"web_enabled": False})
    app.dependency_overrides[get_current_admin] = lambda: _make_super_admin_payload()
    factory, session = _mock_session_factory(result_value=tenant)
    try:
        with patch("app.api.v1.tenant.get_session_factory", return_value=factory), \
             patch("app.api.v1.tenant.set_tenant_search_path", new_callable=AsyncMock), \
             patch("app.api.v1.tenant.get_qdrant"), \
             patch("app.services.rag.publication_readiness.has_retrievable_vector", new_callable=AsyncMock, return_value=False):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.patch(f"/api/v1/tenants/{tenant_id}/demo-publication", json={"enabled": True})
    finally:
        app.dependency_overrides.pop(get_current_admin, None)
    assert response.status_code == 409
    assert tenant.public_config == {"web_enabled": False}
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("value", [True, "true", 1, None])
def test_tenant_creation_cannot_enable_publication(value):
    from pydantic import ValidationError as PydanticValidationError
    from app.schemas.tenant import TenantCreate
    with pytest.raises(PydanticValidationError):
        TenantCreate(name="Institution", slug="institution", region="National", public_config={"web_enabled": value})


def test_tenant_creation_allows_private_configuration():
    from app.schemas.tenant import TenantCreate
    for config in ({}, {"web_enabled": False}):
        assert TenantCreate(name="Institution", slug="institution", region="National", public_config=config).public_config == config


@pytest.mark.asyncio
async def test_publication_fails_safely_if_vector_store_unavailable():
    tenant_id = uuid.uuid4()
    tenant = _make_tenant_orm(id=tenant_id, public_config={"web_enabled": False})
    app.dependency_overrides[get_current_admin] = lambda: _make_super_admin_payload()
    factory, session = _mock_session_factory(result_value=tenant)
    try:
        with patch("app.api.v1.tenant.get_session_factory", return_value=factory), \
             patch("app.api.v1.tenant.set_tenant_search_path", new_callable=AsyncMock), \
             patch("app.api.v1.tenant.get_qdrant", side_effect=RuntimeError("fixture-secret")):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.patch(f"/api/v1/tenants/{tenant_id}/demo-publication", json={"enabled": True})
    finally:
        app.dependency_overrides.pop(get_current_admin, None)
    assert response.status_code == 503
    assert "fixture-secret" not in response.text
    assert tenant.public_config == {"web_enabled": False}
    session.commit.assert_not_awaited()
