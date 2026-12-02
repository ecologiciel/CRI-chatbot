"""Atomic tenant provisioning with rollback on failure.

Creates all per-tenant resources: PostgreSQL schema (cloned from
tenant_template), Qdrant collection, Redis phone mapping, MinIO bucket,
KMS encryption key. If any step fails, previously completed steps are
rolled back.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Coroutine
from typing import Any

import structlog
from qdrant_client.models import Distance, VectorParams
from sqlalchemy import delete, exists, or_, select, text, update
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.core.database import get_session_factory
from app.core.exceptions import (
    DuplicateResourceError,
    DuplicateTenantError,
    TenantProvisioningError,
    TenantRetentionConflictError,
)
from app.core.minio import get_minio
from app.core.qdrant import get_qdrant
from app.core.redis import get_redis
from app.core.tenant_lifecycle import protect_removal
from app.models.admin import Admin
from app.models.agent_reply_outbox import AgentReplyOutboxEvent
from app.models.audit import AuditLog
from app.models.dossier_import_request import DossierImportRequest
from app.models.enums import TenantStatus
from app.models.notification_outbox import NotificationOutboxEvent
from app.models.notification_transition import NotificationTransition
from app.models.tenant import Tenant
from app.models.whatsapp_inbox import WhatsAppInboxEvent
from app.models.whatsapp_status_inbox import WhatsAppStatusEvent
from app.schemas.tenant import PROVISIONING_FAILURE_MARKER, TenantCreate
from app.services.crypto.kms import KMSService
from app.services.crypto.versioned_envelope import VersionedEnvelopeService
from app.services.whatsapp.config_envelope import seal_channel_config

logger = structlog.get_logger()

# Gemini Embedding supports a reduced 768-dimensional output, which keeps
# storage and retrieval costs appropriate for this first operational tenant.
EMBEDDING_DIMENSION = 768

# Tables to clone from tenant_template, in FK-dependency order.
# Parent tables first, then children.
_TEMPLATE_TABLES = [
    "contacts",
    "kb_documents",
    "incentive_categories",
    "conversations",
    "messages",
    "kb_chunks",
    "incentive_items",
    "feedback",
    "unanswered_questions",
    "campaigns",
    "campaign_recipients",
    "escalations",
    "internal_whitelist",
    "dossiers",
    "sync_configs",
    "sync_logs",
    "dossier_history",
    "rag_evaluation_cases",
    "rag_evaluation_runs",
]

# Cross-table FK constraints to re-create after cloning.
# (table, constraint_name, column, ref_table, ref_column, on_delete)
_FK_CONSTRAINTS: list[tuple[str, str, str, str, str, str]] = [
    ("conversations", "fk_conv_contact", "contact_id", "contacts", "id", "CASCADE"),
    ("messages", "fk_msg_conversation", "conversation_id", "conversations", "id", "CASCADE"),
    ("kb_chunks", "fk_chunk_document", "document_id", "kb_documents", "id", "CASCADE"),
    ("feedback", "fk_feedback_message", "message_id", "messages", "id", "CASCADE"),
    ("campaign_recipients", "fk_recip_campaign", "campaign_id", "campaigns", "id", "CASCADE"),
    ("campaign_recipients", "fk_recip_contact", "contact_id", "contacts", "id", "NO ACTION"),
    ("escalations", "fk_escalation_conv", "conversation_id", "conversations", "id", "CASCADE"),
    ("dossiers", "fk_dossier_contact", "contact_id", "contacts", "id", "NO ACTION"),
    ("dossier_history", "fk_history_dossier", "dossier_id", "dossiers", "id", "CASCADE"),
    ("dossier_history", "fk_history_sync", "sync_log_id", "sync_logs", "id", "SET NULL"),
    (
        "incentive_categories",
        "fk_category_parent",
        "parent_id",
        "incentive_categories",
        "id",
        "CASCADE",
    ),
    ("incentive_items", "fk_item_category", "category_id", "incentive_categories", "id", "CASCADE"),
]

# Cross-schema FK (references public.admins)
_CROSS_SCHEMA_FKS = [
    ("unanswered_questions", "fk_uq_reviewer", "reviewed_by", "public.admins", "id", "SET NULL"),
    ("campaigns", "fk_campaign_creator", "created_by", "public.admins", "id", "NO ACTION"),
    ("escalations", "fk_escalation_assignee", "assigned_to", "public.admins", "id", "SET NULL"),
    ("internal_whitelist", "fk_whitelist_creator", "added_by", "public.admins", "id", "SET NULL"),
    ("sync_logs", "fk_sync_trigger", "triggered_by", "public.admins", "id", "SET NULL"),
]


async def _assert_template_compatible(session: Any) -> None:
    """Reject template changes that the static schema cloner cannot preserve."""
    tables = (
        await session.execute(
            text("""
                SELECT c.relname, c.relkind::text, c.relrowsecurity, c.relforcerowsecurity,
                       EXISTS (SELECT 1 FROM pg_trigger t
                               WHERE t.tgrelid=c.oid AND NOT t.tgisinternal),
                       EXISTS (SELECT 1 FROM pg_attrdef d
                               WHERE d.adrelid=c.oid
                                 AND pg_get_expr(d.adbin,d.adrelid) LIKE '%nextval(%')
                FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname='tenant_template' AND c.relkind IN ('r','p','v','m','f')
            """)
        )
    ).all()
    if (
        {row[0] for row in tables} != set(_TEMPLATE_TABLES)
        or len(tables) != len(_TEMPLATE_TABLES)
        or any(row[1] != "r" or any(row[2:]) for row in tables)
    ):
        raise TenantProvisioningError(
            "Le modèle de données de l'institution a changé ; provisionnement suspendu."
        )

    foreign_keys = (
        await session.execute(
            text("""
                SELECT src.relname, a.attname, dst_ns.nspname, dst.relname, da.attname,
                       c.confupdtype::text, c.confdeltype::text, c.confmatchtype::text,
                       c.condeferrable, c.condeferred, c.convalidated,
                       cardinality(c.conkey), cardinality(c.confkey)
                FROM pg_constraint c
                JOIN pg_class src ON src.oid=c.conrelid
                JOIN pg_namespace src_ns ON src_ns.oid=src.relnamespace
                JOIN pg_class dst ON dst.oid=c.confrelid
                JOIN pg_namespace dst_ns ON dst_ns.oid=dst.relnamespace
                JOIN pg_attribute a ON a.attrelid=src.oid AND a.attnum=c.conkey[1]
                JOIN pg_attribute da ON da.attrelid=dst.oid AND da.attnum=c.confkey[1]
                WHERE src_ns.nspname='tenant_template' AND c.contype='f'
            """)
        )
    ).all()
    actions = {"NO ACTION": "a", "CASCADE": "c", "SET NULL": "n"}
    expected = {
        (table, column, "tenant_template", ref_table, ref_col, actions[on_delete])
        for table, _, column, ref_table, ref_col, on_delete in _FK_CONSTRAINTS
    } | {
        (table, column, "public", ref_table.removeprefix("public."), ref_col, actions[on_delete])
        for table, _, column, ref_table, ref_col, on_delete in _CROSS_SCHEMA_FKS
    }
    actual = {(row[0], row[1], row[2], row[3], row[4], row[6]) for row in foreign_keys}
    if (
        actual != expected
        or len(foreign_keys) != len(expected)
        or any(
            row[5] != "a"
            or row[7] != "s"
            or row[8]
            or row[9]
            or not row[10]
            or row[11] != 1
            or row[12] != 1
            for row in foreign_keys
        )
    ):
        raise TenantProvisioningError(
            "Les relations du modèle d'institution ont changé ; provisionnement suspendu."
        )


async def _clear_tenant_redis_keys(redis: Any, slug: str) -> int:
    """Remove only keys under the exact tenant prefix, with bounded rescans."""
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,49}", slug):
        raise ValueError("Invalid tenant slug")
    removed = 0
    # Redis SCAN can miss entries while the keyspace changes. Repeat and fail
    # closed if it does not become empty; never report incomplete cleanup.
    for _ in range(5):
        batch: list = []
        found = False
        async for key in redis.scan_iter(match=f"{slug}:*", count=200):
            found = True
            batch.append(key)
            if len(batch) == 200:
                removed += await redis.delete(*batch)
                batch.clear()
        if batch:
            removed += await redis.delete(*batch)
        if not found:
            return removed
    raise RuntimeError("Tenant Redis keys remain after bounded cleanup")


class TenantProvisioningService:
    """Atomic provisioning of new tenants with rollback on failure."""

    def __init__(self) -> None:
        self.logger = logger.bind(service="tenant_provisioning")

    async def provision_tenant(
        self, data: TenantCreate, *, actor_id: uuid.UUID | None = None
    ) -> Tenant:
        """Full provisioning pipeline with automatic rollback.

        Steps: DB record → PG schema → Qdrant collection →
               Redis mapping → MinIO bucket → KMS key → activate.

        Args:
            data: Validated tenant creation payload.

        Returns:
            Created Tenant ORM object with status=ACTIVE.

        Raises:
            DuplicateTenantError: If slug already exists.
            TenantProvisioningError: If any step fails (auto-rollback).
        """
        rollback_stack: list[tuple[str, Callable[[], Coroutine[Any, Any, None]]]] = []
        tenant: Tenant | None = None
        log = self.logger.bind(slug=data.slug)

        settings = get_settings()
        sealed_provisioning = (
            data.whatsapp_config is not None and settings.whatsapp_config_require_encryption is True
        )
        if sealed_provisioning and not settings.kms_master_key:
            raise TenantProvisioningError("Clé de chiffrement du canal indisponible")

        try:
            # Step 1: Create tenant record (status=provisioning)
            tenant = await self._create_tenant_record(data, actor_id=actor_id)
            log.info("step_completed", step="db_record", tenant_id=str(tenant.id))

            # Step 2: Clone PostgreSQL schema from tenant_template
            await self._create_schema(data.slug)
            rollback_stack.append(("pg_schema", lambda: self._drop_schema(data.slug)))
            log.info("step_completed", step="pg_schema")

            # Step 3: Create Qdrant collection
            await self._create_qdrant_collection(data.slug)
            rollback_stack.append(
                ("qdrant_collection", lambda: self._delete_qdrant_collection(data.slug))
            )
            log.info("step_completed", step="qdrant_collection")

            # Step 4: Redis phone mapping (if WhatsApp config provided)
            if tenant.whatsapp_config and tenant.whatsapp_config.get("phone_number_id"):
                phone_number_id = tenant.whatsapp_config["phone_number_id"]
                await self._create_redis_mapping(tenant, phone_number_id)
                rollback_stack.append(
                    ("redis_mapping", lambda: self._delete_redis_mapping(phone_number_id))
                )
                log.info("step_completed", step="redis_mapping")

            # Step 5: Create MinIO bucket
            await self._create_minio_bucket(data.slug)
            rollback_stack.append(("minio_bucket", lambda: self._delete_minio_bucket(data.slug)))
            log.info("step_completed", step="minio_bucket")

            # Step 6: Generate KMS encryption key (if master key configured)
            if settings.kms_master_key and not sealed_provisioning:
                kms = KMSService(
                    session_factory=get_session_factory(),
                    redis_client=get_redis(),
                    master_key_hex=settings.kms_master_key,
                )
                await kms.generate_tenant_key(tenant.id)
                rollback_stack.append(
                    ("kms_key", lambda: kms.delete_tenant_key(tenant.id, data.slug))
                )
                log.info("step_completed", step="kms_key")

            # Step 7: Activate tenant
            await self._activate_tenant(tenant.id, slug=tenant.slug, actor_id=actor_id)
            log.info("tenant_provisioned", tenant_id=str(tenant.id))

            # Refresh tenant object with active status
            tenant.status = TenantStatus.active
            return tenant

        except Exception as exc:
            if tenant is None:
                if isinstance(
                    exc, DuplicateResourceError | DuplicateTenantError | TenantProvisioningError
                ):
                    raise
                log.error("provisioning_record_unconfirmed", error_type=type(exc).__name__)
                raise TenantProvisioningError(
                    f"Provisioning failed for {data.slug}; verify whether a tenant record was created"
                ) from exc

            # Even a failed remote create may have succeeded before the reply
            # was lost. Retain the tenant record so an operator can reconcile
            # unknown external resources instead of permitting slug reuse.
            try:
                await self._deactivate_failed_provisioning(tenant.id, data.slug)
            except Exception as deactivate_exc:
                log.error(
                    "provisioning_deactivation_failed", error_type=type(deactivate_exc).__name__
                )
                raise TenantProvisioningError(
                    f"Provisioning failed for {data.slug}; could not confirm deactivation, cleanup not attempted"
                ) from exc
            try:
                # Ingestion may have started during an uncertain activation.
                # No new protected work can begin after deactivation; an
                # existing protected task must finish before compensation.
                async with protect_removal(data.slug):
                    failures = await self._rollback(rollback_stack, data.slug)
            except Exception as lock_exc:
                log.error("provisioning_cleanup_lock_failed", error_type=type(lock_exc).__name__)
                failures = ["lifecycle_lock"]
            log.error(
                "provisioning_failed", error_type=type(exc).__name__, cleanup_failures=failures
            )
            raise TenantProvisioningError(
                f"Provisioning failed for {data.slug}; inactive tenant retained for review",
                details={"cleanup_failures": failures, "tenant_id": str(tenant.id)},
            ) from exc

    async def deprovision_tenant(
        self, slug: str, *, tenant_id: uuid.UUID, actor_id: uuid.UUID
    ) -> None:
        """Remove all resources for a tenant.

        Continues on partial failure so as many resources as possible
        are cleaned up. Super-admin only.

        Args:
            slug: Tenant slug to deprovision.
        """
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,49}", slug):
            raise TenantProvisioningError("Invalid tenant slug; no resources removed")
        async with protect_removal(slug):
            await self._deprovision_locked(slug, tenant_id, actor_id)

    async def _deprovision_locked(
        self, slug: str, tenant_id: uuid.UUID, actor_id: uuid.UUID
    ) -> None:
        """Remove tenant resources while holding its lifecycle lock."""
        log = self.logger.bind(slug=slug, action="deprovision")
        failures: list[str] = []
        tenant = None

        # Revoke tenant-bound accounts in the same transaction as tenant
        # deactivation. Detached accounts must never stay active after the
        # tenant FK is set to NULL. Stop before deleting any data if this fails.
        try:
            factory = get_session_factory()
            async with factory() as session:
                result = await session.execute(
                    select(Tenant).where(Tenant.slug == slug).with_for_update()
                )
                tenant = result.scalar_one_or_none()
                if tenant is None or tenant.id != tenant_id:
                    raise TenantProvisioningError(
                        "Tenant identity changed or disappeared; resources were not removed"
                    )
                retained_events = await session.scalar(
                    select(
                        or_(
                            exists().where(WhatsAppInboxEvent.tenant_id == tenant_id),
                            exists().where(WhatsAppStatusEvent.tenant_id == tenant_id),
                            exists().where(AgentReplyOutboxEvent.tenant_id == tenant_id),
                            exists().where(NotificationOutboxEvent.tenant_id == tenant_id),
                            exists().where(NotificationTransition.tenant_id == tenant_id),
                            exists().where(DossierImportRequest.tenant_id == tenant_id),
                        )
                    )
                )
                if retained_events:
                    raise TenantRetentionConflictError(
                        "Des traitements ou événements doivent être conservés ; suppression suspendue pour revue."
                    )
                tenant.status = TenantStatus.inactive
                await session.execute(
                    update(Admin).where(Admin.tenant_id == tenant.id).values(is_active=False)
                )
                session.add(
                    AuditLog(
                        tenant_slug=slug,
                        user_id=actor_id,
                        user_type="admin",
                        action="tenant_delete_start",
                        resource_type="tenant",
                        resource_id=str(tenant_id),
                    )
                )
                await session.commit()
                log.info("step_completed", step="deactivated")
        except TenantProvisioningError:
            raise
        except Exception as exc:
            log.error("deprovision_step_failed", step="deactivate", error_type=type(exc).__name__)
            raise TenantProvisioningError(
                f"Tenant deactivation failed for {slug}; resources were not removed"
            ) from exc

        # 2. Delete MinIO bucket (must empty first)
        try:
            await self._empty_and_remove_bucket(slug)
            log.info("step_completed", step="minio_removed")
        except Exception as exc:
            log.error("deprovision_step_failed", step="minio", error_type=type(exc).__name__)
            failures.append("minio")

        # 3. Delete Redis mappings
        try:
            redis = get_redis()
            # Clean up tenant cache and phone mapping
            if tenant and tenant.whatsapp_config:
                phone_id = tenant.whatsapp_config.get("phone_number_id")
                if phone_id:
                    await redis.delete(f"phone_mapping:{phone_id}")
            if tenant:
                await redis.delete(f"tenant_cache:{tenant.id}")
            await redis.delete(f"tenant_cache:slug:{slug}")
            removed = await _clear_tenant_redis_keys(redis, slug)
            log.info("step_completed", step="redis_cleaned", keys_removed=removed)
        except Exception as exc:
            log.error("deprovision_step_failed", step="redis", error_type=type(exc).__name__)
            failures.append("redis")

        # 4. Delete KMS encryption keys
        try:
            settings = get_settings()
            if settings.kms_master_key and tenant:
                kms = KMSService(
                    session_factory=get_session_factory(),
                    redis_client=get_redis(),
                    master_key_hex=settings.kms_master_key,
                )
                await kms.delete_tenant_key(tenant.id, slug)
                log.info("step_completed", step="kms_key_deleted")
        except Exception as exc:
            log.error("deprovision_step_failed", step="kms", error_type=type(exc).__name__)
            failures.append("kms")

        # 5. Delete Qdrant collection
        try:
            await self._delete_qdrant_collection(slug)
            log.info("step_completed", step="qdrant_removed")
        except Exception as exc:
            log.error("deprovision_step_failed", step="qdrant", error_type=type(exc).__name__)
            failures.append("qdrant")

        # 6. Drop PostgreSQL schema
        try:
            await self._drop_schema(slug)
            log.info("step_completed", step="schema_dropped")
        except Exception as exc:
            log.error("deprovision_step_failed", step="pg_schema", error_type=type(exc).__name__)
            failures.append("pg_schema")

        if failures:
            # Keep the inactive record so an operator can identify and retry
            # incomplete cleanup. Never report a partial deletion as success.
            raise TenantProvisioningError(
                f"Tenant cleanup incomplete for {slug}: {', '.join(failures)}"
            )

        # 7. Delete tenant record
        try:
            factory = get_session_factory()
            async with factory() as session:
                result = await session.execute(
                    delete(Tenant).where(Tenant.slug == slug, Tenant.id == tenant_id)
                )
                if result.rowcount != 1:
                    raise TenantProvisioningError("Tenant identity changed during cleanup")
                await session.commit()
            log.info("step_completed", step="record_deleted")
        except Exception as exc:
            log.error("deprovision_step_failed", step="db_record", error_type=type(exc).__name__)
            raise TenantProvisioningError(f"Tenant record cleanup failed for {slug}") from exc

        log.info("tenant_deprovisioned")

    # ── Private step methods ──

    async def _create_tenant_record(
        self, data: TenantCreate, *, actor_id: uuid.UUID | None = None
    ) -> Tenant:
        """Insert tenant row in public.tenants with status=provisioning."""
        factory = get_session_factory()
        settings = get_settings()
        sealed_provisioning = (
            data.whatsapp_config is not None and settings.whatsapp_config_require_encryption is True
        )
        if sealed_provisioning and not settings.kms_master_key:
            raise TenantProvisioningError("Clé de chiffrement du canal indisponible")
        async with factory() as session:
            # Check for existing slug
            existing = await session.execute(select(Tenant.id).where(Tenant.slug == data.slug))
            if existing.scalar_one_or_none():
                raise DuplicateTenantError(data.slug)

            tenant = Tenant(
                id=uuid.uuid4(),
                name=data.name,
                slug=data.slug,
                region=data.region,
                logo_url=data.logo_url,
                whatsapp_config=None
                if sealed_provisioning
                else (
                    data.whatsapp_config.model_dump()
                    if data.whatsapp_config is not None
                    and hasattr(data.whatsapp_config, "model_dump")
                    else data.whatsapp_config
                ),
                public_config=data.public_config,
                is_demo=data.is_demo,
                conversation_retention_days=data.conversation_retention_days,
                status=TenantStatus.provisioning,
            )
            # Copy optional limit fields if provided
            if hasattr(data, "accent_color") and data.accent_color:
                tenant.accent_color = data.accent_color
            if hasattr(data, "max_contacts") and data.max_contacts is not None:
                tenant.max_contacts = data.max_contacts
            if hasattr(data, "max_messages_per_year") and data.max_messages_per_year is not None:
                tenant.max_messages_per_year = data.max_messages_per_year
            if hasattr(data, "max_admins") and data.max_admins is not None:
                tenant.max_admins = data.max_admins

            session.add(tenant)
            try:
                if sealed_provisioning:
                    # The new row, wrapped key and encrypted config commit as
                    # one transaction. A crash cannot persist credentials in
                    # plaintext or activate a channel without its key.
                    await session.flush()
                    kms = KMSService(factory, None, settings.kms_master_key)
                    await kms.generate_tenant_key_in_session(tenant.id, session)
                    cipher = VersionedEnvelopeService(factory, settings.kms_master_key)
                    config = data.whatsapp_config.model_dump()
                    tenant.whatsapp_config = await seal_channel_config(
                        tenant.id,
                        config,
                        cipher,
                        session=session,
                    )
                # Record the initiating actor without storing configuration values.
                session.add(
                    AuditLog(
                        tenant_slug=data.slug,
                        user_id=actor_id,
                        user_type="admin" if actor_id is not None else "system",
                        action="tenant_create",
                        resource_type="tenant",
                        resource_id=str(tenant.id),
                        details={"phase": "provisioning"},
                    )
                )
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                if "uq_tenants_whatsapp_phone" in str(exc.orig):
                    raise DuplicateResourceError(
                        "Cet identifiant WhatsApp est déjà attribué à une institution."
                    ) from exc
                if any(name in str(exc.orig) for name in ("ix_tenants_slug", "tenants_slug_key")):
                    raise DuplicateTenantError(data.slug) from exc
                raise

            await session.refresh(tenant)
            return tenant

    async def _create_schema(self, slug: str) -> None:
        """Clone tenant_template schema to tenant_{slug}.

        Creates the schema, copies all tables with LIKE ... INCLUDING ALL,
        then re-creates cross-table foreign key constraints.
        """
        schema = f"tenant_{slug}"
        factory = get_session_factory()
        async with factory() as session:
            await _assert_template_compatible(session)
            # Create the schema
            await session.execute(text(f"CREATE SCHEMA {schema}"))

            # Clone each table from tenant_template
            for table in _TEMPLATE_TABLES:
                await session.execute(
                    text(
                        f"CREATE TABLE {schema}.{table} "
                        f"(LIKE tenant_template.{table} INCLUDING ALL)"
                    )
                )

            # Re-create intra-schema foreign keys
            for table, constraint, column, ref_table, ref_col, on_del in _FK_CONSTRAINTS:
                await session.execute(
                    text(
                        f"ALTER TABLE {schema}.{table} "
                        f"ADD CONSTRAINT {constraint} "
                        f"FOREIGN KEY ({column}) "
                        f"REFERENCES {schema}.{ref_table}({ref_col}) "
                        f"ON DELETE {on_del}"
                    )
                )

            # Cross-schema references to shared administrators.
            for tbl, constraint, col, ref_tbl, ref_col, on_del in _CROSS_SCHEMA_FKS:
                await session.execute(
                    text(
                        f"ALTER TABLE {schema}.{tbl} "
                        f"ADD CONSTRAINT {constraint} "
                        f"FOREIGN KEY ({col}) "
                        f"REFERENCES {ref_tbl}({ref_col}) "
                        f"ON DELETE {on_del}"
                    )
                )

            await session.commit()

    async def _create_qdrant_collection(self, slug: str) -> None:
        """Create Qdrant collection kb_{slug} for vector search."""
        qdrant = get_qdrant()
        collection_name = f"kb_{slug}"
        await qdrant.create_collection(
            collection_name=collection_name,
            vectors_config=VectorParams(
                size=EMBEDDING_DIMENSION,
                distance=Distance.COSINE,
            ),
        )

    async def _create_redis_mapping(self, tenant: Tenant, phone_number_id: str) -> None:
        """Maintain a legacy mapping without duplicating credentials in Redis.

        Active webhook routing resolves the authoritative tenant in PostgreSQL.
        """
        redis = get_redis()
        mapping_data = json.dumps(
            {
                "id": str(tenant.id),
                "slug": tenant.slug,
                "name": tenant.name,
                "status": TenantStatus.active.value,
            }
        )
        await redis.set(
            f"phone_mapping:{phone_number_id}",
            mapping_data,
        )

    async def _create_minio_bucket(self, slug: str) -> None:
        """Create MinIO bucket cri-{slug}."""
        minio = get_minio()
        bucket_name = f"cri-{slug}"
        bucket_exists = await minio.bucket_exists(bucket_name)
        if not bucket_exists:
            await minio.make_bucket(bucket_name)

    async def _activate_tenant(
        self,
        tenant_id: uuid.UUID,
        *,
        slug: str,
        actor_id: uuid.UUID | None = None,
    ) -> None:
        """Activate only an unchanged provisioning record, with atomic audit."""
        factory = get_session_factory()
        async with factory() as session:
            result = await session.execute(
                update(Tenant)
                .where(
                    Tenant.id == tenant_id,
                    Tenant.slug == slug,
                    Tenant.status == TenantStatus.provisioning,
                )
                .values(status=TenantStatus.active)
            )
            if result.rowcount != 1:
                raise TenantProvisioningError("Activation impossible : institution modifiée")
            session.add(
                AuditLog(
                    tenant_slug=slug,
                    user_id=actor_id,
                    user_type="admin" if actor_id is not None else "system",
                    action="tenant_activate",
                    resource_type="tenant",
                    resource_id=str(tenant_id),
                    details={"phase": "active"},
                )
            )
            await session.commit()

    # ── Rollback helpers ──

    async def _deactivate_failed_provisioning(self, tenant_id: uuid.UUID, slug: str) -> None:
        """Keep a failed institution unavailable before compensating resources."""
        factory = get_session_factory()
        async with factory() as session:
            tenant = (
                await session.execute(
                    select(Tenant)
                    .where(Tenant.id == tenant_id, Tenant.slug == slug)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if tenant is None:
                raise TenantProvisioningError("Tenant identity not found during deactivation")
            tenant.status = TenantStatus.inactive
            # This backend-owned marker survives audit retention and prevents a
            # partially compensated tenant from being activated by a generic edit.
            tenant.public_config = {
                **(tenant.public_config or {}),
                PROVISIONING_FAILURE_MARKER: True,
            }
            await session.execute(
                update(Admin).where(Admin.tenant_id == tenant_id).values(is_active=False)
            )
            await session.commit()

    async def _rollback(
        self,
        stack: list[tuple[str, Callable[[], Coroutine[Any, Any, None]]]],
        slug: str,
    ) -> list[str]:
        """Execute recorded compensations; preserve failures for reconciliation."""
        log = self.logger.bind(slug=slug, action="rollback")
        failures = []
        for step_name, undo_fn in reversed(stack):
            try:
                await undo_fn()
                log.info("rollback_step_completed", step=step_name)
            except Exception as exc:
                failures.append(step_name)
                log.error("rollback_step_failed", step=step_name, error_type=type(exc).__name__)
        return failures

    async def _drop_schema(self, slug: str) -> None:
        schema = f"tenant_{slug}"
        factory = get_session_factory()
        async with factory() as session:
            await session.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
            await session.commit()

    async def _delete_qdrant_collection(self, slug: str) -> None:
        qdrant = get_qdrant()
        await qdrant.delete_collection(collection_name=f"kb_{slug}")

    async def _delete_redis_mapping(self, phone_number_id: str) -> None:
        redis = get_redis()
        await redis.delete(f"phone_mapping:{phone_number_id}")

    async def _delete_minio_bucket(self, slug: str) -> None:
        minio = get_minio()
        bucket_name = f"cri-{slug}"
        if await minio.bucket_exists(bucket_name):
            await minio.remove_bucket(bucket_name)

    async def _empty_and_remove_bucket(self, slug: str) -> None:
        """Empty and remove a MinIO bucket (for deprovisioning)."""
        minio = get_minio()
        bucket_name = f"cri-{slug}"
        if not await minio.bucket_exists(bucket_name):
            return

        # List and delete all objects before removing bucket.
        # miniopy_async.list_objects returns an async iterator directly
        # (not a coroutine), so no await on the call itself.
        objects = minio.list_objects(bucket_name, recursive=True)
        async for obj in objects:
            # miniopy_async yields None for an empty page.
            if obj is not None:
                await minio.remove_object(bucket_name, obj.object_name)

        await minio.remove_bucket(bucket_name)
