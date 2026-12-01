"""Read-only inventory for a quiesced dossier cutover.

An empty result is NOT a lock: stop every old producer and consumer before
using it as a cutover gate, and prevent them from restarting until new mode is
established. Unknown states, inaccessible stores, and provisioning tenants
fail closed. Output contains counts only, never tenant names or object keys.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass

from sqlalchemy import func, select

from app.core.arq import DOSSIER_IMPORT_QUEUE
from app.core.database import close_engine, get_session_factory
from app.core.minio import init_minio
from app.core.redis import close_redis, init_redis
from app.core.tenant import TenantContext
from app.models.dossier_import_request import DossierImportRequest
from app.models.enums import SyncStatus, TenantStatus
from app.models.notification_outbox import NotificationOutboxEvent
from app.models.notification_transition import NotificationTransition
from app.models.sync import SyncConfig, SyncLog
from app.models.tenant import Tenant


@dataclass(frozen=True, slots=True)
class CutoverInventory:
    provisioning_tenants: int
    scheduled_configs: int
    unfinished_syncs: int
    buckets_with_pending_files: int
    redis_notification_items: int
    import_queue_items: int
    durable_requests: int
    durable_transitions: int
    durable_notifications: int

    @property
    def clear(self) -> bool:
        return not any(asdict(self).values())


async def collect_inventory(redis, minio) -> CutoverInventory:
    """Fail on any backend error instead of interpreting it as an empty store."""
    factory = get_session_factory()
    async with factory() as session:
        tenants = (
            await session.execute(select(Tenant.id, Tenant.slug, Tenant.name, Tenant.status))
        ).all()
        provisioning = sum(row.status == TenantStatus.provisioning for row in tenants)
        counts = []
        for model in (DossierImportRequest, NotificationTransition, NotificationOutboxEvent):
            counts.append(int(await session.scalar(select(func.count()).select_from(model))))

    queued = int(await redis.zcard(DOSSIER_IMPORT_QUEUE))
    old_notifications = 0
    async for key in redis.scan_iter(match="*:notification:dossier_changes", count=100):
        # Redis raises WRONGTYPE for a corrupted key; this must fail closed.
        old_notifications += int(await redis.llen(key))

    scheduled = unfinished = buckets_with_files = 0
    for tenant_id, slug, name, status in tenants:
        if status == TenantStatus.provisioning:
            continue
        tenant = TenantContext(tenant_id, slug, name, status.value, None)
        async with tenant.db_session() as session:
            configs = (
                await session.execute(
                    select(SyncConfig.schedule_cron, SyncConfig.watched_folder).where(
                        SyncConfig.is_active.is_(True)
                    )
                )
            ).all()
            scheduled += sum(config.schedule_cron is not None for config in configs)
            unfinished += int(
                await session.scalar(
                    select(func.count())
                    .select_from(SyncLog)
                    .where(SyncLog.status.in_((SyncStatus.pending, SyncStatus.running)))
                )
            )
        # An unqueued upload may have been accepted before a Redis failure. Do
        # not guess whether it was processed: require explicit reconciliation.
        if not await minio.bucket_exists(tenant.minio_bucket):
            raise RuntimeError("Tenant import bucket unavailable")
        prefixes = {"imports/pending/"}
        prefixes.update(config.watched_folder for config in configs if config.watched_folder)
        for prefix in prefixes:
            found = False
            async for obj in minio.list_objects(tenant.minio_bucket, prefix=prefix, recursive=True):
                # miniopy_async yields None for an empty page before ending.
                if obj is None:
                    continue
                if not getattr(obj, "object_name", None):
                    raise RuntimeError("Invalid object listing response")
                found = True
                break
            if found:
                buckets_with_files += 1
                break

    return CutoverInventory(
        provisioning_tenants=provisioning,
        scheduled_configs=scheduled,
        unfinished_syncs=unfinished,
        buckets_with_pending_files=buckets_with_files,
        redis_notification_items=old_notifications,
        import_queue_items=queued,
        durable_requests=counts[0],
        durable_transitions=counts[1],
        durable_notifications=counts[2],
    )


async def main() -> int:
    redis = await init_redis()
    try:
        result = await collect_inventory(redis, init_minio())
        print(json.dumps({**asdict(result), "clear": result.clear}, sort_keys=True))
        return 0 if result.clear else 2
    finally:
        await close_redis()
        await close_engine()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
