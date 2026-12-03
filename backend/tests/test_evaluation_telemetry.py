"""Allowlisted diagnostic capture never returns free-text provider fields."""

import asyncio
import json
import os
import subprocess
import sys
from unittest.mock import patch

import structlog

from app.core import evaluation_telemetry as telemetry


def test_quality_guard_events_are_counted_without_content():
    data, token = telemetry.start()
    for name in ("generation_claim_scope_abstention", "generation_masked_amount_abstention",
                 "generation_unsupported_free_abstention",
                 "generation_language_repair_started", "generation_language_repair_failed",
                 "generation_language_repair_succeeded", "generation_language_abstention"):
        telemetry.processor(None, "info", {"event": name, "answer": "private answer"})
    result = telemetry.stop(data, token)
    assert all(value == 1 for value in result["events"].values())
    assert len(result["events"]) == 7
    assert "private answer" not in str(result)


def test_counts_only_structured_allowlisted_fields():
    data, token = telemetry.start()
    event = {"event": "gemini_fallback", "provider_status": 429, "quota_scope": "daily_requests",
             "cause": "TimeoutError", "prompt": "private question", "error": "private provider error"}
    assert telemetry.processor(None, "warning", event) is event
    telemetry.processor(None, "info", {"event": "gemini_generate", "input_tokens": 12,
                                       "output_tokens": 4, "model": "private name"})
    telemetry.processor(None, "error", {"event": "node_error", "node": "faq_agent"})
    telemetry.processor(None, "error", {"event": "gemini_error", "provider_status": True,
                                        "quota_scope": "attacker", "error_type": "private error"})
    telemetry.processor(None, "info", {"event": "private event", "question": "private question"})
    report = telemetry.stop(data, token)
    assert report["provider_statuses"] == {"429": 1}
    assert report["quota_scopes"] == {"daily_requests": 1}
    assert report["error_types"] == {"TimeoutError": 1}
    assert report["node_errors"] == {"faq_agent": 1}
    assert report["tokens"] == {"gemini_generate.input_tokens": 12, "gemini_generate.output_tokens": 4}
    assert "private" not in json.dumps(report)


def test_contexts_do_not_mix_concurrent_attempts():
    async def attempt(status):
        data, token = telemetry.start()
        await asyncio.sleep(0)
        telemetry.processor(None, "error", {"event": "gemini_error", "provider_status": status})
        return telemetry.stop(data, token)

    async def run():
        return await asyncio.gather(attempt(429), attempt(503))

    a, b = asyncio.run(run())
    assert a["provider_statuses"] == {"429": 1}
    assert b["provider_statuses"] == {"503": 1}


def test_install_preserves_existing_processors_and_is_idempotent():
    existing = object()
    with patch.object(structlog, "get_config", return_value={"processors": [existing]}), \
            patch.object(structlog, "configure") as configure:
        telemetry.install()
        assert configure.call_args.kwargs["processors"] == [telemetry.processor, existing]
    with patch.object(structlog, "get_config", return_value={"processors": [telemetry.processor, existing]}), \
            patch.object(structlog, "configure") as configure:
        telemetry.install()
        configure.assert_not_called()


def test_real_structlog_emission_in_fresh_process():
    code = '''
import contextlib, io, json
from app.core import evaluation_telemetry as telemetry
telemetry.install()
import structlog
logger = structlog.get_logger()
data, token = telemetry.start()
with contextlib.redirect_stdout(io.StringIO()):
    logger.warning("gemini_fallback", provider_status=429, error="private fixture detail")
print(json.dumps(telemetry.stop(data, token)))
'''
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env=os.environ.copy(), check=True)
    report = json.loads(run.stdout)
    assert report["provider_statuses"] == {"429": 1}
    assert "private fixture detail" not in run.stdout + run.stderr


def test_real_service_logger_is_captured_when_installed_before_import():
    code = '''
import contextlib, io, json
from app.core import evaluation_telemetry as telemetry
telemetry.install()
from app.services.ai.gemini import logger
data, token = telemetry.start()
with contextlib.redirect_stdout(io.StringIO()):
    logger.warning("gemini_fallback", provider_status=503, error="private fixture detail")
print(json.dumps(telemetry.stop(data, token)))
'''
    env = os.environ.copy()
    env.update(POSTGRES_PASSWORD="fixture", REDIS_PASSWORD="fixture", MINIO_ROOT_PASSWORD="fixture")
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True)
    report = json.loads(run.stdout)
    assert report["provider_statuses"] == {"503": 1}
    assert "private fixture detail" not in run.stdout + run.stderr
