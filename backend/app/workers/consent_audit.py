"""Staged dedicated ARQ worker. No production service enables it yet."""
from arq.connections import RedisSettings
from arq.cron import cron
import structlog

from app.core.config import get_settings
from app.services.audit.consent_outbox import deliver_next_consent_audit

logger = structlog.get_logger()
MAX_PER_RUN = 50


async def recover_consent_audits(_ctx: dict) -> dict[str, int]:
    counts = {"delivered": 0, "deferred": 0}
    for _ in range(MAX_PER_RUN):
        outcome = await deliver_next_consent_audit()
        if outcome == "idle":
            break
        counts[outcome] += 1
    logger.info("consent_audit_recovery_complete", **counts)
    return counts


async def startup(_ctx: dict) -> None:
    from app.core.database import get_engine
    from app.core.logging import setup_logging

    setup_logging()
    get_engine()


async def shutdown(_ctx: dict) -> None:
    from app.core.database import close_engine

    await close_engine()


def _redis_settings() -> RedisSettings:
    settings = get_settings()
    return RedisSettings(host=settings.redis_host, port=settings.redis_port, password=settings.redis_password)


class WorkerSettings:
    queue_name = "arq:queue:consent-audit"
    functions: list = []
    cron_jobs = [cron(recover_consent_audits, second=0)]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = _redis_settings()
    max_jobs = 1
    job_timeout = 90
