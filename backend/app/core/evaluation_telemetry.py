"""Collect allowlisted diagnostics from one experimental graph invocation.

No free-text log fields, identifiers, questions or provider messages are kept.
Missing events are not evidence of success or complete instrumentation.
"""

from __future__ import annotations

import collections
from contextvars import ContextVar
from typing import Any

EVENTS = frozenset({"gemini_generate", "gemini_retry", "gemini_fallback", "gemini_error",
                    "gemini_empty", "gemini_incomplete", "gemini_return_to_primary",
                    "embeddings_generated", "embedding_retry", "embedding_error",
                    "ai_usage_tracking_failed", "node_error", "retrieval_complete",
                    "generation_claim_scope_abstention", "generation_masked_amount_abstention",
                    "generation_unsupported_free_abstention",
                    "generation_language_repair_started", "generation_language_repair_failed",
                    "generation_language_repair_succeeded", "generation_language_abstention"})
PROVIDER_EVENTS = frozenset({"gemini_retry", "gemini_fallback", "gemini_error", "embedding_error"})
STATUSES = frozenset({400, 401, 403, 404, 408, 429, 500, 502, 503, 504})
NODES = frozenset({"intent_detector", "faq_agent", "response_validator", "input_guard", "output_guard"})
ERROR_TYPES = frozenset({"TimeoutError", "UsageAccountingError", "APIError", "ServerError", "ClientError"})
QUOTAS = frozenset({"daily_requests", "other_or_unknown"})
_current: ContextVar[dict | None] = ContextVar("guarded_evaluation_telemetry", default=None)


def start() -> tuple[dict, Any]:
    data = {"events": collections.Counter(), "provider_statuses": collections.Counter(),
            "node_errors": collections.Counter(), "error_types": collections.Counter(),
            "quota_scopes": collections.Counter(), "tokens": collections.Counter()}
    return data, _current.set(data)


def stop(data: dict, token: Any) -> dict[str, dict]:
    _current.reset(token)
    return {key: dict(value) for key, value in data.items()}


def processor(_logger: Any, _method: str, event: dict[str, Any]) -> dict[str, Any]:
    data = _current.get()
    name = event.get("event")
    if data is None or not isinstance(name, str) or name not in EVENTS:
        return event
    data["events"][name] += 1
    if name in PROVIDER_EVENTS:
        status = event.get("provider_status")
        if type(status) is int and status in STATUSES:
            data["provider_statuses"][str(status)] += 1
        scope = event.get("quota_scope")
        if isinstance(scope, str) and scope in QUOTAS:
            data["quota_scopes"][scope] += 1
        error_type = event.get("error_type", event.get("cause"))
        if isinstance(error_type, str) and error_type in ERROR_TYPES:
            data["error_types"][error_type] += 1
    if name == "node_error":
        node = event.get("node")
        if isinstance(node, str) and node in NODES:
            data["node_errors"][node] += 1
    for field in (("input_tokens", "output_tokens") if name == "gemini_generate" else
                  ("total_tokens",) if name == "embeddings_generated" else ()):
        count = event.get(field)
        if type(count) is int and 0 <= count <= 10_000_000:
            data["tokens"][f"{name}.{field}"] += count
    return event


def install() -> None:
    """Install before creating graph/service loggers in a standalone process."""
    import structlog

    config = structlog.get_config()
    processors = list(config["processors"])
    if processor not in processors:
        structlog.configure(processors=[processor, *processors])
