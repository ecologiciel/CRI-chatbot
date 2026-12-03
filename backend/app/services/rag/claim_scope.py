"""Conservative detection of unscoped fee/deadline absence claims.

A match is not proof that the claim is false. The caller must abstain rather
than rewrite it as an institutional fact. This is not a general fact checker.
"""
from __future__ import annotations

import re
import unicodedata


def _fold(value: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", value.casefold()) if not unicodedata.combining(c))


_SENTENCE = re.compile(r"[.!?؟؛\n]+")
_FR_GRATUITY = re.compile(r"\bgratuit(?:e|s|es|ement)?\b")
_FR_COSTS_NOTHING = re.compile(r"\bne\s+coute(?:nt)?\s+rien\b")
_FR_SERVICE_OFFERED = re.compile(
    r"\b(?:prestation|demarche|procedure|service)\s+(?:est|sont)\s+offert(?:e|s|es)?\b"
)
_AR_GRATUITY = re.compile(r"\bمجان(?:ي(?:ة|ا)?|ا)\b")
_AR_WITHOUT_PAYMENT = re.compile(r"\bبدون\s+مقابل\b")
_FR_CHARGEABLE = re.compile(r"\b(?:payant(?:e|s|es)?|factur(?:e|ee|es|ees)|redevance(?:s)?)\b")
_AR_CHARGEABLE = re.compile(r"دفع\s+(?:ال)?رسوم|(?:بمقابل|مدفوع(?:ة)?)")


def mentions_gratuity(answer: str) -> bool:
    """Experimental lexical trigger, including negations and hypothetical text.

    This is intentionally not a semantic classification or a factuality check.
    Many equivalent expressions and languages are not covered.
    """
    folded = _fold(answer)
    return bool(_FR_GRATUITY.search(folded) or _FR_COSTS_NOTHING.search(folded)
                or _FR_SERVICE_OFFERED.search(folded) or _AR_GRATUITY.search(folded)
                or _AR_WITHOUT_PAYMENT.search(folded))


def gratuity_with_possible_fee_conflict(answer: str, passages: list[str]) -> bool:
    """Flag a narrow possible conflict, without claiming semantic equivalence.

    Different services, dates, conditions, and negations may cause false
    positives. Arabic and other fee formulations are not fully covered.
    This guard requires evaluation before use in production.
    """
    return mentions_gratuity(answer) and any(
        _FR_CHARGEABLE.search(_fold(p)) or _AR_CHARGEABLE.search(_fold(p)) for p in passages
    )
_FR_TERMS = re.compile(r"\b(?:tarifs?|delais?|frais|prix|couts?|redevances?|paiements?)\b")
_FR_LOCAL = re.compile(r"\b(?:extraits?|passages?|documents?|fiches?|informations?|contexte)\s+(?:(?:qui\s+ont\s+ete\s+)?(?:fournis?|consultes?|transmis?|disponibles?|presentes?|fournies?|consultees?)|a\s+notre\s+disposition)\b")
_FR_ACTOR = re.compile(r"\b(?:onssa|ompic|l['’]institution|l['’]office|l['’]organisme|le\s+ministere)\b")
_FR_SOURCE_RELATION = re.compile(r"\b(?:de|du|des|par)\s+(?:l['’])?$|\bd['’]$")
_FR_RELATIVE_NEGATIVE = re.compile(r"^\s*,?\s+qui\s+(?:ne\s+|n['’])")
_FR_NEGATIVE = re.compile(r"\b(?:ne\s+|n['’])(?:\w+\s+){0,4}(?:fixe|fixent|fixant|prevoit|prevoient|propose|proposent|determine|determinent|publie|publient|applique|appliquent|indique|indiquent|mentionne|mentionnent|facture|facturent|impose|imposent|existe|existent|demande|demandent)\s+(?:pas|plus|aucun|aucune|ni)\b")
_FR_NONE_FIXED = re.compile(r"\b(?:aucun|aucune)\s+(?:\w+\s+){0,7}(?:n['’]est|ne\s+sont|n['’]a|ne\s+sera|ne\s+seront)\s+(?:pas\s+)?(?:fixe|fixes|defini|definis|prevu|prevus|etabli|etablis|facture|factures|facturee|facturees|exige|exiges|exigee|exigees|demande|demandes|demandee|demandees)\b")
_FR_NONE_APPLIES = re.compile(r"\b(?:aucun|aucune)\s+(?:\w+\s+){0,4}ne\s+s['’]appliqu(?:e|ent)\b")
_AR_TERMS = re.compile(r"(?:رسوم|رسما|رسم|اسعار|سعر|تعريفات|تعريفة|تعريفه|اجال|اجل|مهلة|مهله|مدد|مدة|مده|تكلفة|تكلفه)")
_AR_LOCAL = re.compile(r"(?:الوثايق|المستندات|المقتطفات|المعلومات|السياق)\s+(?:المقدمة|المقدمه|المتاحة|المتاحه|المرفقة|المرفقه|المزودة|المزوده|الحالية|الحاليه)")
_AR_ACTOR = re.compile(r"(?:الموسسة|الهيية|الهيئه|المكتب|الوزارة|\bonssa\b|\bompic\b)")
_AR_NEGATIVE = re.compile(r"(?:لا\s+(?:\S+\s+){0,3}(?:تحدد|يوجد|توجد|توفر|تفرض|تنشر|يحدد)|(?:ليس|ليست|لا\s+يوجد|لا\s+توجد))")
_EN_TERMS = re.compile(r"\b(?:fees?|prices?|tariffs?|charges?|deadlines?|timeframes?|time\s+limits?)\b")
_EN_LOCAL = re.compile(r"\b(?:provided|supplied|consulted|available|retrieved)\s+(?:documents?|excerpts?|passages?|information|context)\b|\b(?:documents?|excerpts?|passages?)\s+(?:provided|supplied|consulted|retrieved)\b")
_EN_ACTOR = re.compile(r"\b(?:onssa|ompic|the\s+(?:institution|agency|office|authority))\b")
_EN_NEGATIVE = re.compile(r"\b(?:does\s+not|doesn't|do\s+not|never)\s+(?:\w+\s+){0,3}(?:set|charge|publish|specify|provide|have|establish)\b|\b(?:there\s+(?:is|are)\s+no|no\s+\w+(?:\s+\w+){0,5}\s+(?:is|are)\s+(?:set|specified|established|charged))\b")


def _fr_actor_outside_source_relation(sentence: str) -> bool:
    """Do not treat an organization named as a source as the claim's actor.

    A second institutional mention must still be considered independently.
    This narrow syntactic exemption is not a factual provenance check.
    """
    return any(not _FR_SOURCE_RELATION.search(sentence[:match.start()])
               or _FR_RELATIVE_NEGATIVE.search(sentence[match.end():])
               for match in _FR_ACTOR.finditer(sentence))


def unscoped_global_absence(answer: str) -> bool:
    """Catch narrow patterns of global negative claims, irrespective of evidence.

    Explicitly bounded statements about supplied excerpts are permitted unless
    the same sentence also makes an institution-level negative claim.
    """
    for sentence in _SENTENCE.split(_fold(answer)):
        passive_absence = _FR_NONE_FIXED.search(sentence) or _FR_NONE_APPLIES.search(sentence)
        if _FR_TERMS.search(sentence) and (_FR_NEGATIVE.search(sentence) or passive_absence):
            # A bounded first clause must not shield a second passive claim.
            # This may abstain on two separately bounded clauses; be conservative.
            if _FR_LOCAL.search(sentence) and _FR_NEGATIVE.search(sentence) and passive_absence:
                return True
            if not _FR_LOCAL.search(sentence) or _fr_actor_outside_source_relation(sentence):
                return True
        if _AR_TERMS.search(sentence) and _AR_NEGATIVE.search(sentence):
            if not _AR_LOCAL.search(sentence) or _AR_ACTOR.search(sentence):
                return True
        if _EN_TERMS.search(sentence) and _EN_NEGATIVE.search(sentence):
            if not _EN_LOCAL.search(sentence) or _EN_ACTOR.search(sentence):
                return True
    return False
