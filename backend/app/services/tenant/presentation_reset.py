"""Safe, tenant-scoped preparation for an external ONSSA demonstration.

This is intentionally an operator-only service.  It never accepts an
arbitrary tenant slug, and an apply run is tied to the digest of a fresh
read-only inventory.  If an operation fails, the tenant remains inactive so
that an operator can restore the verified backup rather than exposing a
partially reset presentation tenant.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import ValidationError
from sqlalchemy import delete, func, select, update

from app.core.database import get_session_factory
from app.core.minio import get_minio
from app.core.redis import get_redis
from app.core.tenant import TenantContext
from app.models import (
    Admin,
    AgentReplyOutboxEvent,
    Campaign,
    CampaignRecipient,
    Contact,
    Conversation,
    Dossier,
    DossierHistory,
    DossierImportRequest,
    Escalation,
    Feedback,
    IncentiveCategory,
    IncentiveItem,
    InternalWhitelist,
    KBDocument,
    Message,
    NotificationOutboxEvent,
    RAGEvaluationCase,
    RAGEvaluationRun,
    SyncConfig,
    SyncLog,
    Tenant,
    UnansweredQuestion,
    WhatsAppInboxEvent,
    WhatsAppStatusEvent,
)
from app.models.audit import AuditLog
from app.models.enums import AdminRole, KBDocumentStatus, TenantStatus
from app.schemas.admin import AdminCreate
from app.services.auth.service import AuthService
from app.services.auth.session_manager import get_session_manager

ONSSA_SLUG = "onssa"
OFFICIAL_HOSTS = frozenset({"onssa.gov.ma", "www.onssa.gov.ma", "eservice.onssa.gov.ma"})


class PresentationPreparationError(RuntimeError):
    """An operator precondition for the presentation reset was not met."""


@dataclass(frozen=True, slots=True)
class ManifestSource:
    title: str
    url: str


@dataclass(frozen=True, slots=True)
class PresentationPlan:
    tenant_id: str
    slug: str
    preserved_document_ids: tuple[str, ...]
    unexpected_document_ids: tuple[str, ...]
    missing_manifest_sources: tuple[str, ...]
    tenant_row_counts: dict[str, int]
    public_row_counts: dict[str, int]
    active_admin_ids: tuple[str, ...]
    digest: str
    quarantine_document_ids: tuple[str, ...] = ()
    document_revision: str = ""

    @property
    def safe_to_apply(self) -> bool:
        return bool(self.preserved_document_ids) and not self.unexpected_document_ids

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["safe_to_apply"] = self.safe_to_apply
        return data


# Child tables precede parents, so foreign-key constraints are respected without
# disabling triggers.  KB tables are deliberately absent: the approved corpus is
# never touched by this command.
TENANT_CLEANUP_MODELS = (
    CampaignRecipient,
    Feedback,
    Escalation,
    Message,
    Conversation,
    DossierHistory,
    Dossier,
    SyncLog,
    SyncConfig,
    Contact,
    UnansweredQuestion,
    RAGEvaluationRun,
    RAGEvaluationCase,
    IncentiveItem,
    IncentiveCategory,
    InternalWhitelist,
    Campaign,
)

PUBLIC_CLEANUP_MODELS = (
    AgentReplyOutboxEvent,
    DossierImportRequest,
    NotificationOutboxEvent,
    WhatsAppInboxEvent,
    WhatsAppStatusEvent,
)


def load_official_manifest(path: Path) -> tuple[ManifestSource, ...]:
    """Load a reviewed ONSSA manifest, rejecting arbitrary web sources."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        sources = raw["sources"]
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise PresentationPreparationError("Manifeste ONSSA illisible.") from exc

    parsed: list[ManifestSource] = []
    seen: set[tuple[str, str]] = set()
    for source in sources:
        if not isinstance(source, dict):
            raise PresentationPreparationError("Entrée de manifeste ONSSA invalide.")
        title = source.get("title")
        url = source.get("url")
        if not isinstance(title, str) or not title.strip() or not isinstance(url, str):
            raise PresentationPreparationError("Source ONSSA incomplète dans le manifeste.")
        url = url.strip()
        parsed_url = urlsplit(url)
        if parsed_url.scheme != "https" or parsed_url.hostname not in OFFICIAL_HOSTS:
            raise PresentationPreparationError("Le manifeste contient une source non officielle.")
        key = (title.strip(), url)
        if key in seen:
            raise PresentationPreparationError("Le manifeste contient une source dupliquée.")
        seen.add(key)
        parsed.append(ManifestSource(*key))

    if not parsed:
        raise PresentationPreparationError("Le manifeste ONSSA ne contient aucune source.")
    return tuple(parsed)


def _digest_payload(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


async def _tenant_row_counts(tenant: TenantContext) -> dict[str, int]:
    counts: dict[str, int] = {}
    async with tenant.db_session() as session:
        for model in TENANT_CLEANUP_MODELS:
            counts[model.__tablename__] = int(
                (await session.scalar(select(func.count()).select_from(model))) or 0
            )
    return counts


async def _public_row_counts(tenant_id: object) -> dict[str, int]:
    counts: dict[str, int] = {}
    async with get_session_factory()() as session:
        for model in PUBLIC_CLEANUP_MODELS:
            counts[model.__tablename__] = int(
                (
                    await session.scalar(
                        select(func.count()).select_from(model).where(model.tenant_id == tenant_id)
                    )
                )
                or 0
            )
    return counts


def _document_revision(documents: Iterable[KBDocument]) -> str:
    return _digest_payload({
        str(doc.id): [
            doc.title, doc.source_url, doc.status.value, doc.content_hash,
            doc.file_path, doc.active_index_version, doc.updated_at.isoformat(),
        ]
        for doc in documents
    })


def _classify_documents(
    documents: list[KBDocument],
    sources: tuple[ManifestSource, ...],
    quarantine_ids: tuple[uuid.UUID, ...],
) -> tuple[list[str], list[str], list[str], list[str]]:
    expected = {(source.title, source.url) for source in sources}
    present = {(doc.title, doc.source_url) for doc in documents}
    preserved, unexpected, quarantinable = [], [], []
    requested = set(quarantine_ids)
    for doc in documents:
        listed = (doc.title, doc.source_url) in expected
        if doc.id in requested and not listed and doc.status != KBDocumentStatus.rejected:
            quarantinable.append(str(doc.id))
        elif listed and doc.status == KBDocumentStatus.indexed:
            preserved.append(str(doc.id))
        elif listed or doc.status != KBDocumentStatus.rejected:
            unexpected.append(str(doc.id))
    if set(quarantinable) != {str(doc_id) for doc_id in requested}:
        raise PresentationPreparationError(
            "Le retrait exige des identifiants existants de documents hors manifeste."
        )
    return (
        sorted(preserved),
        sorted(unexpected),
        sorted(quarantinable),
        sorted(title for title, url in expected if (title, url) not in present),
    )


async def build_presentation_plan(
    manifest_path: Path, *, quarantine_ids: tuple[uuid.UUID, ...] = ()
) -> PresentationPlan:
    """Create a read-only reset plan for the single ONSSA presentation tenant."""
    sources = load_official_manifest(manifest_path)
    async with get_session_factory()() as session:
        tenant = (
            await session.execute(select(Tenant).where(Tenant.slug == ONSSA_SLUG))
        ).scalar_one_or_none()
        if tenant is None:
            raise PresentationPreparationError("Tenant ONSSA introuvable.")
        admins = list(
            (
                await session.execute(
                    select(Admin.id).where(Admin.tenant_id == tenant.id, Admin.is_active.is_(True))
                )
            ).scalars()
        )

    context = TenantContext(
        id=tenant.id,
        slug=tenant.slug,
        name=tenant.name,
        status=tenant.status.value,
        whatsapp_config=None,
    )
    async with context.db_session() as session:
        documents = list((await session.execute(select(KBDocument))).scalars())

    preserved, unexpected, quarantined, missing = _classify_documents(
        documents, sources, quarantine_ids
    )
    payload = {
        "tenant_id": str(tenant.id),
        "slug": tenant.slug,
        "preserved_document_ids": preserved,
        "unexpected_document_ids": unexpected,
        "quarantine_document_ids": quarantined,
        "missing_manifest_sources": missing,
        "document_revision": _document_revision(documents),
        "tenant_row_counts": await _tenant_row_counts(context),
        "public_row_counts": await _public_row_counts(tenant.id),
        "active_admin_ids": sorted(str(admin_id) for admin_id in admins),
    }
    return PresentationPlan(**payload, digest=_digest_payload(payload))


async def _clear_tenant_redis_keys(slug: str) -> int:
    """Remove only tenant-prefixed cache and queued-job keys."""
    redis = get_redis()
    cursor = 0
    removed = 0
    while True:
        cursor, keys = await redis.scan(cursor=cursor, match=f"{slug}:*", count=200)
        if keys:
            removed += await redis.delete(*keys)
        if cursor == 0:
            return removed


async def _deactivate_sessions(admin_ids: list[str]) -> None:
    manager = get_session_manager()
    for admin_id in admin_ids:
        await manager.invalidate_session(admin_id)


async def _remove_test_import_objects(tenant: TenantContext) -> int:
    """Remove manual dossier imports and preserve all other bucket objects."""
    async with tenant.db_session() as session:
        paths = list(
            (
                await session.execute(
                    select(KBDocument.file_path)
                )
            ).scalars()
        )
    protected_paths = {path for path in paths if path}
    minio = get_minio()
    removed = 0
    objects = minio.list_objects(tenant.minio_bucket, prefix="imports/manual/", recursive=True)
    async for obj in objects:
        if (
            obj is not None
            and obj.object_name.startswith("imports/manual/")
            and obj.object_name not in protected_paths
        ):
            await minio.remove_object(tenant.minio_bucket, obj.object_name)
            removed += 1
    return removed


async def apply_presentation_plan(
    plan: PresentationPlan,
    *,
    confirmation_digest: str,
    admin_email: str,
    admin_full_name: str,
    password: str,
) -> dict[str, int]:
    """Apply a verified plan and create the sole active ONSSA admin account.

    The caller must stop writers before invoking this function.  Any failure
    leaves the tenant inactive; it is intentionally not auto-reactivated.
    """
    if plan.slug != ONSSA_SLUG or confirmation_digest != plan.digest:
        raise PresentationPreparationError("Confirmation d'inventaire invalide.")
    if not plan.safe_to_apply:
        raise PresentationPreparationError(
            "Le corpus ne contient aucun document officiel indexé ou contient un document inattendu."
        )
    tenant_id = uuid.UUID(plan.tenant_id)
    try:
        account = AdminCreate(
            email=admin_email.strip(),
            full_name=admin_full_name.strip(),
            password=password,
            role=AdminRole.admin_tenant,
            tenant_id=tenant_id,
        )
    except ValidationError:
        raise PresentationPreparationError(
            "Identité ou mot de passe non conforme à la politique des comptes administrateur."
        ) from None
    password_hash = AuthService.hash_password(account.password)

    # Discover unavailable dependencies before touching database records.
    if not await get_redis().ping() or not await get_minio().bucket_exists("cri-onssa"):
        raise PresentationPreparationError("Redis ou le bucket ONSSA est indisponible.")

    async with get_session_factory()() as session:
        tenant = (
            await session.execute(
                select(Tenant).where(Tenant.id == tenant_id).with_for_update()
            )
        ).scalar_one_or_none()
        if tenant is None or tenant.slug != ONSSA_SLUG:
            raise PresentationPreparationError("Tenant ONSSA modifié depuis l'inventaire.")
        if tenant.status != TenantStatus.active:
            raise PresentationPreparationError(
                "Le tenant ONSSA doit être restauré ou réconcilié avant une nouvelle purge."
            )
        existing = (await session.execute(select(Admin).where(Admin.email == account.email))).scalar_one_or_none()
        if existing is not None:
            raise PresentationPreparationError("L'adresse du compte de présentation est déjà utilisée.")
        tenant.status = TenantStatus.inactive
        await session.commit()

    context = TenantContext(
        id=tenant.id,
        slug=tenant.slug,
        name=tenant.name,
        status=TenantStatus.inactive.value,
        whatsapp_config=None,
    )
    try:
        async with context.db_session() as session:
            documents = list((await session.scalars(select(KBDocument).with_for_update())).all())
            if _document_revision(documents) != plan.document_revision:
                raise PresentationPreparationError("Le corpus a changé depuis l'inventaire.")
            quarantine_ids = {uuid.UUID(value) for value in plan.quarantine_document_ids}
            for doc in documents:
                if doc.id in quarantine_ids:
                    doc.status = KBDocumentStatus.rejected
                    doc.error_message = "Retiré de la recherche lors de la préparation de la démonstration."
            for model in PUBLIC_CLEANUP_MODELS:
                await session.execute(delete(model).where(model.tenant_id == tenant.id))
            for model in TENANT_CLEANUP_MODELS:
                await session.execute(delete(model))

        minio_objects_removed = await _remove_test_import_objects(context)
        redis_keys_removed = await _clear_tenant_redis_keys(ONSSA_SLUG)

        async with get_session_factory()() as session:
            tenant = (
                await session.execute(
                    select(Tenant).where(Tenant.id == context.id).with_for_update()
                )
            ).scalar_one()
            old_admin_ids = [
                str(value)
                for value in (
                    await session.execute(
                        select(Admin.id).where(Admin.tenant_id == tenant.id, Admin.is_active.is_(True))
                    )
                ).scalars()
            ]
            await _deactivate_sessions(old_admin_ids)
            new_admin = Admin(
                email=account.email,
                password_hash=password_hash,
                full_name=account.full_name,
                role=AdminRole.admin_tenant,
                tenant_id=tenant.id,
                is_active=True,
            )
            session.add(new_admin)
            await session.flush()
            await session.execute(
                update(Admin)
                .where(Admin.tenant_id == tenant.id, Admin.id != new_admin.id)
                .values(is_active=False)
            )
            tenant.whatsapp_config = None
            tenant.public_config = {**(tenant.public_config or {}), "web_enabled": True}
            tenant.status = TenantStatus.active
            session.add(
                AuditLog(
                    tenant_slug=ONSSA_SLUG,
                    user_id=None,
                    user_type="system",
                    action="delete",
                    resource_type="presentation_reset",
                    resource_id=str(new_admin.id),
                    details={
                        "tenant_rows": plan.tenant_row_counts,
                        "public_rows": plan.public_row_counts,
                        "minio_objects_removed": minio_objects_removed,
                        "redis_keys_removed": redis_keys_removed,
                        "preserved_documents": len(plan.preserved_document_ids),
                        "quarantined_documents": len(plan.quarantine_document_ids),
                        "deactivated_admins": len(old_admin_ids),
                    },
                )
            )
            await session.commit()
    except Exception:
        # Do not reopen a tenant whose reset was interrupted or partially applied.
        raise

    return {
        "preserved_documents": len(plan.preserved_document_ids),
        "quarantined_documents": len(plan.quarantine_document_ids),
        "minio_objects_removed": minio_objects_removed,
        "redis_keys_removed": redis_keys_removed,
        "deactivated_admins": len(old_admin_ids),
    }


def password_from_environment() -> str:
    """Read the one-time password without exposing it via command arguments."""
    return os.environ.get("ONSSA_PRESENTATION_ADMIN_PASSWORD", "")

