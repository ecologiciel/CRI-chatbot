"""Shared transient failure classification for AI provider calls."""

from __future__ import annotations

import httpx
from google.genai import errors as genai_errors

_RETRYABLE_EXCEPTIONS: tuple[type[Exception], ...] = ()
_RATE_LIMIT_EXCEPTIONS: tuple[type[Exception], ...] = ()
try:
    from google.api_core.exceptions import (
        DeadlineExceeded,
        InternalServerError,
        ResourceExhausted,
        ServiceUnavailable,
    )

    _RETRYABLE_EXCEPTIONS = (
        ResourceExhausted,
        ServiceUnavailable,
        DeadlineExceeded,
        InternalServerError,
    )
    _RATE_LIMIT_EXCEPTIONS = (ResourceExhausted,)
except ImportError:
    # The GenAI SDK errors are handled separately below.
    pass


def _is_retryable(exc: BaseException) -> bool:
    """Retry transient SDK errors, not invalid requests or credentials."""
    if isinstance(exc, genai_errors.APIError):
        return exc.code in {408, 429, 500, 502, 503, 504}
    return isinstance(exc, (*_RETRYABLE_EXCEPTIONS, httpx.TransportError))


def _is_rate_limited(exc: BaseException) -> bool:
    return (isinstance(exc, genai_errors.APIError) and exc.code == 429) or isinstance(
        exc, _RATE_LIMIT_EXCEPTIONS
    )


def _daily_request_quota_exhausted(exc: BaseException) -> bool:
    """Recognize an explicit provider QuotaFailure, never free-text messages."""
    if not isinstance(exc, genai_errors.APIError) or exc.code != 429:
        return False
    details = exc.details
    if not isinstance(details, dict):
        return False
    error = details.get("error", details)
    if not isinstance(error, dict) or not isinstance(error.get("details"), list):
        return False
    for item in error["details"]:
        if (
            not isinstance(item, dict)
            or item.get("@type") != "type.googleapis.com/google.rpc.QuotaFailure"
        ):
            continue
        violations = item.get("violations")
        if not isinstance(violations, list):
            continue
        for violation in violations:
            if not isinstance(violation, dict):
                continue
            quota_id = violation.get("quotaId")
            if isinstance(quota_id, str):
                identifier = quota_id.casefold()
                if "requests" in identifier and "perday" in identifier:
                    return True
    return False
