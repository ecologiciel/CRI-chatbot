"""Security and protocol coverage for the internal alert receiver."""

from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI

from app.api.v1.alerts import MAX_BODY_BYTES, router


@pytest.mark.asyncio
async def test_alert_receiver_requires_independent_secret_and_valid_envelope():
    app = FastAPI()
    app.include_router(router)
    group = {
        "version": "4",
        "alerts": [{"status": "firing", "labels": {"alertname": "WorkerDown"}}],
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        with patch(
            "app.api.v1.alerts.get_settings",
            return_value=SimpleNamespace(alertmanager_webhook_secret=""),
        ):
            assert (await client.post("/internal/alerts", json=group)).status_code == 403
        with patch(
            "app.api.v1.alerts.get_settings",
            return_value=SimpleNamespace(alertmanager_webhook_secret="test-secret"),
        ):
            assert (await client.post("/internal/alerts", json=group)).status_code == 403
            assert (
                await client.post(
                    "/internal/alerts", json=group, headers={"Authorization": "Bearer wrong"}
                )
            ).status_code == 403
            headers = {"Authorization": "Bearer test-secret"}
            assert (
                await client.post("/internal/alerts", json=group, headers=headers)
            ).status_code == 200
            assert (
                await client.post("/internal/alerts", json=[], headers=headers)
            ).status_code == 422
            assert (
                await client.post(
                    "/internal/alerts", content=b"x" * (MAX_BODY_BYTES + 1), headers=headers
                )
            ).status_code == 413
