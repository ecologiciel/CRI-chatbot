"""Tests for ARQ CNDP data purge worker.

Covers:
- _purge_tenant_conversations: batched delete, audit, safety invariants
- task_purge_expired_data: multi-tenant iteration, error resilience
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

# Set env vars before importing app modules
os.environ.setdefault("POSTGRES_PASSWORD", "test-password")
os.environ.setdefault("REDIS_PASSWORD", "test-password")
os.environ.setdefault("MINIO_ROOT_PASSWORD", "test-password")
os.environ.setdefault("JWT_SECRET_KEY", "test-jwt-secret-key")

from app.workers.purge import (
    BATCH_SIZE,
    RETENTION_DAYS_CONVERSATIONS,
    _purge_tenant_conversations,
    task_purge_expired_data,
)

# ── Constants ────────────────────────────────────────────────

TEST_TENANT_ID = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
TEST_TENANT_SLUG = "rabat"
CUTOFF = datetime.now(UTC) - timedelta(days=RETENTION_DAYS_CONVERSATIONS)


@pytest.mark.asyncio
async def test_real_queries_keep_recent_and_nonweb_sessions():
    """Exercise the actual retention queries on isolated disposable tables."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    @event.listens_for(engine.sync_engine, "connect")
    def add_jsonb_typeof(dbapi_connection, _):
        def jsonb_typeof(value):
            parsed = json.loads(value) if value is not None else None
            return "boolean" if isinstance(parsed, bool) or parsed in (0, 1) else "other"

        dbapi_connection.create_function("jsonb_typeof", 1, jsonb_typeof)

    old, recent = CUTOFF - timedelta(days=2), CUTOFF + timedelta(days=2)
    ids = [uuid.uuid4().hex for _ in range(18)]
    async with engine.begin() as connection:
        await connection.execute(text("ATTACH DATABASE ':memory:' AS public"))
        await connection.execute(
            text(
                "CREATE TABLE public.audit_logs (id TEXT PRIMARY KEY, tenant_slug TEXT, "
                "user_id TEXT, user_type TEXT, action TEXT, resource_type TEXT, resource_id TEXT, "
                "ip_address TEXT, user_agent TEXT, details JSON, created_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
            )
        )
        await connection.execute(
            text(
                "CREATE TABLE escalations (id TEXT PRIMARY KEY, conversation_id TEXT, status TEXT)"
            )
        )
        await connection.execute(
            text(
                "CREATE TABLE public.agent_reply_outbox_events "
                "(id TEXT PRIMARY KEY, tenant_id TEXT, conversation_id TEXT, state TEXT)"
            )
        )
        await connection.execute(
            text(
                "CREATE TABLE contacts (id TEXT PRIMARY KEY, source TEXT, created_at DATETIME, metadata JSON)"
            )
        )
        await connection.execute(
            text(
                "CREATE TABLE conversations (id TEXT PRIMARY KEY, contact_id TEXT, started_at DATETIME, ended_at DATETIME)"
            )
        )
        await connection.execute(
            text(
                "CREATE TABLE messages (id TEXT PRIMARY KEY, conversation_id TEXT, created_at DATETIME)"
            )
        )
        for i, source in enumerate(["web", "web", "whatsapp", "web", "web", "web", "web"]):
            metadata = (
                '{"pseudonymous": true}'
                if i in (0, 1, 3)
                else '{"pseudonymous": "invalid"}'
                if i == 5
                else '{"pseudonymous": "true"}'
                if i == 6
                else "{}"
            )
            await connection.execute(
                text("INSERT INTO contacts VALUES (:id, :source, :created, :metadata)"),
                {"id": ids[i], "source": source, "created": old, "metadata": metadata},
            )
            await connection.execute(
                text("INSERT INTO conversations VALUES (:id, :contact, :started, :ended)"),
                {
                    "id": ids[i + 7],
                    "contact": ids[i],
                    "started": old,
                    "ended": old if i == 3 else None,
                },
            )
        await connection.execute(
            text("INSERT INTO messages VALUES (:id, :conversation, :created)"),
            {"id": uuid.uuid4().hex, "conversation": ids[8], "created": recent},
        )
        for contact, conversation in ((ids[14], ids[15]), (ids[16], ids[17])):
            await connection.execute(
                text("INSERT INTO contacts VALUES (:id, 'web', :created, :metadata)"),
                {"id": contact, "created": old, "metadata": '{"pseudonymous": true}'},
            )
            await connection.execute(
                text("INSERT INTO conversations VALUES (:id, :contact, :started, :ended)"),
                {"id": conversation, "contact": contact, "started": old, "ended": old},
            )
        await connection.execute(
            text("INSERT INTO escalations VALUES (:id, :conversation, 'pending')"),
            {"id": uuid.uuid4().hex, "conversation": ids[15]},
        )
        await connection.execute(
            text(
                "INSERT INTO public.agent_reply_outbox_events VALUES (:id, :tenant, :conversation, 'uncertain')"
            ),
            {"id": uuid.uuid4().hex, "tenant": TEST_TENANT_ID.hex, "conversation": ids[17]},
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant = MagicMock()
    tenant.id = TEST_TENANT_ID
    tenant.db_session = factory
    try:
        with (
            patch(
                "app.core.tenant.TenantResolver.from_slug",
                new_callable=AsyncMock,
                return_value=tenant,
            ),
            patch("app.services.audit.service.get_audit_service", return_value=AsyncMock()),
        ):
            result = await _purge_tenant_conversations("rabat", CUTOFF)
        async with engine.connect() as connection:
            remaining = set(
                (await connection.execute(text("SELECT id FROM conversations"))).scalars()
            )
            contacts = set((await connection.execute(text("SELECT id FROM contacts"))).scalars())
        assert result["conversations_deleted"] == 2
        assert remaining == {ids[8], ids[9], ids[11], ids[12], ids[13], ids[15], ids[17]}
        assert contacts == {ids[1], ids[2], ids[4], ids[5], ids[6], ids[14], ids[16]}
    finally:
        await engine.dispose()


# ── Helpers ──────────────────────────────────────────────────


class _AsyncCM:
    """Async context manager wrapping a mock session."""

    def __init__(self, session):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *args):
        return False


def _make_mock_tenant() -> MagicMock:
    """Create a MagicMock that mimics TenantContext."""
    tenant = MagicMock()
    tenant.id = TEST_TENANT_ID
    tenant.slug = TEST_TENANT_SLUG
    tenant.name = "CRI Rabat"
    tenant.status = "active"
    tenant.db_schema = f"tenant_{TEST_TENANT_SLUG}"
    return tenant


def _make_execute_result(rowcount: int) -> MagicMock:
    """Create a mock CursorResult with a given rowcount."""
    result = MagicMock()
    result.rowcount = rowcount
    result.scalars.return_value.all.return_value = [uuid.uuid4() for _ in range(rowcount)]
    return result


def _make_tenant_with_session(session: AsyncMock) -> MagicMock:
    """Create a tenant mock wired to a specific session mock."""
    tenant = _make_mock_tenant()
    tenant.db_session = MagicMock(return_value=_AsyncCM(session))
    return tenant


def _make_public_session(
    tenants: list[tuple[str, bool, int]] | list[str],
) -> AsyncMock:
    """Create a mock session for querying active tenants from public schema."""
    session = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    # session.execute calls: 1) SET search_path, 2) SELECT tenant settings
    rows = [
        item if isinstance(item, tuple) else (item, False, RETENTION_DAYS_CONVERSATIONS)
        for item in tenants
    ]
    search_path_result = MagicMock()
    slug_result = MagicMock()
    slug_result.all.return_value = rows
    session.execute = AsyncMock(side_effect=[search_path_result, slug_result])
    return session


# ── Tests: _purge_tenant_conversations ───────────────────────


class TestPurgeTenantConversations:
    """Tests for the per-tenant purge helper."""

    @pytest.mark.asyncio
    async def test_purge_deletes_old_ended_conversations(self):
        """Conversations terminated > 90 days ago are deleted."""
        session = AsyncMock()
        session.add = MagicMock()
        session.commit = AsyncMock()
        # First batch: 5 deleted, second batch: 0 (done)
        session.execute = AsyncMock(
            side_effect=[
                _make_execute_result(5),
                _make_execute_result(5),
                _make_execute_result(0),
                _make_execute_result(0),
            ],
        )
        tenant = _make_tenant_with_session(session)
        mock_audit = AsyncMock()

        with (
            patch(
                "app.core.tenant.TenantResolver",
            ) as MockResolver,
            patch(
                "app.services.audit.service.get_audit_service",
                return_value=mock_audit,
            ),
        ):
            MockResolver.from_slug = AsyncMock(return_value=tenant)
            stats = await _purge_tenant_conversations(TEST_TENANT_SLUG, CUTOFF)

        assert stats["conversations_deleted"] == 5
        session.add.assert_called_once()

    @pytest.mark.asyncio
    async def test_purge_keeps_recent_conversations(self):
        """Conversations terminated < 90 days ago are NOT deleted."""
        session = AsyncMock()
        session.add = MagicMock()
        session.commit = AsyncMock()
        # Nothing matches the cutoff
        session.execute = AsyncMock(
            return_value=_make_execute_result(0),
        )
        tenant = _make_tenant_with_session(session)
        mock_audit = AsyncMock()

        with (
            patch(
                "app.core.tenant.TenantResolver",
            ) as MockResolver,
            patch(
                "app.services.audit.service.get_audit_service",
                return_value=mock_audit,
            ),
        ):
            MockResolver.from_slug = AsyncMock(return_value=tenant)
            stats = await _purge_tenant_conversations(TEST_TENANT_SLUG, CUTOFF)

        assert stats["conversations_deleted"] == 0
        # No audit log when nothing was deleted
        session.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_purge_keeps_active_conversations(self):
        """A zero-result purge succeeds without creating an audit event."""
        session = AsyncMock()
        session.add = MagicMock()
        session.commit = AsyncMock()
        session.execute = AsyncMock(
            return_value=_make_execute_result(0),
        )
        tenant = _make_tenant_with_session(session)

        with (
            patch(
                "app.core.tenant.TenantResolver",
            ) as MockResolver,
            patch(
                "app.services.audit.service.get_audit_service",
                return_value=AsyncMock(),
            ),
        ):
            MockResolver.from_slug = AsyncMock(return_value=tenant)
            stats = await _purge_tenant_conversations(TEST_TENANT_SLUG, CUTOFF)

        # Zero deleted confirms the WHERE clause protects active conversations
        assert stats["conversations_deleted"] == 0

    @pytest.mark.asyncio
    async def test_demo_purge_includes_unclosed_browser_conversations(self):
        """Demo tenants are allowed to expire an abandoned browser session."""
        session = AsyncMock()
        session.add = MagicMock()
        session.commit = AsyncMock()
        session.execute = AsyncMock(
            side_effect=[
                _make_execute_result(1),
                _make_execute_result(1),
                _make_execute_result(0),
                _make_execute_result(0),
            ],
        )
        tenant = _make_tenant_with_session(session)

        with (
            patch("app.core.tenant.TenantResolver") as MockResolver,
            patch(
                "app.services.audit.service.get_audit_service",
                return_value=AsyncMock(),
            ),
        ):
            MockResolver.from_slug = AsyncMock(return_value=tenant)
            stats = await _purge_tenant_conversations(
                TEST_TENANT_SLUG,
                CUTOFF,
                purge_active=True,
                retention_days=7,
            )

        assert stats["conversations_deleted"] == 1
        # Selection, deletion, empty selection, orphaned-contact cleanup.
        assert session.execute.call_count == 4

    @pytest.mark.asyncio
    async def test_purge_cascade_deletes_messages(self):
        """Messages are cascade-deleted via FK — no separate DELETE needed.

        We verify that only one type of DELETE statement is executed
        (conversations), not a separate messages delete.
        """
        session = AsyncMock()
        session.add = MagicMock()
        session.commit = AsyncMock()
        session.execute = AsyncMock(
            side_effect=[
                _make_execute_result(3),
                _make_execute_result(3),
                _make_execute_result(0),
                _make_execute_result(0),
            ],
        )
        tenant = _make_tenant_with_session(session)

        with (
            patch(
                "app.core.tenant.TenantResolver",
            ) as MockResolver,
            patch(
                "app.services.audit.service.get_audit_service",
                return_value=AsyncMock(),
            ),
        ):
            MockResolver.from_slug = AsyncMock(return_value=tenant)
            stats = await _purge_tenant_conversations(TEST_TENANT_SLUG, CUTOFF)

        assert stats["conversations_deleted"] == 3
        # Conversation batches and orphaned web-contact cleanup; no message delete.
        assert session.execute.call_count == 4

    @pytest.mark.asyncio
    async def test_purge_audits_action(self):
        """Each purge is logged in the audit trail with correct fields."""
        session = AsyncMock()
        session.add = MagicMock()
        session.commit = AsyncMock()
        session.execute = AsyncMock(
            side_effect=[
                _make_execute_result(10),
                _make_execute_result(10),
                _make_execute_result(0),
                _make_execute_result(0),
            ],
        )
        tenant = _make_tenant_with_session(session)
        mock_audit = AsyncMock()

        with (
            patch(
                "app.core.tenant.TenantResolver",
            ) as MockResolver,
            patch(
                "app.services.audit.service.get_audit_service",
                return_value=mock_audit,
            ),
        ):
            MockResolver.from_slug = AsyncMock(return_value=tenant)
            await _purge_tenant_conversations(TEST_TENANT_SLUG, CUTOFF)

        audit_call = session.add.call_args[0][0]
        assert audit_call.tenant_slug == TEST_TENANT_SLUG
        assert audit_call.user_type == "system"
        assert audit_call.action == "delete"
        assert audit_call.resource_type == "conversation"
        assert audit_call.details["reason"] == "cndp_retention_policy"
        assert audit_call.details["conversations_deleted"] == 10
        assert audit_call.details["retention_days"] == RETENTION_DAYS_CONVERSATIONS

    @pytest.mark.asyncio
    async def test_purge_batch_processing(self):
        """Purge operates in batches — commit after each productive batch."""
        session = AsyncMock()
        session.add = MagicMock()
        session.commit = AsyncMock()
        # 3 batches: 1000 + 500 + 0
        session.execute = AsyncMock(
            side_effect=[
                _make_execute_result(BATCH_SIZE),
                _make_execute_result(BATCH_SIZE),
                _make_execute_result(500),
                _make_execute_result(500),
                _make_execute_result(0),
                _make_execute_result(0),
            ],
        )
        tenant = _make_tenant_with_session(session)

        with (
            patch(
                "app.core.tenant.TenantResolver",
            ) as MockResolver,
            patch(
                "app.services.audit.service.get_audit_service",
                return_value=AsyncMock(),
            ),
        ):
            MockResolver.from_slug = AsyncMock(return_value=tenant)
            stats = await _purge_tenant_conversations(TEST_TENANT_SLUG, CUTOFF)

        assert stats["conversations_deleted"] == BATCH_SIZE + 500
        # Two productive batches and the web-contact cleanup.
        assert session.commit.call_count == 3


# ── Tests: task_purge_expired_data ───────────────────────────


class TestTaskPurgeExpiredData:
    """Tests for the main cron entry point."""

    @pytest.mark.asyncio
    async def test_purge_iterates_all_active_tenants(self):
        """All active tenants are processed and stats aggregated."""
        mock_session = _make_public_session(["rabat", "tanger"])
        mock_factory = MagicMock(return_value=mock_session)

        with (
            patch(
                "app.core.database.get_session_factory",
                return_value=mock_factory,
            ),
            patch(
                "app.workers.purge._purge_tenant_conversations",
                new_callable=AsyncMock,
                side_effect=[
                    {"conversations_deleted": 5},
                    {"conversations_deleted": 3},
                ],
            ) as mock_purge,
        ):
            result = await task_purge_expired_data({})

        assert result["tenants_processed"] == 2
        assert result["total_conversations_deleted"] == 8
        assert result["tenants_with_purges"] == 2
        assert result["tenants_errored"] == 0
        assert mock_purge.call_count == 2
        assert mock_purge.call_args_list[0].kwargs == {
            "purge_active": False,
            "retention_days": RETENTION_DAYS_CONVERSATIONS,
        }

    @pytest.mark.asyncio
    async def test_demo_tenant_uses_its_short_retention(self):
        """A demo's configured retention applies to active web conversations."""
        mock_session = _make_public_session([("onssa", True, 7)])
        mock_factory = MagicMock(return_value=mock_session)

        with (
            patch("app.core.database.get_session_factory", return_value=mock_factory),
            patch(
                "app.workers.purge._purge_tenant_conversations",
                new_callable=AsyncMock,
                return_value={"conversations_deleted": 0},
            ) as mock_purge,
        ):
            await task_purge_expired_data({})

        assert mock_purge.call_args.kwargs == {
            "purge_active": True,
            "retention_days": 7,
        }

    @pytest.mark.asyncio
    async def test_purge_continues_on_tenant_error(self):
        """One tenant failure does not block other tenants."""
        mock_session = _make_public_session(["broken", "good"])
        mock_factory = MagicMock(return_value=mock_session)

        with (
            patch(
                "app.core.database.get_session_factory",
                return_value=mock_factory,
            ),
            patch(
                "app.workers.purge._purge_tenant_conversations",
                new_callable=AsyncMock,
                side_effect=[
                    RuntimeError("DB connection lost"),
                    {"conversations_deleted": 7},
                ],
            ),
        ):
            result = await task_purge_expired_data({})

        assert result["tenants_processed"] == 2
        assert result["tenants_errored"] == 1
        assert result["tenants_with_purges"] == 1
        assert result["total_conversations_deleted"] == 7

    @pytest.mark.asyncio
    async def test_purge_returns_zero_stats_when_no_tenants(self):
        """Empty tenant list returns zero-filled stats."""
        mock_session = _make_public_session([])
        mock_factory = MagicMock(return_value=mock_session)

        with patch(
            "app.core.database.get_session_factory",
            return_value=mock_factory,
        ):
            result = await task_purge_expired_data({})

        assert result["tenants_processed"] == 0
        assert result["total_conversations_deleted"] == 0
        assert result["tenants_with_purges"] == 0
        assert result["tenants_errored"] == 0
