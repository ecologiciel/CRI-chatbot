"""Opt-in worker for durable dossier notifications; not enabled by default."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from time import monotonic

import structlog
from arq import cron

from app.core.config import get_settings
from app.core.database import get_session_factory
from app.scripts.worker_heartbeat import heartbeat_key
from app.services.crypto.versioned_envelope import VersionedEnvelopeService
from app.services.notification.delivery import deliver_notification
from app.services.notification.leases import (
    NotificationLeaseLostError,
    claim_next_notification,
    quarantine_expired_notifications,
    quarantine_notification,
)
from app.services.notification.presence import presence_loop
from app.services.notification.transition_processor import (
    process_next_transition,
    record_transition_failure,
)
from app.services.whatsapp.sender import WhatsAppSenderService
from app.workers.notification import _get_redis_settings
from app.workers.notification import shutdown as infrastructure_shutdown
from app.workers.notification import startup as infrastructure_startup

logger = structlog.get_logger()


async def startup(ctx: dict) -> None:
    settings = get_settings()
    if settings.is_production and settings.runtime_role != "dossier_outbox":
        raise RuntimeError("Notification worker requires its dedicated runtime role")
    await infrastructure_startup(ctx)
    ctx["dossier_notification_presence"] = asyncio.create_task(presence_loop())


async def shutdown(ctx: dict) -> None:
    task = ctx.pop("dossier_notification_presence", None)
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    await infrastructure_shutdown(ctx)


async def process_one_notification(ctx: dict) -> str:
    """Commit the claim before attempting delivery; never requeue it."""
    settings = get_settings()
    if not settings.notification_outbox_enabled:
        return "disabled"
    factory = get_session_factory()
    async with factory() as session:
        claim = await claim_next_notification(session, lease_seconds=120)
        await session.commit()
    if claim is None:
        return "empty"
    try:
        cipher = VersionedEnvelopeService(factory, settings.kms_master_key)
        return await deliver_notification(claim, cipher=cipher, sender=WhatsAppSenderService())
    except NotificationLeaseLostError:
        # A concurrent invocation may own this claim; never change its state.
        return "lease_lost"
    except Exception as exc:
        logger.warning(
            "notification_execution_failed", event_id=str(claim.id), error_type=type(exc).__name__
        )
        try:
            async with factory() as session:
                await quarantine_notification(session, claim)
                await session.commit()
            return "uncertain"
        except NotificationLeaseLostError:
            return "lease_lost"
        except Exception as mark_exc:
            logger.error(
                "notification_quarantine_failed",
                event_id=str(claim.id),
                error_type=type(mark_exc).__name__,
            )
            return "await_reaper"


async def drain_notifications(ctx: dict) -> dict[str, int]:
    started = monotonic()
    outcomes: dict[str, int] = {}
    for index in range(10):
        if index and monotonic() - started >= 30:
            break
        conversion = await convert_one_transition()
        outcome = await process_one_notification(ctx)
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        if outcome == "disabled" or (
            outcome == "empty" and conversion in {"empty", "disabled", "error"}
        ):
            break
    return outcomes


async def convert_one_transition() -> str:
    settings = get_settings()
    if not settings.notification_outbox_enabled:
        return "disabled"
    factory = get_session_factory()
    session = None
    try:
        async with factory() as session:
            outcome = await process_next_transition(
                session, cipher=VersionedEnvelopeService(factory, settings.kms_master_key)
            )
            await session.commit()
            return outcome
    except Exception as exc:
        logger.error("notification_transition_failed", error_type=type(exc).__name__)
        event_id = (
            session.sync_session.info.get("notification_transition_id")
            if session is not None
            else None
        )
        if event_id is not None:
            try:
                async with factory() as failure_session:
                    await record_transition_failure(
                        failure_session, event_id, error_type=type(exc).__name__
                    )
                    await failure_session.commit()
            except Exception as mark_exc:
                logger.error(
                    "notification_transition_failure_unrecorded", error_type=type(mark_exc).__name__
                )
        return "error"


async def recover_expired_notifications(ctx: dict) -> int:
    """Recover expired leases even while accepting new work is disabled."""
    async with get_session_factory()() as session:
        count = await quarantine_expired_notifications(session, limit=100)
        await session.commit()
    if count:
        logger.warning("notification_claims_quarantined", count=count)
    return count


class WorkerSettings:
    health_check_interval = 30
    health_check_key = heartbeat_key("dossier-outbox")
    functions: list = []
    cron_jobs = [
        cron(drain_notifications, second={0, 10, 20, 30, 40, 50}),
        cron(recover_expired_notifications, minute=set(range(0, 60, 5))),
    ]
    queue_name = "arq:notification-outbox"
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = _get_redis_settings()
    max_jobs = 1
    job_timeout = 120
    job_completion_wait = 75
    max_tries = 1
