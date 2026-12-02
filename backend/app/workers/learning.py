"""ARQ worker for supervised learning — Qdrant reinjection.

Runs as a separate process: arq app.workers.learning.WorkerSettings

Publication is paused until reviewed answers have durable source lineage and
explicit authorization for embedding.
"""

from __future__ import annotations

import uuid as uuid_lib

import structlog
from arq.connections import RedisSettings
from arq.cron import cron
from sqlalchemy import func, select

from app.core.arq import LEARNING_QUEUE
from app.core.config import get_settings
from app.core.tenant_lifecycle import protect_ingestion
from app.models.enums import KBDocumentStatus, UnansweredStatus
from app.models.feedback import UnansweredQuestion
from app.models.kb import KBChunk, KBDocument

logger = structlog.get_logger()

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

LEARNING_DOC_TITLE = "Apprentissage supervisé"
LEARNING_DOC_SOURCE = "learning://supervised"


# ---------------------------------------------------------------------------
# Lifecycle hooks (called by ARQ)
# ---------------------------------------------------------------------------


async def startup(ctx: dict) -> None:
    """Initialize infrastructure for the learning worker process."""
    from app.core.database import get_engine
    from app.core.logging import setup_logging
    from app.core.qdrant import init_qdrant
    from app.core.redis import init_redis
    from app.services.crypto.startup_guard import verify_kms_on_startup

    setup_logging()
    get_engine()
    await verify_kms_on_startup()
    await init_redis()
    await init_qdrant()
    logger.info("learning_worker_started")


async def shutdown(ctx: dict) -> None:
    """Clean up connections on worker stop."""
    from app.core.database import close_engine
    from app.core.qdrant import close_qdrant
    from app.core.redis import close_redis

    await close_qdrant()
    await close_redis()
    await close_engine()
    logger.info("learning_worker_stopped")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _get_or_create_learning_document(session, tenant_slug: str) -> KBDocument:
    """Get or create the synthetic KBDocument for supervised learning chunks.

    Each tenant gets exactly one document with source_url='learning://supervised'.
    All learning-injected chunks attach to this document, preserving FK integrity
    on the KBChunk.document_id (non-nullable) column.

    Args:
        session: Active tenant-scoped DB session.
        tenant_slug: Tenant slug (for logging only).

    Returns:
        The existing or newly created KBDocument.
    """
    result = await session.execute(
        select(KBDocument).where(
            KBDocument.source_url == LEARNING_DOC_SOURCE,
        ),
    )
    doc = result.scalar_one_or_none()

    if doc is None:
        doc = KBDocument(
            title=LEARNING_DOC_TITLE,
            source_url=LEARNING_DOC_SOURCE,
            category="learning",
            language="fr",
            status=KBDocumentStatus.indexed,
            active_index_version=1,
            chunk_count=0,
        )
        session.add(doc)
        await session.flush()  # Get doc.id before creating chunks
        logger.info(
            "learning_document_created",
            document_id=str(doc.id),
            tenant=tenant_slug,
        )

    return doc


async def _next_chunk_index(session, document_id: uuid_lib.UUID) -> int:
    """Compute the next chunk_index for a given document.

    Args:
        session: Active tenant-scoped DB session.
        document_id: UUID of the parent KBDocument.

    Returns:
        Next chunk_index (0 if no chunks exist yet).
    """
    result = await session.execute(
        select(func.coalesce(func.max(KBChunk.chunk_index), -1) + 1).where(
            KBChunk.document_id == document_id,
        ),
    )
    return result.scalar_one()


# ---------------------------------------------------------------------------
# Task
# ---------------------------------------------------------------------------


async def reinject_learning_task(
    ctx: dict,
    tenant_slug: str,
    question_id: str,
) -> dict:
    """Keep tenant removal excluded while a reviewed answer is published."""
    from app.core.tenant import TenantResolver

    tenant = await TenantResolver.from_slug(tenant_slug)
    async with protect_ingestion(tenant):
        return await _reinject_learning_locked(ctx, tenant, question_id)


async def _reinject_learning_locked(ctx: dict, tenant, question_id: str) -> dict:
    """Validate a queued task without publishing while authorization is absent."""
    tenant_slug = tenant.slug
    log = logger.bind(
        task="reinject_learning",
        tenant=tenant_slug,
        question_id=question_id,
    )

    # Fetch the question after acquiring and validating the lifecycle lock.
    async with tenant.db_session() as session:
        result = await session.execute(
            select(UnansweredQuestion).where(
                UnansweredQuestion.id == uuid_lib.UUID(question_id),
            ),
        )
        question = result.scalar_one_or_none()

        if question is None:
            log.warning("question_not_found")
            return {"status": "not_found"}

        # 3. Idempotency guard
        if question.status == UnansweredStatus.injected:
            log.info("question_already_injected")
            return {"status": "already_injected"}

        # 4. Validate status
        if question.status not in (
            UnansweredStatus.approved,
            UnansweredStatus.modified,
        ):
            log.warning("invalid_status", status=question.status.value)
            return {
                "status": "invalid_status",
                "reason": question.status.value,
            }

        if not question.proposed_answer:
            log.error("no_proposed_answer")
            return {"status": "no_answer"}

        if not question.reviewed_by:
            log.warning("missing_reviewer")
            return {"status": "missing_reviewer"}

        # Reviewed answers currently have no durable source/version binding or
        # explicit authorization for embedding. Never transmit or publish
        # them until these decisions can be rechecked atomically.
        log.warning("learning_publication_authorization_required")
        return {"status": "authorization_required"}

async def recover_approved_questions(ctx: dict) -> int:
    """Keep reviewed records for later; do not requeue while publication is paused."""
    logger.info("learning_recovery_paused", reason="source_authorization_required")
    return 0


# ---------------------------------------------------------------------------
# ARQ WorkerSettings — entry point for `arq app.workers.learning.WorkerSettings`
# ---------------------------------------------------------------------------


def _get_redis_settings() -> RedisSettings:
    """Build ARQ RedisSettings from app config."""
    settings = get_settings()
    return RedisSettings(
        host=settings.redis_host,
        port=settings.redis_port,
        password=settings.redis_password,
    )


class WorkerSettings:
    """ARQ worker configuration for supervised learning reinjection."""

    functions = [reinject_learning_task]
    queue_name = LEARNING_QUEUE
    cron_jobs = [cron(recover_approved_questions, minute={0, 10, 20, 30, 40, 50})]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = _get_redis_settings()
    max_jobs = 5
    job_timeout = 120  # 2 minutes (embed + upsert, much faster than ingestion)
    job_completion_wait = 150  # Finish in-flight jobs on a graceful shutdown.
    max_tries = 3
