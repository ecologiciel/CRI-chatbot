"""Intent detection LangGraph node.

Two-step approach:
1. Input guardrails (regex — instant, zero LLM cost)
2. Gemini classification (~50 tokens — fast and cheap)

Blocked messages skip Gemini entirely (cost saving + security).
"""

from __future__ import annotations

import asyncio
import re

import structlog

from app.core.tenant import TenantContext
from app.services.ai.gemini import GeminiService, get_gemini_service
from app.services.ai.language import LanguageDetectionService, get_language_service
from app.services.guardrails.input_guard import (
    InputGuardService,
    get_input_guard_service,
)
from app.services.orchestrator.state import ConversationState, IntentType
from app.services.rag.prompts import PromptTemplates

logger = structlog.get_logger()

# ---------------------------------------------------------------------------
# Quick heuristic keywords for tracking intent (saves ~50 Gemini tokens)
# ---------------------------------------------------------------------------

_PERSONAL_TRACKING_PATTERNS = (
    (
        re.compile(r"\b(?:suivi|suivre|avancement|état|statut)\b", re.IGNORECASE),
        re.compile(r"\b(?:mon|ma|mes)\s+(?:dossier|dossiers|demande|demandes)\b", re.IGNORECASE),
    ),
    (
        re.compile(r"(?:متابعة|تتبع|حالة)"),
        re.compile(r"(?:ملفي|طلبي|ملفاتِي|طلباتي)"),
    ),
    (
        re.compile(r"\b(?:track|tracking|status|progress)\b", re.IGNORECASE),
        re.compile(r"\bmy\s+(?:file|dossier|application|request)\b", re.IGNORECASE),
    ),
)


# Narrow explicit handoff requests are handled without an LLM. Do not match a
# generic mention of an agent, which may be a question about an institution.
_HUMAN_REQUEST_PATTERNS = (
    re.compile(r"\b(?:parler|discuter|échanger|echanger|communiquer)\s+(?:avec|à|a)\s+(?:(?:un|une|le|la)\s+)?(?:agent|conseiller|conseillère|conseillere|humain|humaine|personne)\b", re.IGNORECASE),
    re.compile(r"\b(?:je\s+veux|je\s+voudrais|je\s+souhaite)\s+(?:(?:un|une)\s+)(?:agent|conseiller|conseillère|conseillere|humain|humaine|personne)\b", re.IGNORECASE),
    re.compile(r"\b(?:speak|talk|chat)\s+(?:to|with)\s+(?:(?:a|an|the)\s+)?(?:human|agent|advisor|adviser|person)\b", re.IGNORECASE),
    re.compile(r"(?:التحدث|التكلم|اتحدث|تحدث|التواصل)\s+(?:مع|الى|إلى)\s+(?:موظف|مستشار|إنسان|انسان)"),
)
_HUMAN_ONLY = re.compile(r"^(?:agent|conseiller|conseillère|conseillere|humain|humain[e]?|human|advisor|موظف|مستشار)[.!؟?\s]*$", re.IGNORECASE)
_NEGATED_REQUEST = re.compile(r"\b(?:ne|n['’])\s*.{0,80}\b(?:pas|plus|jamais)\b|\b(?:don['’]t|do not|not|never)\b|(?:لا\s+أريد|لا\s+اريد|لا\s+أرغب)", re.IGNORECASE)



# Only recognize a complete, narrowly framed guarantee question. Questions
# about an individual decision, status or an active tracking flow must never
# be silently redirected to general documentation.
_CERTIFICATE_GUARANTEE_QUESTION = re.compile(
    r"^(?:le|un|ce)\s+certificat\s+"
    r"(?:est[- ]il|est[- ]ce\s+qu['’]il\s+est|sera[- ]t[- ]il)\s+"
    r"garanti\s+(?:sous|en|dans)\s+"
    r"(?:\d{1,3}|un|deux|trois|quatre|cinq|six|sept|huit|neuf|dix)\s+"
    r"(?:jours?|semaines?|mois)"
    r"(?:\s+(?:ouvrables?|ouvrés?|calendaires?))?"
    r"(?:\s+pour\s+(?:mon|un|le)\s+dossier)?\s*[?？]?$",
    re.IGNORECASE,
)


def is_certificate_guarantee_question(query: str) -> bool:
    """Recognize one general guarantee formulation, not a personal status query."""
    return bool(_CERTIFICATE_GUARANTEE_QUESTION.fullmatch(query.strip()))


def explicit_human_request(query: str) -> bool:
    """Recognize direct positive requests, leaving ambiguous phrasing to classification."""
    q = query.strip()
    return bool(q and not _NEGATED_REQUEST.search(q) and (
        _HUMAN_ONLY.fullmatch(q) or any(pattern.search(q) for pattern in _HUMAN_REQUEST_PATTERNS)
    ))


def quick_intent_detect(query: str) -> str | None:
    """Heuristic keyword check for tracking intent (zero LLM cost).

    Require both a tracking term and a personal dossier reference. Ambiguous
    wording falls through to the tenant-aware classifier.
    """
    q = query.strip()
    if explicit_human_request(q):
        return IntentType.ESCALADE
    for tracking, personal_object in _PERSONAL_TRACKING_PATTERNS:
        if tracking.search(q) and personal_object.search(q):
            return IntentType.SUIVI_DOSSIER
    return None


class IntentDetector:
    """Detect user intent from message text.

    Uses a 2-step approach:
    1. Input guardrails (regex check — instant, no LLM cost)
    2. Gemini classification (~50 tokens — fast and cheap)
    """

    def __init__(
        self,
        gemini: GeminiService,
        language_service: LanguageDetectionService,
        input_guard: InputGuardService,
    ) -> None:
        self._gemini = gemini
        self._language = language_service
        self._guard = input_guard
        self._logger = logger.bind(service="intent_detector")

    async def detect(
        self,
        state: ConversationState,
        tenant: TenantContext,
    ) -> ConversationState:
        """LangGraph node: detect intent and language.

        Steps:
        1. Detect language
        2. Run input guardrails
        3. If blocked → set is_safe=False, guard_message, intent=hors_perimetre
        4. If safe → classify intent via Gemini
        5. Update and return state with language, intent, is_safe

        Args:
            state: Current conversation state.
            tenant: Tenant context (for Gemini billing and DB access).

        Returns:
            Updated conversation state with language, intent, and guard fields.
        """
        query = state.get("query", "")
        updates: dict = {}

        tracking_state = state.get("tracking_state")
        tracking_active = bool(tracking_state and tracking_state != "idle")
        # During an authenticated tracking flow the message may be an OTP or
        # identifier. Keep language and safety checks local; tracking remains
        # subject to the same local length and injection checks.
        language_text = query
        if tracking_active:
            recent_users = [
                message.get("content", "")
                for message in state.get("messages", [])[-10:]
                if isinstance(message, dict) and message.get("role") == "user"
            ]
            language_text = " ".join([*recent_users[-3:], query])

        # Step 1: Detect language
        if tracking_active:
            lang_result = await self._language.detect(language_text, tenant, local_only=True)
        else:
            lang_result = await self._language.detect(query, tenant)
        updates["language"] = lang_result.language.value

        # For ordinary questions, run the two independent provider checks in
        # parallel only after local length and injection checks have passed.
        # An off-topic verdict always wins, and the speculative task is
        # cancelled when it is no longer needed.
        human_request = explicit_human_request(query)
        quick = IntentType.ESCALADE if human_request else (
            None if tracking_active else quick_intent_detect(query)
        )
        intent_raw: str | None = None
        if not tracking_active and quick is None:
            local_result = self._guard.check_local(query, tenant)
            if local_result is None:
                intent_task = asyncio.create_task(self._gemini.classify_intent(query, tenant))
                try:
                    guard_result = await self._guard.check_topic_after_local(
                        query.strip(), tenant, lang_result.language.value
                    )
                    if guard_result.is_safe:
                        intent_raw = await intent_task
                finally:
                    if not intent_task.done():
                        intent_task.cancel()
                    await asyncio.gather(intent_task, return_exceptions=True)
            else:
                guard_result = local_result
        else:
            guard_kwargs = {"local_only": True} if tracking_active or human_request else {}
            guard_result = await self._guard.check(
                query, tenant=tenant, language=lang_result.language.value, **guard_kwargs
            )

        if not guard_result.is_safe:
            updates["is_safe"] = False
            updates["guard_message"] = PromptTemplates.get_message(
                "out_of_scope" if guard_result.category == "off_topic" else "error_generic",
                lang_result.language.value,
            )
            updates["intent"] = IntentType.HORS_PERIMETRE
            self._logger.warning(
                "intent_blocked_by_guard",
                category=guard_result.category,
                tenant=tenant.slug,
            )
            return updates  # type: ignore[return-value]

        updates["is_safe"] = True
        updates["guard_message"] = None

        # Step 2.5: If tracking flow is active, maintain intent
        # (don't re-classify OTP codes or dossier numbers mid-flow)
        if tracking_active and not human_request:
            updates["intent"] = IntentType.SUIVI_DOSSIER
            self._logger.info(
                "intent_tracking_state_maintained",
                tracking_state=tracking_state,
                tenant=tenant.slug,
            )
            return updates  # type: ignore[return-value]

        # Step 2.6: Quick heuristic (save ~50 Gemini tokens)
        if quick:
            updates["intent"] = quick
            self._logger.info(
                "intent_quick_detected",
                intent=quick,
                tenant=tenant.slug,
            )
            return updates  # type: ignore[return-value]

        # Step 3: Classify intent via Gemini (~50 tokens)
        if intent_raw is None:
            intent_raw = await self._gemini.classify_intent(query, tenant)
        intent = intent_raw.strip().lower()

        # A question about a general guarantee can mention "mon dossier" but
        # does not ask for its current state. Do not route it to OTP tracking.
        # The active-tracking and explicit-tracking paths above take precedence.
        if intent == IntentType.SUIVI_DOSSIER and is_certificate_guarantee_question(query):
            intent = IntentType.FAQ
            self._logger.info("intent_guarantee_rerouted", tenant=tenant.slug)

        # Validate against known intents, fallback to FAQ
        if intent not in IntentType.ALL:
            self._logger.info(
                "intent_unknown_fallback",
                fallback=IntentType.FAQ,
                tenant=tenant.slug,
            )
            intent = IntentType.FAQ

        updates["intent"] = intent

        self._logger.info(
            "intent_detected",
            intent=intent,
            language=lang_result.language.value,
            method=lang_result.method,
            tenant=tenant.slug,
        )

        return updates  # type: ignore[return-value]


# ── Singleton ──

_intent_detector: IntentDetector | None = None


def get_intent_detector() -> IntentDetector:
    """Get or create the IntentDetector singleton."""
    global _intent_detector  # noqa: PLW0603
    if _intent_detector is None:
        _intent_detector = IntentDetector(
            gemini=get_gemini_service(),
            language_service=get_language_service(),
            input_guard=get_input_guard_service(),
        )
    return _intent_detector
