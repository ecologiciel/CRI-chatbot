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
_FR_TERMS = re.compile(r"\b(?:tarifs?|delais?|frais|prix|couts?|redevances?)\b")
_FR_LOCAL = re.compile(r"\b(?:extraits?|passages?|documents?|informations?|contexte)\s+(?:qui\s+ont\s+ete\s+)?(?:fournis?|consultes?|transmis?|disponibles?|presentes?)\b")
_FR_ACTOR = re.compile(r"\b(?:onssa|ompic|l['’]institution|l['’]office|l['’]organisme|le\s+ministere)\b")
_FR_NEGATIVE = re.compile(r"\b(?:ne\s+|n['’])(?:\w+\s+){0,4}(?:fixe|fixent|fixant|prevoit|prevoient|propose|proposent|determine|determinent|publie|publient|applique|appliquent)\s+(?:pas|plus|aucun|aucune|ni)\b")
_FR_NONE_FIXED = re.compile(r"\b(?:aucun|aucune)\s+(?:\w+\s+){0,7}(?:n['’]est|ne\s+sont|n['’]a)\s+(?:pas\s+)?(?:fixe|fixes|defini|definis|prevu|prevus|etabli|etablis)\b")
_AR_TERMS = re.compile(r"(?:رسوم|رسما|رسم|اسعار|سعر|تعريفات|تعريفة|تعريفه|اجال|اجل|مهلة|مهله|مدد|مدة|مده|تكلفة|تكلفه)")
_AR_LOCAL = re.compile(r"(?:الوثايق|المستندات|المقتطفات|المعلومات|السياق)\s+(?:المقدمة|المقدمه|المتاحة|المتاحه|المرفقة|المرفقه|المزودة|المزوده|الحالية|الحاليه|المتوفرة|المتوفره)")
_AR_ACTOR = re.compile(r"(?:الموسسة|الهيية|الهيئه|المكتب|الوزارة|\bonssa\b|\bompic\b)")
_AR_NEGATIVE = re.compile(r"(?:لا\s+(?:\S+\s+){0,3}(?:تحدد|يوجد|توجد|توفر|تفرض|تنشر|يحدد)|(?:ليس|ليست|لا\s+يوجد|لا\s+توجد))")
_EN_TERMS = re.compile(r"\b(?:fees?|prices?|tariffs?|charges?|deadlines?|timeframes?|time\s+limits?)\b")
_EN_LOCAL = re.compile(r"\b(?:provided|supplied|consulted|available|retrieved)\s+(?:documents?|excerpts?|passages?|information|context)\b|\b(?:documents?|excerpts?|passages?)\s+(?:provided|supplied|consulted|retrieved)\b")
_EN_ACTOR = re.compile(r"\b(?:onssa|ompic|the\s+(?:institution|agency|office|authority))\b")
_EN_NEGATIVE = re.compile(r"\b(?:does\s+not|doesn't|do\s+not|never)\s+(?:\w+\s+){0,3}(?:set|charge|publish|specify|provide|have|establish)\b|\b(?:there\s+(?:is|are)\s+no|no\s+\w+(?:\s+\w+){0,5}\s+(?:is|are)\s+(?:set|specified|established))\b")
_MASKED_AMOUNT = re.compile(r"\[AMOUNT_\d+\]")
_FREE_CLAIM = re.compile(
    r"\b(?:gratuit(?:e|es|s|ement)?|sans\s+(?:aucuns?\s+)?frais|aucuns?\s+frais|"
    r"free\s+of\s+charge|no\s+(?:fees?|charge)|free)\b|"
    r"(?:مجانا|مجاني(?:ة|ه)?|دون\s+رسوم|بدون\s+رسوم)", re.IGNORECASE,
)
_FREE_NEGATION = re.compile(r"(?:\b(?:pas|non|not|never|isn't)|غير|ليست|ليس)\s*$")


def _has_free_claim(text: str) -> bool:
    folded = _fold(text)
    return any(not _FREE_NEGATION.search(folded[max(0, match.start() - 20):match.start()])
               for match in _FREE_CLAIM.finditer(folded))


def free_claim_with_masked_amount(answer: str, passages: list[str]) -> bool:
    """Flag some potentially contradictory free claims without revealing amounts.

    An amount in an unrelated passage can cause a false refusal; many paraphrases
    or contradictions will be missed. A match is not a factual determination.
    """
    return _has_free_claim(answer) and any(_MASKED_AMOUNT.search(p) for p in passages)


def free_claim_without_lexical_support(answer: str, passages: list[str]) -> bool:
    """Refuse certain free claims without a retrieved lexical cue, not a fact check.

    An unrelated or negated cue may still be misunderstood, and valid paraphrases
    may be refused; sources still need independent semantic and human review.
    """
    return _has_free_claim(answer) and not any(_has_free_claim(p) for p in passages)


def unscoped_global_absence(answer: str) -> bool:
    """Catch narrow patterns of global negative claims, irrespective of evidence.

    Explicitly bounded statements about supplied excerpts are permitted unless
    the same sentence also makes an institution-level negative claim.
    """
    for sentence in _SENTENCE.split(_fold(answer)):
        if (_FR_TERMS.search(sentence) and (_FR_NEGATIVE.search(sentence) or _FR_NONE_FIXED.search(sentence))
                and (not _FR_LOCAL.search(sentence) or _FR_ACTOR.search(sentence))):
            return True
        if (_AR_TERMS.search(sentence) and _AR_NEGATIVE.search(sentence)
                and (not _AR_LOCAL.search(sentence) or _AR_ACTOR.search(sentence))):
            return True
        if (_EN_TERMS.search(sentence) and _EN_NEGATIVE.search(sentence)
                and (not _EN_LOCAL.search(sentence) or _EN_ACTOR.search(sentence))):
            return True
    return False
