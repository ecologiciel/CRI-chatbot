"""Short-lived worker signal; this does not prove delivery."""

import asyncio

import structlog
from sqlalchemy import text

from app.core.config import get_settings
from app.core.database import get_session_factory
from app.core.redis import get_redis

HEARTBEAT_KEY = "system:dossier_notification:worker_heartbeat"
HEARTBEAT_TTL_SECONDS = 45
HEARTBEAT_INTERVAL_SECONDS = 10
logger = structlog.get_logger()


async def publish_presence() -> None:
    if not get_settings().notification_outbox_enabled:
        return
    async with get_session_factory()() as session:
        await session.execute(
            text(
                "SELECT failure_count, retry_after, reason_code FROM public.notification_transitions WHERE false"
            )
        )
        await session.execute(
            text(
                "SELECT origin, source_transition_id, dispatch_started_at FROM public.notification_outbox_events WHERE false"
            )
        )
    await get_redis().set(HEARTBEAT_KEY, "1", ex=HEARTBEAT_TTL_SECONDS)


async def presence_loop() -> None:
    while True:
        try:
            await publish_presence()
        except Exception as exc:
            logger.warning("notification_presence_failed", error_type=type(exc).__name__)
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
