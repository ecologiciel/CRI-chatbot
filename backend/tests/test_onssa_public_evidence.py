from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.v1.public_chat import _public_citation
from app.services.rag.onssa_public_evidence import answer_onssa_public_evidence


def corpus_row(category, title, section, content):
    source = SimpleNamespace(
        id=category,
        title=f"ONSSA — {title} (synthèse documentaire)",
        category=f"Corpus ONSSA · {category}",
        source_url="https://www.onssa.gov.ma/guide/",
        source_authority="Office National de Sécurité Sanitaire des Produits Alimentaires (ONSSA)",
        source_reference=title,
        source_version="Synthèse documentaire",
        published_at=None,
        language="fr",
    )
    chunk = SimpleNamespace(
        qdrant_point_id=f"valide-{category}",
        metadata_={"page_numbers": [1]},
        content=f"Synthèse documentaire • Relevé du 09/12/2026\n{section}\n{content}\nhttps://www.onssa.gov.ma/guide/",
    )
    return source, chunk


def tenant_with(*rows):
    @asynccontextmanager
    async def session():
        yield SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda: rows)))

    return SimpleNamespace(db_session=session)


@pytest.mark.asyncio
async def test_documentary_answer_links_multiple_current_approved_excerpts():
    archive = (
        "La présence d’un avis dans les archives ne confirme pas que son appel est encore ouvert."
    )
    payment = (
        "La page des prestations payantes permet de retrouver le portail et les tarifs en vigueur."
    )
    tenant = tenant_with(
        corpus_row("avis-annonces", "Avis et annonces", "Archives et délais", archive),
        corpus_row("eservices", "E-services", "Paiement", payment),
        corpus_row(
            "eservices",
            "E-services",
            "Autres services",
            "Le menu E-services rassemble le paiement et les autres portails.",
        ),
    )
    result = await answer_onssa_public_evidence(
        tenant, "Où trouver les avis et annonces et le paiement électronique ?"
    )
    assert "Avis et annonces" in result["response"]
    assert result["chunk_ids"] == ["valide-avis-annonces", "valide-eservices"]
    assert result["sources"][0]["passages"][0]["excerpt"] == archive
    assert result["sources"][1]["passages"][0]["excerpt"] == payment
    assert "Le menu E-services rassemble" in result["response"]


@pytest.mark.asyncio
async def test_exact_fee_selects_requested_row_and_declines_unsupported_edition():
    text = "C-SA-1, capacité limitée : 500 DH TTC par autorisation. C-SA-2, autre capacité : 2 000 DH TTC."
    tenant = tenant_with(corpus_row("tarifs-avicoles", "Tarifs 2025", "Autorisation", text))
    result = await answer_onssa_public_evidence(tenant, "Quel tarif TTC en 2025 pour C-SA-1 ?")
    assert "500 DH TTC" in result["response"]
    assert "2 000 DH TTC" not in result["response"]
    assert "500 DH TTC" in _public_citation(result["sources"][0]).passages[0].excerpt
    assert (
        "500 DH TTC"
        not in _public_citation({**result["sources"][0], "verified_public_tariff": False})
        .passages[0]
        .excerpt
    )
    assert (
        await answer_onssa_public_evidence(tenant, "Quel tarif TTC en 2020 pour C-SA-1 ?") is None
    )
    assert (
        await answer_onssa_public_evidence(tenant, "Calcule la somme des tarifs C-SA-1 et C-SA-2")
        is None
    )


@pytest.mark.asyncio
async def test_fallback_abstains_when_no_official_passage_matches():
    tenant = tenant_with(
        corpus_row(
            "autre", "Guide", "Traçabilité", "Cette rubrique traite de la traçabilité des semences."
        )
    )
    result = await answer_onssa_public_evidence(
        tenant, "Quel était le code de la fiche d’essai ?", fallback=True
    )
    assert result is None


@pytest.mark.asyncio
async def test_certificate_matches_direction_product_and_country_without_generation():
    rows = []
    for direction in ("Importation", "Exportation"):
        doc, chunk = corpus_row("certificats-" + direction, "Produits animaux", "", "unused")
        chunk.content = (
            "Répertoire documentaire • Tableau ONSSA consulté le 09/12/2026\n"
            f"{direction} — produits animaux et d’origine animale — Brésil — Lait et produits laitiers\n"
            f"https://www.onssa.gov.ma/{direction.lower()}-lait-bresil.pdf"
        )
        rows.append((doc, chunk))
    result = await answer_onssa_public_evidence(
        tenant_with(*rows),
        "Où trouver le modèle cité par l’ONSSA pour exporter des produits laitiers du Maroc vers le Brésil ?",
    )
    assert result["chunk_ids"] == ["valide-certificats-Exportation"]
    assert "exportation-lait-bresil.pdf" in result["response"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "question", "expected"),
    [
        ("ar", "أين يودع صاحب منشأة غذائية طلب الترخيص الصحي وما محتوى الملف؟", "شق إداري وشق تقني"),
        ("darija", "فين نحط طلب الترخيص الصحي لوحدة غذائية وشنو فالدوسي؟", "واحد إداري وواحد تقني"),
    ],
)
async def test_localized_answer_requires_the_reviewed_french_passage(language, question, expected):
    original = (
        "L’exploitant dépose la demande auprès du service d’inspection de l’ONSSA compétent "
        "pour la province d’implantation. Le dossier comprend des volets administratif et technique. "
        "Les formulaires distincts sont publiés sur la page des établissements agroalimentaires."
    )
    row = corpus_row("agrements", "Autorisations", "Établissements alimentaires", original)
    tenant = tenant_with(row)
    result = await answer_onssa_public_evidence(tenant, question, language=language)
    assert expected in result["response"]
    [source] = result["sources"]
    assert source["language"] == "fr"
    assert source["passages"][0]["excerpt"] == original

    row[1].content = row[1].content.replace("administratif et technique", "technique uniquement")
    assert await answer_onssa_public_evidence(tenant, question, language=language) is None
