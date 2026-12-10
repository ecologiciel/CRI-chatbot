from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.v1.public_chat import _public_citation, _public_source_guard
from app.schemas.rag import RetrievedChunk
from app.services.rag import onssa_verified_numbers as numbers


@pytest.fixture
def corpus(monkeypatch):
    docs = {
        numbers.TARIFF: (
            [1],
            "C-SA-1, capacité jusqu’à 5 000 têtes incluses : 500 DH TTC par autorisation. "
            "C-SA-2, capacité au-delà de 5 000 têtes : 2 000 DH TTC par autorisation. "
            "C-SA-3, unité de couvaison : 5 000 DH TTC par autorisation d’exercice ou de renouvellement. "
            "C-SA-4, transport de volailles : 500 DH TTC par autorisation ou renouvellement.\n"
            + numbers.TARIFF + "#page=5",
        ),
        numbers.APPROVALS: (
            [1],
            "contrôle avant la mise en service, un contrôle sanitaire tous les trois ans "
            "et le contrôle de qualification au moins tous les six ans.\n" + numbers.ATP,
        ),
        numbers.SEEDS: (
            [1],
            "L’article 3 détaille les pièces. Il demande notamment une copie du registre du commerce "
            "délivrée depuis 3 mois au maximum à la date du dépôt, avec l’activité indiquée.\n"
            + numbers.SEEDS + "#page=2",
        ),
        numbers.VARIETIES: (
            [4, 5],
            'Fraisier Fragaria x Ananassa Duch " 20 ans\n'
            'Myrtille; Myrtille en Vaccinium corymbosum L. "\n25 ans',
        ),
        numbers.CODEX: (
            [1],
            "28ème session du Comité 12/10/2026 au 17/10/2026 Perth\n(CCFICS 28)\n"
            "19ème session du Comité (CCCF 19) 19/10/2026 au 23/10/2026\n"
            "56ème session du Comité (CCFH 56) TBA\nTBA : To Be Announced",
        ),
    }
    chunks = {
        url: RetrievedChunk(
            f"point-{i}", f"doc-{i}", content, 0,
            {"title": "Document public", "source_url": url, "page_numbers": pages, "language": "fr"},
        )
        for i, (url, (pages, content)) in enumerate(docs.items())
    }

    async def load(tenant, groups, *, source_url):
        chunk = chunks[source_url]
        if source_url == numbers.APPROVALS:
            overlap = replace(chunk, chunk_id="overlap", content=chunk.content.splitlines()[0])
            return [("public", overlap), ("public", chunk)]
        return [("public", chunk)]

    monkeypatch.setattr(numbers, "load_onssa_chunks", load)
    return chunks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "query", "expected", "reference"),
    [
        (
            "ar", "حسب تعريفات تربية الدواجن 2025، سعر 5000 طائر و5001 طائر وفرق السعر؟",
            ["C-SA-1", "500 درهم", "C-SA-2", "2 000 درهم", "1 500 درهم"], numbers.TARIFF + "#page=5",
        ),
        (
            "darija", "تعريفة 2025: حسب جوج تراخيص C-SA-2، ترخيص واحد C-SA-3، وترخيص واحد C-SA-4.",
            ["9 500 درهم", "2 × 2 000 + 5 000 + 500"], numbers.TARIFF + "#page=5",
        ),
        (
            "ar", "ATP كم فحص تأهيل وفحص صحي خلال 12 سنة في آخر موعد، مع استبعاد الفحص الأول؟",
            ["4", "3، 6، 9، 12", "2", "6، 12"], numbers.ATP,
        ),
        (
            "darija", "شحال من شهر لنسخة السجل التجاري حسب القرار 295 لسنة 2021؟ من أربعة شهور؟",
            ["3 شهور", "4 شهور", "ما كتستوفيش"], numbers.SEEDS + "#page=2",
        ),
        (
            "darija", "مدة الحماية للعنب البري myrtille والفريز fraisier، والفرق؟",
            ["25 عام", "20 عام", "5 سنين", "25٪", "الصفحة 5"], numbers.VARIETIES + "#page=5",
        ),
        (
            "ar", "ما مدة CCFICS 28 وCCCF 19 في برنامج Codex 2026؟",
            ["12/10/2026", "17/10/2026", "6 أيام", "19/10/2026", "23/10/2026", "5 أيام", "1 يوم"],
            numbers.CODEX + "#page=1",
        ),
        (
            "darija", "Codex ديال 2026: شحال مدة CCFH 56؟",
            ["TBA", "ما نقدرش"], numbers.CODEX + "#page=1",
        ),
    ],
)
async def test_calculates_from_active_passages(corpus, language, query, expected, reference):
    answer = await numbers.answer_onssa_verified_numbers(None, query, language)
    assert answer is not None
    assert all(text in answer["response"] for text in expected)
    [source] = answer["sources"]
    assert source["verified_reference_url"] == reference
    public = _public_citation(source)
    assert public.url == reference
    if "#page=" in reference:
        assert public.page_numbers == [int(reference.split("#page=")[1])]
    if reference == numbers.ATP:
        assert answer["chunk_ids"] == [corpus[numbers.APPROVALS].chunk_id]
    if reference.startswith(numbers.TARIFF):
        assert "DH TTC" in public.passages[-1].excerpt and "[AMOUNT" not in public.passages[-1].excerpt


@pytest.mark.asyncio
async def test_delivery_checks_reference_against_published_chunk(corpus, monkeypatch):
    result = await numbers.answer_onssa_verified_numbers(
        None, "كم عمر نسخة السجل التجاري للقرار 295 لسنة 2021؟", "ar"
    )
    [source] = result["sources"]
    chunk = corpus[numbers.SEEDS]
    row = SimpleNamespace(
        qdrant_point_id=chunk.chunk_id, content=chunk.content, chunk_metadata=chunk.metadata,
        id=chunk.document_id, title=source["title"], source_authority=source["authority"],
        source_reference=source["reference"], source_version=source["version"],
        source_url=source["url"], published_at=None, language=source["language"],
    )
    monkeypatch.setattr("app.api.v1.public_chat.set_tenant_search_path", AsyncMock())
    session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [row])))
    tenant = SimpleNamespace(slug="onssa", db_schema="tenant_onssa")
    async with _public_source_guard(tenant, result, session) as current:
        assert current

    source["verified_reference_url"] = numbers.SEEDS + "#page=99"
    async with _public_source_guard(tenant, result, session) as current:
        assert not current
