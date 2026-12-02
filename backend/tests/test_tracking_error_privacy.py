"""Tracking errors must not record untrusted values or exception messages."""
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.tenant import TenantContext
from app.services.orchestrator.tracking_agent import TrackingAgent
from app.services.orchestrator.tracking_state import TrackingStateManager, TrackingStep


@pytest.mark.asyncio
async def test_tracking_failure_logs_type_only_and_returns_fallback():
    secret = "case-secret-identifier-1234"
    tenant = TenantContext(uuid.uuid4(), "fixture", "Fixture", "active", None)
    manager = MagicMock()
    manager.get_state = AsyncMock(side_effect=RuntimeError(secret))
    agent = TrackingAgent(MagicMock(), MagicMock(), manager)
    agent._logger = MagicMock()
    result = await agent.handle({"phone": "+212600001234", "query": "suivi", "language": "fr"}, tenant)
    assert result.get("response")
    event, kwargs = agent._logger.error.call_args.args, agent._logger.error.call_args.kwargs
    assert event == ("tracking_agent_error",)
    assert kwargs == {"tenant": "fixture", "error_type": "RuntimeError"}
    assert secret not in repr(kwargs)


@pytest.mark.asyncio
async def test_corrupt_tracking_state_does_not_log_untrusted_value():
    secret = "private-state-value"
    tenant = TenantContext(uuid.uuid4(), "fixture", "Fixture", "active", None)
    redis = MagicMock()
    redis.get = AsyncMock(return_value=json.dumps({"step": secret}))
    manager = TrackingStateManager()
    manager._logger = MagicMock()
    with patch("app.services.orchestrator.tracking_state.get_redis", return_value=redis):
        state = await manager.get_state("+212600001234", tenant)
    assert state.step == TrackingStep.idle
    assert manager._logger.warning.call_args.kwargs == {"tenant": "fixture", "error_type": "ValueError"}
    assert secret not in repr(manager._logger.warning.call_args)
