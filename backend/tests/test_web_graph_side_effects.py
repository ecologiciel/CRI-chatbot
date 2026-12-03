"""Exercise assembled web routes with fake provider and side-effect services."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.schemas.rag import RetrievalResult
from app.services.guardrails.output_guard import OutputGuardService
from app.services.orchestrator.escalation_handler import EscalationHandler
from app.services.orchestrator.faq_agent import FAQAgent
from app.services.orchestrator.feedback_collector import FeedbackCollector
from app.services.orchestrator.graph import build_conversation_graph
from app.services.orchestrator.incentives_agent import IncentivesAgent
from app.services.orchestrator.internal_agent import InternalAgent
from app.services.orchestrator.response_validator import ResponseValidator
from app.services.orchestrator.state import IntentType
from app.services.rag.prompts import PromptTemplates
from tests.test_orchestrator_graph import _make_state, _mock_intent_detector


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", [IntentType.FAQ, IntentType.INCITATIONS, IntentType.ESCALADE,
                                    IntentType.SUIVI_DOSSIER, IntentType.INTERNE])
async def test_assembled_web_routes_do_not_send_or_open_case(intent):
    sender, incentives, escalation, tracking = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    audit = AsyncMock(return_value=True)
    internal = SimpleNamespace(verify_whitelist=AsyncMock(), _audit=SimpleNamespace(log_action=audit),
                               classify_sub_intent=AsyncMock())
    retrieval, generation = AsyncMock(), AsyncMock()
    retrieval.retrieve.return_value = RetrievalResult(
        chunks=[], confidence=0.0, query_embedding=[], total_results=0, is_confident=False)
    with (
        patch("app.services.orchestrator.graph.get_intent_detector", return_value=_mock_intent_detector(intent)),
        patch("app.services.orchestrator.graph.get_faq_agent", return_value=FAQAgent(retrieval, generation)),
        patch("app.services.orchestrator.graph.get_incentives_agent", return_value=IncentivesAgent(incentives)),
        patch("app.services.orchestrator.graph.get_feedback_collector", return_value=FeedbackCollector(sender)),
        patch("app.services.orchestrator.graph.get_escalation_handler", return_value=EscalationHandler(escalation)),
        patch("app.services.orchestrator.graph.get_internal_agent", return_value=InternalAgent(internal)),
        patch("app.services.orchestrator.graph.get_tracking_agent", return_value=tracking),
        patch("app.services.orchestrator.graph.get_response_validator", return_value=ResponseValidator(OutputGuardService())),
    ):
        graph = build_conversation_graph()
    result = await graph.ainvoke(_make_state(query="Synthetic question", channel="web", conversation_id=None))
    assert not result.get("error")
    assert sender.mock_calls == []
    incentives.handle.assert_not_awaited()
    escalation.create_escalation.assert_not_awaited()
    escalation.lookup_active_conversation.assert_not_awaited()
    tracking.handle.assert_not_awaited()
    generation.generate.assert_not_awaited()
    internal.verify_whitelist.assert_not_awaited()
    internal.classify_sub_intent.assert_not_awaited()
    if intent == IntentType.INTERNE:
        audit.assert_awaited_once()
        assert result["is_internal_user"] is False
    else:
        audit.assert_not_awaited()
    if intent in {IntentType.FAQ, IntentType.INCITATIONS}:
        assert result["response"].startswith(PromptTemplates.get_message("no_answer", "fr"))
        assert result.get("sources", []) == []
