"""Verified numeric answers for selected public ONSSA documents."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from fractions import Fraction

from app.core.tenant import TenantContext
from app.schemas.rag import RetrievedChunk
from app.services.rag.generation import GenerationService
from app.services.rag.numeric_evidence import format_rounded, normalize_excerpt
from app.services.rag.onssa_language import normalize_arabic
from app.services.rag.onssa_public_evidence import load_onssa_chunks

ONSSA = "https://www.onssa.gov.ma"
TARIFF = (
    ONSSA + "/wp-content/uploads/2025/05/DECISION-fixant-de-la-liste-des-tarifs-des-prestations-payantes-2025.pdf"
)
APPROVALS = ONSSA + "/agrement-et-autorisation/"
ATP = APPROVALS + "engins-de-transport-des-denrees-perissables/"
SEEDS = ONSSA + "/wp-content/uploads/2021/11/decision-agrement-commercialisation-semences-plants.PDF"
VARIETIES = ONSSA + "/wp-content/uploads/2026/09/liste-especes-varietes-protegeables-duree-protection-maroc-1.pdf"
CODEX = ONSSA + "/wp-content/uploads/2026/07/Programme-des-reunions-Codex-2026-VF.pdf"

_CODE = re.compile(r"\bC-SA-[1-4]\b", re.I)
_INTEGER = r"(?:[0-9]{1,3}(?: [0-9]{3})+|[0-9]+)"
_NUMERAL = r"\d{1,3}|واحد|جوج|ثلاث[ة]?|تلات[ة]?|اربع[ة]?|خمس[ة]?|ست[ة]?"
_COUNTS = {
    "واحد": 1, "جوج": 2, "ثلاث": 3, "ثلاثة": 3, "تلات": 3, "تلاتة": 3,
    "اربع": 4, "اربعة": 4, "خمس": 5, "خمسة": 5, "ست": 6, "ستة": 6,
}
_FRENCH_COUNTS = {"trois": 3, "six": 6}
_QUANTITY = re.compile(
    rf"(?:(?P<twin>ترخيصين|ترخيصان)|ترخيص\s+(?P<one>واحد)|"
    rf"(?P<n>{_NUMERAL})\s+(?:ترخيص|تراخيص))"
    r"\s*(?:من\s+)?(?P<code>C-SA-[1-4])\b",
    re.I,
)
_BIRDS = re.compile(r"(?<!\d)(\d{1,3}(?:[ ,]\d{3})+|\d{1,8})\s*(?:طائر|طيور|طير|راس)\b")
_CODEX_CODES = re.compile(r"(?<![A-Z0-9])CC[A-Z]{2,6}\s+\d{1,3}(?![A-Z0-9])", re.I)
_CODEX_SESSION = re.compile(r"(?m)(?=^\d+\s*(?:ème|e|er)\s+session\b)", re.I)
_DATE_RANGE = re.compile(r"(\d{2}/\s*\d{2}/\d{4})\s+au\s+(\d{2}/\s*\d{2}/\d{4})")


@dataclass(frozen=True)
class Fact:
    chunk: RetrievedChunk
    excerpt: str
    values: tuple[str, ...]


def _amount(value: str) -> int:
    return int(value.replace(" ", "").replace(",", ""))


def _quantity(value: str) -> int:
    return int(value) if value.isdigit() else _COUNTS[value]


def _fmt(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def _locate(chunks: list[RetrievedChunk], pattern: str, *, page: int | None = None) -> Fact | None:
    matches: dict[tuple[str, ...], Fact] = {}
    for chunk in chunks:
        if page is not None and page not in chunk.metadata["page_numbers"]:
            continue
        for match in re.finditer(pattern, normalize_excerpt(chunk.content), re.I):
            fact = Fact(chunk, match.group(), match.groups())
            matches.setdefault(fact.values, fact)
    return next(iter(matches.values())) if len(matches) == 1 else None


def _result(
    answer: str, facts: list[Fact], reference_url: str, *, tariff: bool = False
) -> dict | None:
    if any(fact.chunk.document_id != facts[0].chunk.document_id for fact in facts):
        return None
    chunks = list({fact.chunk.chunk_id: fact.chunk for fact in facts}.values())
    [source] = GenerationService._build_sources(chunks)
    source["verified_reference_url"] = reference_url
    source["verified_public_tariff"] = tariff
    source["passages"] = [
        {
            "number": i,
            "point_id": fact.chunk.chunk_id,
            "excerpt": fact.excerpt,
            "page_numbers": fact.chunk.metadata["page_numbers"],
        }
        for i, fact in enumerate(facts, 1)
    ]
    return {
        "response": answer,
        "language": "ar",
        "intent": "onssa_verified_numbers",
        "sources": [source],
        "chunk_ids": [chunk.chunk_id for chunk in chunks],
    }


def _tariff_answer(query: str, chunks: list[RetrievedChunk], darija: bool) -> dict | None:
    capacities = [_amount(value) for value in _BIRDS.findall(query)]
    codes = list(dict.fromkeys(code.upper() for code in _CODE.findall(query)))
    quantities = Counter()
    for match in _QUANTITY.finditer(query):
        code = match["code"].upper()
        quantities[code] += 2 if match["twin"] else _quantity(match["n"] or "واحد")
    asks_total = bool(re.search(r"مجموع|اجمالي|حساب|نحسب|حسب", query))
    if capacities:
        if not 1 <= len(capacities) <= 2 or quantities:
            return None
        threshold = _locate(chunks, rf"C-SA-1, capacité jusqu’à ({_INTEGER}) têtes incluses")
        if threshold is None:
            return None
        ceiling = _amount(threshold.values[0])
        codes = ["C-SA-1" if capacity <= ceiling else "C-SA-2" for capacity in capacities]
    elif not codes or (asks_total and (quantities.keys() != set(codes) or not all(quantities.values()))):
        return None

    facts = {}
    for code in dict.fromkeys(codes):
        fact = _locate(chunks, rf"{code},[^:]+?: ({_INTEGER}) DH TTC par autorisation[^.\n]*\.")
        if fact is None:
            return None
        facts[code] = fact
    charges = {code: _amount(fact.values[0]) for code, fact in facts.items()}

    currency = "درهم مع الضريبة" if darija else "درهم شامل الضريبة"
    lines = []
    if capacities:
        for capacity, code in zip(capacities, codes, strict=True):
            label = f"بالنسبة لضيعة فيها {_fmt(capacity)} طير" if darija else f"لسعة {_fmt(capacity)} طائر"
            lines.append(f"{label}، الرمز {code} والثمن {_fmt(charges[code])} {currency} للترخيص.")
        if len(codes) == 2 and re.search(r"فرق|الفرق", query):
            delta = abs(charges[codes[1]] - charges[codes[0]])
            lines.append(f"الفرق هو {_fmt(delta)} {currency}.")
    else:
        lines = [f"{code} — {_fmt(charges[code])} {currency} للترخيص." for code in codes]
        if quantities:
            total = sum(quantities[code] * charges[code] for code in codes)
            terms = [
                f"{quantities[code]} × {_fmt(charges[code])}" if quantities[code] != 1 else _fmt(charges[code])
                for code in codes
            ]
            lines.append(f"المجموع هو {_fmt(total)} {currency} ({' + '.join(terms)}).")

    lines.append("المصدر: جدول الأونسا لسنة 2025، الصفحة 5 من الملف الأصلي.")
    evidence = list(facts.values())
    if capacities and "C-SA-1" not in facts:
        evidence.insert(0, threshold)
    return _result("\n".join(lines), evidence, TARIFF + "#page=5", tariff=True)


def _atp_answer(query: str, chunks: list[RetrievedChunk], darija: bool) -> dict | None:
    horizon = re.search(r"(\d{1,2})\s*(?:سنة|سنوات|سنه|عام|اعوام)\b", query)
    if not horizon or not re.search(r"اخر\s+(?:اجل|موعد)", query):
        return None
    if not re.search(r"استبع(?:د|اد)|استثناء|خارج الحساب|بلا", query):
        return None
    # The chunk before this one can contain the same sentence through overlap.
    # Keep the passage that also contains the original locator.
    fact = _locate(
        [chunk for chunk in chunks if ATP in chunk.content.split()],
        r"contrôle avant la mise en service, un contrôle sanitaire tous les (trois|\d+) ans "
        r"et le contrôle de qualification au moins tous les (six|\d+) ans\.",
    )
    if fact is None:
        return None
    sanitary, qualification = [
        int(value) if value.isdigit() else _FRENCH_COUNTS[value.lower()] for value in fact.values
    ]
    years = int(horizon[1])
    if not 1 <= years <= 30 or not sanitary or not qualification:
        return None
    schedule = [list(range(interval, years + 1, interval)) for interval in (sanitary, qualification)]
    timeline = ["، ".join(map(str, entries)) or "—" for entries in schedule]
    if darija:
        answer = (
            f"إلى تدار كل فحص فآخر أجل دوري، فـ {years} عام كاينين {len(schedule[0])} فحوصات صحية "
            f"(كل {sanitary} سنين، فالأعوام {timeline[0]}) و{len(schedule[1])} فحوصات ديال التأهيل "
            f"(كل {qualification} سنين على الأكثر بين فحصين، فالأعوام {timeline[1]}). "
            "الحساب بلا فحص قبل التشغيل وبلا الفحوصات الاستثنائية."
        )
    else:
        answer = (
            f"عند إجراء الفحوص في آخر أجل دوري، خلال {years} سنة يكون العدد {len(schedule[0])} للفحص الصحي "
            f"(كل {sanitary} سنوات، في السنوات {timeline[0]}) و{len(schedule[1])} لفحص التأهيل "
            f"(بفاصل أقصاه {qualification} سنوات، في السنوات {timeline[1]}). "
            "لا يشمل الحساب الفحص قبل التشغيل أو الفحوص الاستثنائية."
        )
    return _result(answer + "\nالمصدر: صفحة الأونسا عن دورية فحوص ATP.", [fact], ATP)


def _seed_answer(query: str, chunks: list[RetrievedChunk], darija: bool) -> dict | None:
    fact = _locate(
        chunks,
        r"L’article 3 détaille les pièces\. Il demande notamment une copie du registre du commerce "
        r"délivrée depuis (\d+|trois) mois au maximum à la date du dépôt, avec l’activité indiquée\.",
    )
    if fact is None:
        return None
    value = fact.values[0]
    limit = int(value) if value.isdigit() else _FRENCH_COUNTS[value.lower()]
    example = re.search(rf"(?:قبل|منذ|من)\s+({_NUMERAL})\s+(?:اشهر|شهور|شهر)\b", query)
    answer = (
        f"أقصى مدة لنسخة السجل التجاري نهار كيتحط الطلب هي {limit} شهور."
        if darija
        else f"يجب ألا يتجاوز عمر نسخة السجل التجاري {limit} أشهر عند إيداع الطلب."
    )
    if example:
        months = _quantity(example[1])
        if darija:
            answer += (
                f" نسخة خرجات من {months} شهور ما كتستوفيش هاد الشرط."
                if months > limit else f" نسخة خرجات من {months} شهور كتستوفي شرط المدة."
            )
        else:
            answer += (
                f" النسخة الصادرة قبل {months} أشهر تتجاوز الحد الأقصى."
                if months > limit else f" النسخة الصادرة قبل {months} أشهر تستوفي شرط المدة."
            )
    return _result(answer + "\nالمصدر: المادة 3 من القرار رقم 295، الصفحة 2 من الملف الأصلي.", [fact], SEEDS + "#page=2")


def _variety_answer(chunks: list[RetrievedChunk], darija: bool) -> dict | None:
    berry = _locate(chunks, r"\bMyrtille; Myrtille en Vaccinium corymbosum L\.[^0-9]{0,45}(\d+) ans", page=5)
    strawberry = _locate(chunks, r"\bFraisier [^0-9]{0,85}Fragaria x Ananassa Duch[^0-9]{0,10}(\d+) ans", page=5)
    if berry is None or strawberry is None:
        return None
    longer, baseline = int(berry.values[0]), int(strawberry.values[0])
    if not 0 < baseline <= longer:
        return None
    gap = longer - baseline
    share = format_rounded(Fraction(gap * 100, baseline), 2)
    if "," in share:
        share = share.rstrip("0").rstrip(",")
    answer = (
        f"العنب البري محميّ {longer} عام والفريز {baseline} عام. الفرق {gap} سنين، "
        f"يعني {share}٪ زايدة مقارنة مع مدة الفريز ({gap} ÷ {baseline} × 100)."
        if darija
        else f"مدة حماية العنب البري {longer} سنة، وتوت الأرض {baseline} سنة. الفرق {gap} سنوات، "
        f"أي زيادة قدرها {share}٪ قياساً إلى مدة توت الأرض ({gap} ÷ {baseline} × 100)."
    )
    return _result(answer + "\nالمصدر: الصفحة 5 من جدول الأونسا.", [berry, strawberry], VARIETIES + "#page=5")


def _codex_answer(query: str, chunks: list[RetrievedChunk], darija: bool) -> dict | None:
    codes = list(dict.fromkeys(" ".join(code.upper().split()) for code in _CODEX_CODES.findall(query)))
    if not 1 <= len(codes) <= 2:
        return None
    facts = []
    durations = []
    lines = []
    for code in codes:
        matches: dict[tuple[str, ...], Fact] = {}
        for chunk in chunks:
            for row in _CODEX_SESSION.split(chunk.content):
                if not re.search(rf"\({re.escape(code)}\)", row, re.I):
                    continue
                date_ranges = _DATE_RANGE.findall(row)
                if len(date_ranges) == 1:
                    values = tuple(value.replace(" ", "") for value in date_ranges[0])
                elif not date_ranges and re.search(rf"\({re.escape(code)}\)\s+TBA\b", row, re.I):
                    values = ("TBA",)
                else:
                    continue
                excerpt = normalize_excerpt(row.split("TBA : To Be Announced")[0])
                if len(excerpt) <= 650:
                    matches.setdefault(values, Fact(chunk, excerpt, values))
        if len(matches) != 1:
            return None
        fact = next(iter(matches.values()))
        facts.append(fact)
        if fact.values == ("TBA",):
            meaning = (
                "فالبرنامج مكتوب TBA، يعني التاريخ غادي يتعلن من بعد. ما نقدرش نحددو البداية ولا نحسبو المدة من هاد الوثيقة."
                if darija
                else "خانة التاريخ تحمل TBA، أي سيُعلن لاحقاً. لذلك لا يحدد هذا البرنامج تاريخ البداية ولا يمكن حساب المدة منه."
            )
            lines.append(f"{code} — {meaning}")
            continue
        try:
            start, end = (datetime.strptime(value, "%d/%m/%Y").date() for value in fact.values)
        except ValueError:
            return None
        if not date(2026, 1, 1) <= start <= end <= date(2026, 12, 31):
            return None
        days = (end - start).days + 1
        durations.append(days)
        including = "مع حساب نهار البداية ونهار النهاية" if darija else "باحتساب يومَي البداية والنهاية"
        lines.append(f"{code} — من {start:%d/%m/%Y} إلى {end:%d/%m/%Y}، المدة {days} أيام ({including}).")
    if len(durations) == 2:
        delta = abs(durations[0] - durations[1])
        lines.append("الفرق هو نهار واحد." if darija and delta == 1 else f"الفرق بين المدتين {delta} يوم.")
    lines.append("المصدر: برنامج اجتماعات Codex لسنة 2026 المنشور لدى الأونسا، الصفحة 1.")
    return _result("\n".join(lines), facts, CODEX + "#page=1")


async def answer_onssa_verified_numbers(tenant: TenantContext, query: str, language: str) -> dict | None:
    """Answer documented calculations without sending amounts or facts to an AI provider."""
    q = normalize_arabic(query)
    if re.search(r"\[(?:CIN|DOSSIER|IBAN|PHONE|EMAIL)_\d+\]", q):
        return None
    years = set(re.findall(r"\b(?:19|20)\d{2}\b", q))
    darija = language == "darija"
    if years == {"2025"} and (
        _CODE.search(q) or (_BIRDS.search(q) and re.search(r"دواجن|دجاج", q))
    ):
        docs = await load_onssa_chunks(tenant, ["tarifs-avicoles"], source_url=TARIFF)
        return _tariff_answer(q, [chunk for _, chunk in docs], darija)
    if re.search(r"\batp\b", q, re.I) and re.search(r"تاهيل|التاهيل", q):
        docs = await load_onssa_chunks(tenant, ["agrements"], source_url=APPROVALS)
        return _atp_answer(q, [chunk for _, chunk in docs], darija)
    if re.search(r"سجل التجاري", q) and re.search(r"\b295\b|البذور|الشتلات", q) and years <= {"2021"}:
        docs = await load_onssa_chunks(tenant, ["decision-semences"], source_url=SEEDS)
        return _seed_answer(q, [chunk for _, chunk in docs], darija)
    if re.search(r"myrtille|العنب البري", q, re.I) and re.search(r"fraisier|توت الارض|فريز", q, re.I):
        if not re.search(r"حماي", q):
            return None
        docs = await load_onssa_chunks(tenant, [], source_url=VARIETIES)
        return _variety_answer([chunk for _, chunk in docs], darija)
    if years == {"2026"} and _CODEX_CODES.search(q):
        docs = await load_onssa_chunks(tenant, [], source_url=CODEX)
        return _codex_answer(q, [chunk for _, chunk in docs], darija)
    return None
