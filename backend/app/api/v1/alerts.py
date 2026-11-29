"""Authenticated, bounded Alertmanager webhook receiver."""

from __future__ import annotations

import hmac
import json

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.config import get_settings

router = APIRouter(prefix="/internal", tags=["internal"])
logger = structlog.get_logger()
MAX_BODY_BYTES = 262_144


class Alert(BaseModel):
    model_config = ConfigDict(extra="ignore")
    status: str = Field(max_length=32)
    labels: dict[str, str] = Field(default_factory=dict, max_length=64)
    annotations: dict[str, str] = Field(default_factory=dict, max_length=64)


class AlertGroup(BaseModel):
    model_config = ConfigDict(extra="ignore")
    alerts: list[Alert] = Field(min_length=1, max_length=100)


@router.post("/alerts")
async def alertmanager_webhook(request: Request) -> JSONResponse:
    """Accept the standard Alertmanager envelope only with an independent secret."""
    secret = get_settings().alertmanager_webhook_secret
    supplied = request.headers.get("authorization", "")
    if not secret or not hmac.compare_digest(supplied.encode(), ("Bearer " + secret).encode()):
        return JSONResponse(status_code=403, content={"detail": "Forbidden"})

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            return JSONResponse(status_code=413, content={"detail": "Payload too large"})
    try:
        group = AlertGroup.model_validate(json.loads(body))
    except (ValueError, ValidationError):
        return JSONResponse(status_code=422, content={"detail": "Invalid alert payload"})

    for alert in group.alerts:
        # Bound each logged value and avoid payloads such as arbitrary annotations.
        labels = alert.labels
        logger.warning(
            "prometheus_alert",
            status=alert.status,
            alertname=labels.get("alertname", "")[:200],
            severity=labels.get("severity", "")[:40],
            tenant=labels.get("tenant", "")[:100],
            category=labels.get("category", "")[:100],
        )
    return JSONResponse(content={"status": "ok"})
