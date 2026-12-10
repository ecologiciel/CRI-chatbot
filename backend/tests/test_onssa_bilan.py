import hashlib
import re
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.v1.public_chat import _public_citation, _public_source_guard
from app.services.rag import onssa_bilan
from app.services.rag.numeric_evidence import normalize_excerpt

FIRST = (
    "Les contrôles des produits alimentaires en 2018 ont concerné 11 463 318 de tonnes de divers produits.\n"
    "Les inspecteurs de l’ONSSA ont réalisé 71 151 visites de contrôle sur le terrain dont 22 528 "
    "en commissions provinciales et préfectorales.\n"
    "au contrôle de 1 390 539 tonnes de produits alimentaires\n"
    "à la saisie et à la destruction de 5 441 tonnes de produits alimentaires impropres à la consommation\n"
    "A l’importation : ➢ 7 100 000 de tonnes de produits alimentaires ont été contrôlées.\n"
    "5 760 tonnes de produits ont été refoulées pour non-conformité aux normes réglementaires en vigueur.\n"
    "A l’exportation : ➢ 2 972 779 tonnes de produits alimentaires ont été contrôlées\n"
)
SECOND = (
    "Délivré au cours de cet année 1 036 agréments et autorisations sanitaires aux établissements et entreprises "
    "alimentaires, ce qui porte le nombre total à 6 653 agréments et autorisations sanitaires délivrés, "
    "depuis le lancement de cette opération."
)


@pytest.fixture
def report(monkeypatch):
    monkeypatch.setattr(
        onssa_bilan, "REPORT_TEXT_HASH", hashlib.sha256((FIRST + SECOND).encode()).hexdigest()
    )
    doc = SimpleNamespace(
        id="doc",
        title="Bilan 2018",
        source_authority="ONSSA",
        source_reference="Communiqué 03/2019",
        source_version="03/2019",
        source_url=None,
        published_at=date(2019, 1, 30),
        language="fr",
    )
    rows = [
        (
            doc,
            SimpleNamespace(
                qdrant_point_id=point,
                content=content,
                metadata_={"page_numbers": [1], "start_char": offset},
            ),
        )
        for point, content, offset in (("one", FIRST, 0), ("two", SECOND, len(FIRST)))
    ]

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda: rows)))

    return rows, SimpleNamespace(db_session=session)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "answer", "references"),
    [
        (
            "Donne les tonnages contrôlés en 2018 sur le marché local, à l’importation et à l’exportation. "
            "Leur somme correspond-elle au total annoncé ?",
            "11 463 318 tonnes [1–3]",
            4,
        ),
        (
            "Quelle part du tonnage total contrôlé en 2018 correspond à l’importation ? Arrondis à deux décimales.",
            "61,94 %",
            2,
        ),
        (
            "Quel pourcentage du tonnage contrôlé à l’importation a été refoulé ? Arrondis à trois décimales.",
            "0,081 %",
            2,
        ),
        (
            "Quel écart y a-t-il entre les tonnes refoulées à l’importation et les tonnes saisies et détruites sur le marché local ?",
            "319 tonnes",
            2,
        ),
        (
            "Combien de visites de contrôle sur le marché local ont eu lieu hors commissions provinciales et préfectorales ?",
            "48 623 visites",
            1,
        ),
        (
            "Combien d’agréments et d’autorisations ont été délivrés pendant l’année 2018, et quel était le cumul depuis le lancement ?",
            "6 653 [1]",
            1,
        ),
        (
            "Combien de lots ont été refoulés à l’importation en 2018 ?",
            "ne donne pas le nombre de lots",
            1,
        ),
        ("Donne le taux de refoulement à l’importation en 2018 à six décimales.", "0,081127 %", 2),
    ],
)
async def test_answer_uses_reviewed_passages(report, question, answer, references):
    rows, tenant = report
    result = await onssa_bilan.answer_onssa_bilan(tenant, question)
    assert answer in result["response"]
    [source] = result["sources"]
    passages = source["passages"]
    assert [item["number"] for item in passages] == list(range(1, references + 1))
    for passage in passages:
        chunk = next(chunk for _, chunk in rows if chunk.qdrant_point_id == passage["point_id"])
        assert passage["excerpt"] in normalize_excerpt(chunk.content)
        assert passage["page_numbers"] == [1]
        assert passage["point_id"] in result["chunk_ids"]
    display = _public_citation(source)
    assert all("point_id" not in passage for passage in display.model_dump()["passages"])
    assert [passage.excerpt for passage in display.passages] == [p["excerpt"] for p in passages]


@pytest.mark.asyncio
async def test_route_respects_year_and_report_integrity(report):
    rows, tenant = report
    assert (
        await onssa_bilan.answer_onssa_bilan(
            tenant, "Combien de lots ont été refoulés à l’importation en 2025 ?"
        )
        is None
    )
    assert (
        await onssa_bilan.answer_onssa_bilan(
            tenant, "Comment certifier un produit à l’exportation ?"
        )
        is None
    )
    rows[0][1].content = re.sub("5 760", "5 999", FIRST)
    result = await onssa_bilan.answer_onssa_bilan(
        tenant, "Combien de lots ont été refoulés à l’importation en 2018 ?"
    )
    assert "ne peux pas vérifier" in result["response"]
    assert "sources" not in result


@pytest.mark.asyncio
async def test_public_delivery_rejects_changed_evidence(report):
    rows, tenant = report
    tenant.db_schema = "tenant_onssa"
    result = await onssa_bilan.answer_onssa_bilan(
        tenant, "Combien de lots ont été refoulés à l’importation en 2018 ?"
    )
    doc, chunk = rows[0]
    current = SimpleNamespace(
        **vars(doc),
        qdrant_point_id=chunk.qdrant_point_id,
        content=chunk.content,
        chunk_metadata=chunk.metadata_,
    )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=0),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [current])),
    )
    async with _public_source_guard(tenant, result, session) as valid:
        assert valid
    current.content = current.content.replace("5 760", "5 999")
    async with _public_source_guard(tenant, result, session) as valid:
        assert not valid


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "question", "expected", "count"),
    [
        (
            "ar",
            "حسب حصيلة 2018، ما نسبة الوزن المراقب عند الاستيراد من إجمالي الوزن المراقب؟",
            "61,94٪",
            2,
        ),
        (
            "darija",
            "فحصيلة ديال ٢٠١٨، شحال بالمية كيمثل الوزن اللي تراقب فالاستيراد من مجموع الوزن المراقب؟",
            "61,94٪",
            2,
        ),
        ("ar", "كم بلغ عدد الشحنات المرفوضة عند الاستيراد في 2018؟", "لا تذكر عدد الشحنات", 1),
        ("darija", "فحصيلة 2018، شحال من شحنة ترفضات فالاستيراد؟", "ما كاينش عدد الشحنات", 1),
    ],
)
async def test_localized_report_reads_the_same_published_evidence(report, language, question, expected, count):
    _, tenant = report
    result = await onssa_bilan.answer_onssa_bilan(tenant, question, language=language)
    assert expected in result["response"]
    assert len(result["sources"][0]["passages"]) == count
    assert result["sources"][0]["language"] == "fr"
    if count == 1:
        assert "5 760 [1]" in result["response"]
    assert await onssa_bilan.answer_onssa_bilan(
        tenant, question.replace("2018", "2020").replace("٢٠١٨", "٢٠٢٠"), language=language
    ) is None
