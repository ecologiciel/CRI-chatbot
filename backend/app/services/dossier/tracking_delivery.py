"""Staged delivery boundary for tracking challenges.

The caller supplies a tenant-bound delivery adapter. This boundary alone does
not enable the public tracking route or establish citizen identity.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import structlog

from app.services.dossier.otp_atomic import AtomicDossierOTPService

logger = structlog.get_logger()


class TrackingDeliveryError(RuntimeError):
    """Delivery was not confirmed; do not tell the citizen it succeeded."""


async def issue_and_deliver(
    otp: AtomicDossierOTPService,
    tenant,
    phone: str,
    send: Callable[[object, str, str], Awaitable[str]],
) -> str:
    """Issue and send once; return the provider receipt, never the code.

    A provider receipt means accepted for processing, not delivered. If the
    outcome is ambiguous or rejected, revoke the exact challenge; callers must
    not blindly retry a possibly accepted external request.
    """
    challenge = await otp.issue_challenge(phone, tenant)
    try:
        receipt = await send(tenant, phone, challenge.code)
        if not isinstance(receipt, str) or not receipt.strip():
            raise TrackingDeliveryError("Challenge delivery was not confirmed")
        if not await otp.activate_challenge(phone, tenant, challenge):
            raise TrackingDeliveryError("Challenge activation failed")
        return receipt
    except BaseException as exc:
        try:
            await otp.cancel_challenge(phone, tenant, challenge)
        except Exception as cleanup_error:
            # The result remains uncertain and must not be retried blindly.
            logger.error(
                "tracking_challenge_cleanup_failed", error_type=type(cleanup_error).__name__
            )
        if isinstance(exc, asyncio.CancelledError | KeyboardInterrupt | SystemExit):
            raise
        raise TrackingDeliveryError("Challenge delivery was not confirmed") from None
