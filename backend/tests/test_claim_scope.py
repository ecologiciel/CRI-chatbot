"""Narrow scope detector: conservative, not a general factuality check."""
import pytest

from app.services.rag.claim_scope import (
    free_claim_with_masked_amount,
    free_claim_without_lexical_support,
    unscoped_global_absence,
)


@pytest.mark.parametrize('text', [
    "L'ONSSA ne fixe pas de délai garanti pour une demande particulière.",
    "L’ONSSA ne fixant ni tarif précis ni délai garanti pour une demande particulière.",
    "Les documents officiels ne fixent ni tarif précis ni délai garanti.",
    "Les documents officiels de l'institution ne fixent aucun délai garanti.",
    "Aucun délai précis ni garanti n'est fixé pour une demande particulière.",
    "L'institution n'applique aucun frais à cette démarche.",
    "Les documents fournis n'indiquent aucun délai. L'ONSSA ne fixe pas de délai garanti.",
    "المؤسسة لا تحدد رسوما لهذه الشهادات.",
    "الوثائق المتاحة تشير إلى أن ONSSA لا تحدد رسوم الشهادة.",
    "لا توفر المؤسسة تعريفات أو أسعاراً دقيقة ومحددة للطلبات أو الشهادات.",
    "The institution does not set any fees.",
    "There is no fixed deadline for this service.",
])
def test_unscoped_claim_is_flagged(text):
    assert unscoped_global_absence(text)


@pytest.mark.parametrize('text', [
    "Les documents fournis n'indiquent aucun délai garanti.",
    "Les extraits consultés ne mentionnent pas de tarif.",
    "Les informations fournies ne contiennent pas le tarif exact pour 2027.",
    "Les frais indiqués dans la fiche sont de 250 DH.",
    "Selon la source, le traitement prend trois jours ouvrables.",
    "Le service applique un tarif variable selon la catégorie.",
    "الوثائق المقدمة لا تتضمن الرسوم.",
    "الوثائق المتاحة لا تحدد رسوماً دقيقة.",
    "الرسوم غير متوفرة في الوثائق الحالية، حيث تشير البيانات إلى أن الوثائق لا تحدد آجالاً مضمونة.",
    "المعلومات المتاحة لا تحدد مدة تقديم الشهادة.",
    "The supplied documents do not specify any fee.",
    "The published tariff is 250 MAD.",
    "The quoted excerpts do not indicate an exact deadline.",
])
def test_scoped_or_positive_statements_are_preserved(text):
    assert not unscoped_global_absence(text)


@pytest.mark.parametrize("answer", ["Cette démarche est gratuite.", "La procédure est sans frais.",
                                     "الخدمة مجانية.", "The service is free of charge."])
def test_free_claim_with_masked_amount_is_flagged(answer):
    assert free_claim_with_masked_amount(answer, ["La prestation coûte [AMOUNT_1]."])


def test_masked_amount_rule_is_not_a_semantic_verifier():
    # Conservative false refusal: a retrieved unrelated tariff is enough.
    assert free_claim_with_masked_amount("L'inscription A est gratuite.", ["Service B : [AMOUNT_1]"])
    # No proof a free claim without a detected placeholder is correct.
    assert not free_claim_with_masked_amount("L'inscription est gratuite.", ["Tarif : 10 euros"])
    assert not free_claim_with_masked_amount("Les documents ne précisent pas le tarif.", ["[AMOUNT_1]"])


@pytest.mark.parametrize("answer", ["La démarche est gratuite.", "Il n'y a aucun frais.",
                                     "الخدمة مجانية.", "The service is free of charge."])
def test_free_claim_without_any_lexical_support_is_flagged(answer):
    assert free_claim_without_lexical_support(answer, ["La demande est déposée au guichet."])


def test_free_cue_rule_has_known_limitations():
    assert not free_claim_without_lexical_support("L'inscription A est gratuite.", ["Le service B est gratuit."])
    assert not free_claim_without_lexical_support("La démarche est gratuite.", ["الخدمة مجانية."])
    assert not free_claim_without_lexical_support("La démarche n'est pas gratuite.", ["[AMOUNT_1]"])
    assert free_claim_without_lexical_support("La démarche est gratuite.", ["Le service n'est pas gratuit."])
    assert not free_claim_with_masked_amount("La démarche n'est pas gratuite.", ["[AMOUNT_1]"])
