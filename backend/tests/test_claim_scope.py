"""Narrow scope detector: conservative, not a general factuality check."""
import pytest
from app.services.rag.claim_scope import mentions_gratuity, unscoped_global_absence


@pytest.mark.parametrize("text", [
    "La prestation est offerte.", "La démarche est offerte.", "الخدمة بدون مقابل.",
])
def test_experimental_gratuity_trigger_covers_selected_variants(text):
    assert mentions_gratuity(text)


@pytest.mark.parametrize("text", [
    "La possibilité est offerte de consulter le dossier.",
    "Les documents présentent les services offerts.",
    "Les conditions tarifaires sont inconnues.",
])
def test_experimental_gratuity_trigger_avoids_selected_offer_contexts(text):
    assert not mentions_gratuity(text)


@pytest.mark.parametrize('text', [
    "L'ONSSA ne fixe pas de délai garanti pour une demande particulière.",
    "L’ONSSA ne fixant ni tarif précis ni délai garanti pour une demande particulière.",
    "Les documents officiels ne fixent ni tarif précis ni délai garanti.",
    "Les documents officiels de l'institution ne fixent aucun délai garanti.",
    "Les documents officiels de l'institution n'indiquent aucun délai garanti pour l'obtention d'un certificat.",
    "L'ONSSA ne facture aucun frais pour cette démarche.",
    "Les documents officiels ne mentionnent pas de tarif pour cette prestation.",
    "Les documents à notre disposition indiquent que l'ONSSA ne facture aucun frais.",
    "Les documents consultés de l'ONSSA précisent que l'ONSSA ne facture aucun frais.",
    "Les documents consultés de l'ONSSA, qui ne facture aucun frais, sont disponibles.",
    "Les documents consultés de l'ONSSA n'indiquent aucun tarif, mais aucun tarif n'est fixé pour cette prestation.",
    "Les documents consultés n'indiquent aucun tarif, mais aucun tarif n'est fixé pour cette prestation.",
    "Le service n'impose aucun frais pour délivrer le certificat.",
    "L'ONSSA ne facture aucun frais supplémentaire pour cette opération.",
    "Il n'existe aucun tarif pour cette prestation.",
    "Aucun frais ne s'applique à cette démarche.",
    "Aucune redevance n'est facturée pour cette procédure.",
    "Les documents consultés ne mentionnent aucun tarif, mais aucune redevance n'est facturée.",
    "Aucun paiement ne sera demandé pour cette démarche.",
    "Aucun frais n'est exigé par le service.",
    "L'ONSSA ne demande pas de paiement.",
    "Les documents consultés n'indiquent aucun tarif, mais aucun frais ne s'applique à la démarche.",
    "No fee is charged for this service.",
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
    "Les documents consultés n'indiquent aucun délai garanti pour l'obtention d'un certificat.",
    "Les documents consultés de l'ONSSA ne mentionnent pas de frais.",
    "Les documents fournis par l'ONSSA n'indiquent aucun délai.",
    "Les extraits consultés de l'Office ne précisent pas de tarif.",
    "Les documents consultés n'indiquent aucun tarif. Aucun délai n'est fixé dans les documents consultés.",
    "Les documents fournis ne mentionnent pas de tarif pour cette prestation.",
    "Aucun tarif ne s'applique dans les documents fournis.",
    "Aucune redevance n'est mentionnée dans les documents consultés.",
    "Les documents à notre disposition n'indiquent pas de tarif précis pour la certification des cargaisons.",
    "La fiche fournie ne mentionne pas de tarif pour cette prestation.",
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
