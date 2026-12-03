"""Web requests must not use the WhatsApp-only incentives sender."""

from unittest.mock import AsyncMock

import pytest

from app.services.orchestrator.incentives_agent import IncentivesAgent
from app.services.orchestrator.router import Router
from app.services.orchestrator.state import IntentType
from app.services.rag.prompts import PromptTemplates
from tests.test_orchestrator_graph import TEST_TENANT, _build_graph_with_mocks, _make_state


def test_web_incentives_route_to_documentary_faq():
    assert Router.route({"intent": IntentType.INCITATIONS, "channel": "web"}) == "faq_agent"
    assert Router.route({"intent": IntentType.INCITATIONS, "channel": "whatsapp"}) == "incentives_agent"
    assert Router.route({"intent": IntentType.INCITATIONS}) == "incentives_agent"
    assert Router.route({"intent": IntentType.INCITATIONS, "channel": "web", "is_safe": False}) == "blocked_response"


@pytest.mark.asyncio
async def test_web_graph_uses_faq_without_incentive_navigation():
    graph, _ = _build_graph_with_mocks(intent=IntentType.INCITATIONS,
                                       faq_response="Synthetic documentary response")
    result = await graph.ainvoke(_make_state(query="Synthetic question", channel="web"))
    assert result["response"] == "Synthetic documentary response"
    assert result.get("incentive_state", {}).get("current_category_id") is None


@pytest.mark.asyncio
async def test_direct_non_whatsapp_agent_call_never_calls_sender_service():
    service = AsyncMock()
    result = await IncentivesAgent(service).handle(
        {"channel": "web", "language": "fr", "phone": "synthetic"}, TEST_TENANT)
    service.handle.assert_not_awaited()
    assert result["response"] == PromptTemplates.get_message("no_answer", "fr")
    assert result["sources"] == []
