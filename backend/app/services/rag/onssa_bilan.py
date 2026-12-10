"""Answer supported questions about the published ONSSA control report for 2018."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from fractions import Fraction

from sqlalchemy import or_, select

from app.core.tenant import TenantContext
from app.models.enums import KBDocumentStatus
from app.models.kb import KBChunk, KBDocument
from app.schemas.rag import RetrievedChunk
from app.services.rag.generation import GenerationService
from app.services.rag.numeric_evidence import format_rounded, normalize_excerpt
from app.services.rag.onssa_language import localized_report_answer, report_question
from app.services.rag.retrieval import _complete_provenance, _safe_page_numbers

# SHA-256 of the indexed text of the official communiqué n° 03/2019.
# Pin the reviewed edition, particularly for statements about missing data.
REPORT_TEXT_HASH = "52a141c9584c4cd0a97eb866c7f8a84937a9f3884cfc077c3c60acff096e3501"
NUMBER = r"([0-9]+(?: [0-9]{3})*)"
PASSAGES = {
    "total": rf"Les contrôles des produits alimentaires .*?{NUMBER} de tonnes de divers produits",
    "local": rf"au contrôle de {NUMBER} tonnes de produits alimentaires",
    "imports": rf"A l’importation\s*:\s*➢\s*{NUMBER} de tonnes de produits alimentaires ont été contrôlées\.",
    "exports": rf"A l’exportation\s*:\s*➢\s*{NUMBER} tonnes de produits alimentaires ont été contrôlées",
    "rejected": rf"{NUMBER} tonnes de produits ont été refoulées pour non-conformité aux normes réglementaires en vigueur\.",
    "destroyed": rf"à la saisie et à la destruction de {NUMBER} tonnes de produits alimentaires impropres à la consommation",
    "visits": rf"Les inspecteurs de l’ONSSA ont réalisé {NUMBER} visites de contrôle sur le terrain dont {NUMBER} en commissions provinciales et préfectorales\.",
    "approvals": (
        rf"Délivré au cours de cet année {NUMBER} agréments et autorisations sanitaires aux établissements et entreprises alimentaires, "
        rf"ce qui porte le nombre total à {NUMBER} agréments et autorisations sanitaires délivrés, depuis le lancement de cette opération"
    ),
}

REQUIRED = {
    "total": ("local", "imports", "exports", "total"),
    "import_share": ("imports", "total"),
    "rejection_share": ("rejected", "imports"),
    "difference": ("rejected", "destroyed"),
    "visits": ("visits",),
    "approvals": ("approvals",),
    "lots": ("rejected",),
}

# Keep routing scoped to the requested unit, subject and operation.
ROUND_DIGITS = {
    "zero": 0,
    "une": 1,
    "un": 1,
    "deux": 2,
    "trois": 3,
    "quatre": 4,
    "cinq": 5,
    "six": 6,
}


@dataclass(frozen=True)
class Passage:
    values: tuple[int, ...]
    excerpt: str
    chunk: RetrievedChunk


def _question(query: str) -> tuple[str, int | None] | None:
    query = "".join(
        char
        for char in unicodedata.normalize("NFKD", query.casefold())
        if not unicodedata.combining(char)
    )
    years = set(re.findall(r"\b(?:19|20)[0-9]{2}\b", query))
    years -= {"2019"} if re.search(r"\b03/2019\b", query) else set()
    if years - {"2018"}:
        return None

    imports = "importation" in query or bool(re.search(r"\bimports?\b", query))
    rejected = "refoul" in query or "rejet" in query
    share = bool(re.search(r"\b(part|proportion|taux|pourcentage)\b", query)) or "%" in query
    amount = bool(re.search(r"\b(tonnes?|tonnages?|volumes?|quantite|poids)\b", query))
    if imports and rejected and re.search(r"\b(?:combien|nombre|total)\s+(?:de\s+)?lots?\b", query):
        return "lots", None
    if (
        share
        and imports
        and rejected
        and not re.search(r"\b(lots?|certificats?|dossiers?)\b", query)
    ):
        return "rejection_share", _precision(query, 3)
    if share and imports and amount and "total" in query and "controle" in query:
        return "import_share", _precision(query, 2)
    if (
        imports
        and rejected
        and amount
        and ("saisi" in query or "detruit" in query)
        and re.search(r"\b(ecart|difference|combien de plus|combien de moins)\b", query)
    ):
        return "difference", None
    if (
        amount
        and not share
        and imports
        and "exportation" in query
        and ("local" in query or "somme" in query)
    ):
        return "total", None
    if (
        "visite" in query
        and "commission" in query
        and re.search(r"\b(hors|en dehors|sans)\b", query)
    ):
        return "visits", None
    if (
        "agrement" in query
        and "autorisation" in query
        and re.search(r"\b(cumul\w*|total|lancement)\b", query)
    ):
        return "approvals", None
    return None


def _precision(query: str, default: int) -> int:
    match = re.search(r"\b(\d{1,3}|zero|un|une|deux|trois|quatre|cinq|six)\s+decimales?\b", query)
    if match is None:
        return default
    value = match.group(1)
    return int(value) if value.isdigit() else ROUND_DIGITS[value]


def _extract(chunks: list[RetrievedChunk], keys: tuple[str, ...]) -> dict[str, Passage]:
    passages: dict[str, Passage] = {}
    for key in keys:
        matches: dict[tuple[int, ...], Passage] = {}
        for chunk in chunks:
            for match in re.finditer(PASSAGES[key], normalize_excerpt(chunk.content)):
                values = tuple(int(group.replace(" ", "")) for group in match.groups())
                matches.setdefault(values, Passage(values, match.group(0), chunk))
        if len(matches) == 1:
            passages[key] = next(iter(matches.values()))
    return passages


def _matches_reviewed_text(chunks: list[KBChunk]) -> bool:
    text = ""
    for chunk in chunks:
        position = (chunk.metadata_ or {}).get("start_char")
        if type(position) is not int or not 0 <= position <= len(text):
            return False
        overlap = len(text) - position
        if overlap >= len(chunk.content) or text[position:] != chunk.content[:overlap]:
            return False
        text += chunk.content[overlap:]
    return hashlib.sha256(text.encode()).hexdigest() == REPORT_TEXT_HASH


def _format_answer(
    kind: str, precision: int | None, passages: dict[str, Passage], language: str = "fr"
) -> str:
    def value(key: str, index: int = 0) -> int:
        return passages[key].values[index]

    def cited(key: str, index: int = 0) -> str:
        return f"{_integer(value(key, index))} [{REQUIRED[kind].index(key) + 1}]"

    match kind:
        case "total":
            total = sum(value(key) for key in ("local", "imports", "exports"))
            agreement = "correspond au" if total == value("total") else "diffère du"
            return (
                f"En 2018, l’ONSSA a contrôlé {cited('local')} tonnes sur le marché local, "
                f"{cited('imports')} tonnes à l’importation et {cited('exports')} tonnes à l’exportation.\n"
                f"La somme de ces trois tonnages est de {_integer(total)} tonnes [1–3] et "
                f"{agreement} total annoncé de {cited('total')} tonnes."
            )
        case "import_share" | "rejection_share":
            assert precision is not None
            keys = REQUIRED[kind]
            numerator, denominator = map(value, keys)
            result = format_rounded(Fraction(numerator * 100, denominator), precision)
            label = (
                "Part des importations dans le tonnage total contrôlé"
                if kind == "import_share"
                else "Part du tonnage contrôlé à l’importation qui a été refoulée"
            )
            formula = f"{cited(keys[0])} ÷ {cited(keys[1])} × 100 = {result} %"
            if language != "fr":
                return localized_report_answer(kind, language, result, formula)
            return f"{label} en 2018\n{formula}."
        case "difference":
            delta = value("rejected") - value("destroyed")
            comparator = {1: " de plus à l’importation", -1: " de moins à l’importation"}.get(
                (delta > 0) - (delta < 0), ""
            )
            return (
                f"En 2018, {cited('rejected')} tonnes ont été refoulées à l’importation et "
                f"{cited('destroyed')} tonnes ont été saisies et détruites sur le marché local.\n"
                f"L’écart est de {_integer(abs(delta))} tonnes{comparator} [1–2]."
            )
        case "visits":
            outside = _integer(value("visits") - value("visits", 1))
            return (
                f"En 2018, {outside} visites ont eu lieu hors commissions provinciales et préfectorales [1].\n"
                f"Calcul effectué en soustrayant les {cited('visits', 1)} visites en commission "
                f"des {cited('visits')} visites sur le marché local."
            )
        case "approvals":
            return (
                f"En 2018, {cited('approvals')} agréments et autorisations sanitaires ont été délivrés. "
                f"Le cumul depuis le lancement de l’opération atteignait {cited('approvals', 1)}."
            )
        case "lots":
            if language != "fr":
                return localized_report_answer(kind, language, cited("rejected"))
            return (
                "Le bilan 2018 ne donne pas le nombre de lots refoulés à l’importation. "
                f"Il indique que {cited('rejected')} tonnes ont été refoulées. "
                "Le nombre de lots ne peut pas être déduit de ce seul tonnage."
            )
    raise ValueError("Unexpected ONSSA report question")


def _integer(value: int) -> str:
    return f"{value:,}".replace(",", " ")


async def answer_onssa_bilan(
    tenant: TenantContext, query: str, *, language: str = "fr"
) -> dict | None:
    question = _question(query) if language == "fr" else report_question(query)
    result_language = "fr" if language == "fr" else "ar"

    def unavailable(french: str) -> dict:
        return {
            "response": {
                "ar": "لا أستطيع التحقق من هذه المعلومة في حصيلة 2018 المتاحة.",
                "darija": "ما قدرتش نتأكّد من هاد المعلومة فالحصيلة المتاحة ديال 2018.",
            }.get(language, french),
            "language": result_language,
        }
    if question is None:
        return None
    kind, precision = question
    if precision is not None and precision > 12:
        return {
            "response": {
                "ar": "يمكن تقريب نتيجة هذا الحساب إلى ما بين 0 و12 منزلة عشرية.",
                "darija": "نقدر ندوّر نتيجة هاد الحساب من 0 حتى لـ12 رقم من بعد الفاصلة.",
            }.get(language, "Ce calcul est disponible avec un arrondi de 0 à 12 décimales."),
            "language": result_language,
        }

    async with tenant.db_session() as session:
        rows = (
            await session.execute(
                select(KBDocument, KBChunk)
                .join(KBChunk, KBChunk.document_id == KBDocument.id)
                .where(
                    KBDocument.content_hash == REPORT_TEXT_HASH,
                    KBDocument.validated_at.is_not(None),
                    KBDocument.validated_by.is_not(None),
                    *_complete_provenance(),
                    KBDocument.status.not_in(
                        [
                            KBDocumentStatus.pending_validation,
                            KBDocumentStatus.rejected,
                            KBDocumentStatus.expired,
                        ]
                    ),
                    or_(KBDocument.expires_at.is_(None), KBDocument.expires_at >= date.today()),
                    KBChunk.index_version == KBDocument.active_index_version,
                    KBChunk.qdrant_point_id.is_not(None),
                )
                .order_by(KBDocument.id, KBChunk.chunk_index)
            )
        ).all()
    if not rows:
        return unavailable("Je ne dispose pas du bilan 2018 validé pour vérifier cette donnée.")

    document = rows[0][0]
    report_chunks = [chunk for doc, chunk in rows if doc.id == document.id]
    if not _matches_reviewed_text(report_chunks):
        return unavailable("Je ne peux pas vérifier l’intégralité du bilan 2018.")
    chunks = [
        RetrievedChunk(
            chunk_id=chunk.qdrant_point_id,
            document_id=str(document.id),
            content=chunk.content,
            score=0.0,
            metadata={
                "title": document.title,
                "source_authority": document.source_authority,
                "source_reference": document.source_reference,
                "source_version": document.source_version,
                "source_url": document.source_url,
                "published_at": document.published_at.isoformat()
                if document.published_at
                else None,
                "language": document.language,
                "page_numbers": _safe_page_numbers((chunk.metadata_ or {}).get("page_numbers")),
            },
        )
        for chunk in report_chunks
    ]
    passages = _extract(chunks, REQUIRED[kind])
    if len(passages) != len(REQUIRED[kind]) or (
        precision is not None and not passages[REQUIRED[kind][1]].values[0]
    ):
        return unavailable("Je ne peux pas vérifier la donnée demandée dans le bilan 2018.")

    cited_chunks = list({p.chunk.chunk_id: p.chunk for p in passages.values()}.values())
    sources = GenerationService._build_sources(cited_chunks)
    sources[0]["passages"] = [
        {
            "number": number,
            "point_id": passage.chunk.chunk_id,
            "excerpt": passage.excerpt,
            "page_numbers": passage.chunk.metadata["page_numbers"],
        }
        for number, passage in enumerate(passages.values(), start=1)
    ]
    response = _format_answer(kind, precision, passages, language)
    return {
        "response": response,
        "language": result_language,
        "intent": "onssa_bilan",
        "chunk_ids": [chunk.chunk_id for chunk in cited_chunks],
        "sources": sources,
    }
