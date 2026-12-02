"""Tenant modification audit atomicity on explicitly disposable PostgreSQL."""

import os
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.tenant import update_tenant, update_whatsapp_channel
from app.core.exceptions import TenantLifecycleBusyError, TenantProvisioningError
from app.models.audit import AuditLog
from app.models.tenant import Tenant
from app.schemas.tenant import TenantCreate, TenantUpdate, WhatsAppChannelUpdate
from app.services.tenant.provisioning import TenantProvisioningService

URL = os.getenv("TEST_TENANT_AUDIT_DB_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires disposable PostgreSQL")


@pytest.mark.asyncio
async def test_tenant_update_and_audit_commit_or_rollback_together():
    if not make_url(URL).database.startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    engine = create_async_engine(URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id, actor = uuid.uuid4(), uuid.uuid4()
    admin = SimpleNamespace(sub=str(actor))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: Tenant.__table__.create(sync))
            await conn.run_sync(lambda sync: AuditLog.__table__.create(sync))
            await conn.execute(
                text(
                    "INSERT INTO public.tenants (id,name,slug,region,status) "
                    "VALUES (:id,'Original','fixturetenant','Test','active')"
                ),
                {"id": tenant_id},
            )
            await conn.execute(
                text(
                    "ALTER TABLE public.audit_logs ADD CONSTRAINT reject_fixture "
                    "CHECK (action <> 'tenant_update')"
                )
            )
        with patch("app.api.v1.tenant.get_session_factory", return_value=factory):
            with pytest.raises(IntegrityError):
                await update_tenant(tenant_id, TenantUpdate(name="Changed"), admin)
            async with engine.begin() as conn:
                assert (
                    await conn.scalar(
                        text("SELECT name FROM public.tenants WHERE id=:id"), {"id": tenant_id}
                    )
                    == "Original"
                )
                await conn.execute(
                    text("ALTER TABLE public.audit_logs DROP CONSTRAINT reject_fixture")
                )
            await update_tenant(
                tenant_id,
                TenantUpdate(name="Changed", public_config={"example": "private-value"}),
                admin,
            )
        async with engine.connect() as conn:
            assert (
                await conn.scalar(
                    text("SELECT name FROM public.tenants WHERE id=:id"), {"id": tenant_id}
                )
                == "Changed"
            )
            audit = (
                await conn.execute(
                    text("SELECT tenant_slug,user_id,action,details FROM public.audit_logs")
                )
            ).one()
            assert audit.tenant_slug == "fixturetenant" and audit.user_id == actor
            assert audit.action == "tenant_update"
            assert audit.details == {"fields": ["name", "public_config"]}
        # Creation and activation both require their corresponding audit row.
        provisioner = TenantProvisioningService()
        data = TenantCreate(name="Created", slug="fixturecreated", region="Test")
        settings = SimpleNamespace(whatsapp_config_require_encryption=False, kms_master_key="")
        with (
            patch("app.services.tenant.provisioning.get_session_factory", return_value=factory),
            patch("app.services.tenant.provisioning.get_settings", return_value=settings),
        ):
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "ALTER TABLE public.audit_logs ADD CONSTRAINT reject_create CHECK (action <> 'tenant_create')"
                    )
                )
            with pytest.raises(IntegrityError):
                await provisioner._create_tenant_record(data, actor_id=actor)
            async with engine.begin() as conn:
                assert (
                    await conn.scalar(
                        text("SELECT count(*) FROM public.tenants WHERE slug='fixturecreated'")
                    )
                    == 0
                )
                await conn.execute(
                    text("ALTER TABLE public.audit_logs DROP CONSTRAINT reject_create")
                )
            created = await provisioner._create_tenant_record(data, actor_id=actor)
            with patch("app.api.v1.tenant.get_session_factory", return_value=factory):
                with pytest.raises(TenantLifecycleBusyError):
                    await update_tenant(
                        created.id, TenantUpdate(status="active", name="Bypass"), admin
                    )
                with pytest.raises(TenantLifecycleBusyError):
                    await update_tenant(tenant_id, TenantUpdate(status="provisioning"), admin)
                with patch(
                    "app.api.v1.tenant.get_settings",
                    return_value=SimpleNamespace(kms_master_key="ab" * 32),
                ):
                    with pytest.raises(TenantLifecycleBusyError):
                        await update_whatsapp_channel(
                            created.id,
                            WhatsAppChannelUpdate(
                                phone_number_id="123",
                                access_token="secret",
                                verify_token="secret",
                                app_secret="secret",
                            ),
                            admin,
                        )
            async with engine.begin() as conn:
                assert (
                    await conn.scalar(
                        text("SELECT name FROM public.tenants WHERE id=:id"), {"id": created.id}
                    )
                    == "Created"
                )
                assert (
                    await conn.scalar(
                        text("SELECT status::text FROM public.tenants WHERE id=:id"),
                        {"id": created.id},
                    )
                    == "provisioning"
                )
                await conn.execute(
                    text("UPDATE public.tenants SET status='inactive' WHERE id=:id"),
                    {"id": created.id},
                )
            with pytest.raises(TenantProvisioningError):
                await provisioner._activate_tenant(created.id, slug=data.slug, actor_id=actor)
            async with engine.begin() as conn:
                await conn.execute(
                    text("UPDATE public.tenants SET status='provisioning' WHERE id=:id"),
                    {"id": created.id},
                )
                await conn.execute(
                    text(
                        "ALTER TABLE public.audit_logs ADD CONSTRAINT reject_activate CHECK (action <> 'tenant_activate')"
                    )
                )
            with pytest.raises(IntegrityError):
                await provisioner._activate_tenant(created.id, slug=data.slug, actor_id=actor)
            async with engine.begin() as conn:
                assert (
                    await conn.scalar(
                        text("SELECT status::text FROM public.tenants WHERE id=:id"),
                        {"id": created.id},
                    )
                    == "provisioning"
                )
                await conn.execute(
                    text("ALTER TABLE public.audit_logs DROP CONSTRAINT reject_activate")
                )
            await provisioner._activate_tenant(created.id, slug=data.slug, actor_id=actor)
            async with engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT action,user_id,details FROM public.audit_logs WHERE tenant_slug='fixturecreated' ORDER BY created_at"
                        )
                    )
                ).all()
                assert [row.action for row in rows] == ["tenant_create", "tenant_activate"]
                assert all(row.user_id == actor for row in rows)
                assert (
                    await conn.scalar(
                        text("SELECT status::text FROM public.tenants WHERE id=:id"),
                        {"id": created.id},
                    )
                    == "active"
                )
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "CREATE TABLE public.admins (id uuid PRIMARY KEY, tenant_id uuid, is_active boolean, updated_at timestamptz)"
                    )
                )
                await conn.execute(
                    text(
                        "ALTER TABLE public.tenants ADD CONSTRAINT reject_failed_marker CHECK (NOT public_config ? '_provisioning_failed')"
                    )
                )
            with pytest.raises(IntegrityError):
                await provisioner._deactivate_failed_provisioning(created.id, data.slug)
            async with engine.begin() as conn:
                assert (
                    await conn.scalar(
                        text("SELECT status::text FROM public.tenants WHERE id=:id"),
                        {"id": created.id},
                    )
                    == "active"
                )
                await conn.execute(
                    text("ALTER TABLE public.tenants DROP CONSTRAINT reject_failed_marker")
                )
            await provisioner._deactivate_failed_provisioning(created.id, data.slug)
            with patch("app.api.v1.tenant.get_session_factory", return_value=factory):
                await update_tenant(
                    created.id, TenantUpdate(public_config={"web_enabled": True}), admin
                )
                with pytest.raises(TenantLifecycleBusyError):
                    await update_tenant(created.id, TenantUpdate(status="active"), admin)
            async with engine.connect() as conn:
                saved = (
                    await conn.execute(
                        text("SELECT status::text,public_config FROM public.tenants WHERE id=:id"),
                        {"id": created.id},
                    )
                ).one()
                assert saved.status == "inactive"
                assert saved.public_config == {"web_enabled": True, "_provisioning_failed": True}
            with pytest.raises(ValidationError):
                TenantUpdate(public_config={"_provisioning_failed": False})
            with pytest.raises(ValidationError):
                TenantUpdate(public_config=None)
            with pytest.raises(ValidationError):
                TenantCreate(
                    name="Bad",
                    slug="invalidmarker",
                    region="Test",
                    public_config={"_provisioning_failed": False},
                )
    finally:
        await engine.dispose()
