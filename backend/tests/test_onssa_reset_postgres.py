"""Exercise the maintenance operation on disposable, migrated PostgreSQL."""

import asyncio
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import func, select, text

from app.core.config import get_settings
from app.core.database import close_engine, get_session_factory
from app.core.tenant import TenantContext
from app.models import Admin, AuditLog, Contact, KBChunk, KBDocument, Tenant, WhatsAppStatusEvent
from app.models.enums import AdminRole, KBDocumentStatus, TenantStatus
from app.services.rag.retrieval import RetrievalService
from app.services.tenant import presentation_reset
from app.services.tenant.provisioning import TenantProvisioningService


def test_reset_onssa_with_postgres(monkeypatch):
    if os.environ.get("RUN_ONSSA_RESET_FIXTURE") != "1":
        pytest.skip("Requires a newly migrated, disposable local onssa_reset_fixture database.")
    settings = get_settings()
    assert settings.postgres_host == "127.0.0.1"
    assert settings.postgres_db == "onssa_reset_fixture"
    assert settings.postgres_user == "onssa_fixture"

    async def exercise():
        factory = get_session_factory()
        try:
            async with factory.begin() as session:
                assert await session.scalar(text("SELECT current_database()")) == "onssa_reset_fixture"
                assert await session.scalar(select(func.count()).select_from(Tenant)) == 0
                onssa = Tenant(slug="onssa", name="ONSSA fixture", region="Fixture",
                               status=TenantStatus.active, public_config={"disclaimer": "Fixture"})
                other = Tenant(slug="other_fixture", name="Other fixture", region="Fixture",
                               status=TenantStatus.active)
                session.add_all([onssa, other])
                await session.flush()
                old_admin = Admin(email="old@example.com", password_hash="fixture",
                                  full_name="Old", role=AdminRole.admin_tenant, tenant_id=onssa.id)
                session.add(old_admin)
                await session.flush()
                for tenant in (onssa, other):
                    session.add(WhatsAppStatusEvent(
                        tenant_id=tenant.id, phone_number_id="123456789", fingerprint="a"*64,
                        ciphertext="fixture", key_version=1,
                    ))

            for tenant in (onssa, other):
                await TenantProvisioningService()._create_schema(tenant.slug)
            onssa_ctx = TenantContext(onssa.id, onssa.slug, onssa.name, "active", None)
            other_ctx = TenantContext(other.id, other.slug, other.name, "active", None)
            for context in (onssa_ctx, other_ctx):
                async with context.db_session() as session:
                    session.add(Contact(phone="+212600000010"))

            manifest = Path(__file__).resolve().parents[2] / "docs/demos/onssa/manifest.json"
            source = presentation_reset.load_official_manifest(manifest)[0]
            official_point, fixture_point = str(uuid.uuid4()), str(uuid.uuid4())
            async with onssa_ctx.db_session() as session:
                for title, point, file_path in (
                    (source.title, official_point, "imports/manual/protected"),
                    ("Test fixture", fixture_point, "kb/test-source"),
                ):
                    doc = KBDocument(
                        title=title, source_url=source.url, source_authority="Fixture",
                        source_reference="Fixture", source_version="1", validated_by=old_admin.id,
                        validated_at=datetime.now(UTC), status=KBDocumentStatus.indexed,
                        active_index_version=1, chunk_count=1, file_path=file_path,
                    )
                    session.add(doc)
                    await session.flush()
                    session.add(KBChunk(document_id=doc.id, chunk_index=0, index_version=1,
                                        qdrant_point_id=point, content="Fixture"))
                    if title == "Test fixture":
                        fixture_id = doc.id

            async def listed_objects(*args, **kwargs):
                for name in ("imports/manual/protected", "imports/manual/to-remove", "audit/file"):
                    yield SimpleNamespace(object_name=name)

            minio = Mock(bucket_exists=AsyncMock(return_value=True), list_objects=listed_objects,
                         remove_object=AsyncMock())
            redis = Mock(ping=AsyncMock(return_value=True), scan=AsyncMock(return_value=(0, [])))
            invalidator = Mock(invalidate_session=AsyncMock())
            monkeypatch.setattr(presentation_reset, "get_minio", lambda: minio)
            monkeypatch.setattr(presentation_reset, "get_redis", lambda: redis)
            monkeypatch.setattr(presentation_reset, "get_session_manager", lambda: invalidator)
            monkeypatch.setattr(presentation_reset.AuthService, "hash_password", lambda _: "fixture")

            generic = await presentation_reset.build_presentation_plan(manifest)
            assert generic.unexpected_document_ids == [str(fixture_id)]
            assert not generic.safe_to_apply
            reviewed = await presentation_reset.build_presentation_plan(
                manifest, quarantine_ids=(fixture_id,)
            )
            assert reviewed.safe_to_apply and reviewed.digest != generic.digest
            counts = await presentation_reset.apply_presentation_plan(
                reviewed, confirmation_digest=reviewed.digest, admin_email="demo@example.com",
                admin_full_name="ONSSA Demo Fixture", password="Fixture-Password-123",
            )
            assert counts["quarantined_documents"] == 1
            minio.remove_object.assert_awaited_once_with("cri-onssa", "imports/manual/to-remove")
            invalidator.invalidate_session.assert_awaited_once_with(str(old_admin.id))
            retrieval = object.__new__(RetrievalService)
            assert await retrieval._published_point_ids(onssa_ctx) == [official_point]
            async with onssa_ctx.db_session() as session:
                assert await session.scalar(select(func.count()).select_from(KBDocument)) == 2
                assert await session.scalar(select(func.count()).select_from(KBChunk)) == 2
                assert await session.scalar(select(func.count()).select_from(Contact)) == 0
                assert await session.scalar(select(KBDocument.status).where(
                    KBDocument.id == fixture_id
                )) == KBDocumentStatus.rejected
            async with other_ctx.db_session() as session:
                assert await session.scalar(select(func.count()).select_from(Contact)) == 1
            async with factory() as session:
                assert (await session.scalars(select(WhatsAppStatusEvent.tenant_id))).all() == [other.id]
                assert await session.scalar(select(Admin.is_active).where(Admin.id == old_admin.id)) is False
                assert await session.scalar(select(Admin.role).where(Admin.email == "demo@example.com")) == AdminRole.admin_tenant
                assert await session.scalar(select(Tenant.status).where(Tenant.id == onssa.id)) == TenantStatus.active
                assert await session.scalar(select(AuditLog.tenant_slug).where(
                    AuditLog.resource_type == "presentation_reset"
                )) == "onssa"
        finally:
            await close_engine()

    asyncio.run(exercise())
