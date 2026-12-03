"""Experimental guarded web-graph evaluation; caller owns private results.

Calling this function invokes the real conversation graph unless a test graph
is supplied. It can call external AI and create application side effects.
Never invoke it implicitly or against unapproved documents.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

from app.core import evaluation_telemetry
from app.services.rag.guarded_evaluation_runner import run_guarded_cases

MAX_CASES = 10
CASE_TIMEOUT_SECONDS = 45


async def run_guarded_web_evaluation(
    cases: list[dict[str, Any]], tenant: Any, capture: Callable[[], Awaitable[dict[str, Any]]],
    *, condition: str, graph: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run at most ten questions; stop provider calls after a technical error."""
    if (not isinstance(cases, list) or not 1 <= len(cases) <= MAX_CASES
            or not isinstance(condition, str) or condition not in {"baseline", "candidate"}
            or any(not isinstance(case, dict) or not isinstance(case.get("question"), str)
                   or not case["question"].strip() or len(case["question"]) > 4000 for case in cases)):
        raise ValueError("Invalid evaluation batch")
    if graph is None:
        from app.services.orchestrator.graph import run_conversation

        graph = run_conversation
    stopped = False

    async def execute(case: dict[str, Any]) -> dict[str, Any]:
        nonlocal stopped
        if stopped:
            return {"condition": condition, "not_attempted": True}
        start = time.monotonic()
        telemetry, token = evaluation_telemetry.start()
        try:
            response = await asyncio.wait_for(graph(
                tenant, phone="web-evaluation", query=case["question"], conversation_history=[],
                tracking_available=False, channel="web"), timeout=CASE_TIMEOUT_SECONDS)
            if not isinstance(response, dict):
                raise ValueError("Invalid graph response")
            error = response.get("error")
            if error:
                stopped = True
            answer, sources = response.get("response"), response.get("sources")
            if not error and ("error" not in response or not isinstance(answer, str) or not answer.strip()):
                stopped = True
                row = {"condition": condition, "response": answer if isinstance(answer, str) else None,
                       "sources": sources if isinstance(sources, list) else [],
                       "seconds": round(time.monotonic() - start, 3)}
            else:
                row = {"condition": condition, "error": "graph_error" if error else None,
                       "response": answer if isinstance(answer, str) else None,
                       "sources": sources if isinstance(sources, list) else [],
                       "seconds": round(time.monotonic() - start, 3)}
        except Exception:
            stopped = True
            row = {"condition": condition, "error": "graph_exception", "response": None,
                   "sources": [], "seconds": round(time.monotonic() - start, 3)}
        finally:
            captured = evaluation_telemetry.stop(telemetry, token)
        row["telemetry"] = captured
        return row

    result = await run_guarded_cases(cases, capture, execute)
    result["results"] = [{"id": item["id"], **item["result"]} for item in result["results"]]
    return result
