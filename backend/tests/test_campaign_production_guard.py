"""Refuse legacy campaign delivery until a durable worker exists."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.v1.campaigns import schedule_campaign
from app.core.exceptions import ValidationError
from app.services.campaign.service import CampaignService
from app.workers.campaign import send_campaign_task


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["launch_campaign", "resume_campaign"])
async def test_production_service_refuses_without_mutation(method):
    service = CampaignService(AsyncMock(), AsyncMock(), AsyncMock())
    tenant = MagicMock()
    with patch(
        "app.services.campaign.service.get_settings",
        return_value=SimpleNamespace(environment="production"),
    ):
        with pytest.raises(ValidationError):
            await getattr(service, method)(tenant, uuid.uuid4(), uuid.uuid4())
    tenant.db_session.assert_not_called()


@pytest.mark.asyncio
async def test_production_scheduling_refused_before_lookup():
    tenant = MagicMock()
    with (
        patch(
            "app.services.campaign.service.get_settings",
            return_value=SimpleNamespace(environment="production"),
        ),
        patch("app.api.v1.campaigns.get_campaign_service") as service,
    ):
        with pytest.raises(ValidationError):
            await schedule_campaign(uuid.uuid4(), MagicMock(), tenant, MagicMock())
    service.assert_not_called()
    tenant.db_session.assert_not_called()


@pytest.mark.asyncio
async def test_production_worker_rejects_before_resolving_or_sending():
    with patch(
        "app.workers.campaign.get_settings", return_value=SimpleNamespace(environment="production")
    ):
        with pytest.raises(RuntimeError, match="unavailable"):
            await send_campaign_task({}, "fixture", str(uuid.uuid4()))
