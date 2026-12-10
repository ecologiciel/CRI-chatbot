"""Extract supported public ONSSA passages without calling an AI provider."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlsplit

from sqlalchemy import or_, select

from app.core.tenant import TenantContext
from app.models.enums import KBDocumentStatus
from app.models.kb import KBChunk, KBDocument
from app.schemas.rag import RetrievedChunk
from app.services.guardrails.pii_masker import get_pii_masker
from app.services.rag.generation import GenerationService
from app.services.rag.numeric_evidence import NUMERIC_QUESTION, normalize_excerpt
from app.services.rag.onssa_language import TRANSLATED_PASSAGES, public_topic
from app.services.rag.retrieval import _complete_provenance, _safe_page_numbers

PREFIX = "Corpus ONSSA · "
_CODE = re.compile(r"\bC-SA-[1-4]\b", re.I)
_STOP = frozenset(
    "avec avoir dans des dont elle est eux fait faire font les leur leurs lui mais même non notre nous onssa par "
    "pas pour que quel quelle quels quelles qui selon son sont sur tous tout une vers vos vous".split()
)


def _fold(text: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c)
    )


def _words(text: str) -> set[str]:
    return {word.rstrip("s") for word in re.findall(r"[a-z]{3,}", _fold(text)) if word not in _STOP}


def _directory_words(text: str) -> set[str]:
    return {
        next(
            (
                stem
                for stem in ("lait", "bovin", "caprin", "ovin", "equid")
                if word.startswith(stem)
            ),
            word,
        )
        for word in _words(text)
    } - {"certificat", "modele", "produit", "maroc", "lien", "document"}


@dataclass(frozen=True)
class Topic:
    terms: tuple[str, ...]
    targets: tuple[tuple[str, str], ...]


# Each rule associates durable user vocabulary with headings in the cited guides.
TOPICS = (
    Topic(
        ("avis.{0,14}annonce", "paiement"),
        (
            ("avis-annonces", "Archives et délais"),
            ("eservices", "Paiement"),
            ("eservices", "Autres services"),
        ),
    ),
    Topic(
        (r"activit\w* regional|actualit\w* regional", r"direction\w* regional|annuaire"),
        (("regions", "Publications régionales"), ("regions", "Annuaire")),
    ),
    Topic(
        ("communiqu|presse", "journalist|media|par date|filtr"),
        (("presse", "Retrouver un communiqué"), ("presse", "Demande de presse")),
    ),
    Topic(
        (r"premi\w*|dossier|piec", "acompte"),
        (("avis-paiement", "Premier dossier d’acompte"), ("avis-paiement", "Lieu de dépôt")),
    ),
    Topic(
        ("paiement electronique|regler.*factur|payer.*factur",),
        (("avis-paiement", "Payer une facture"), ("eservices", "Paiement")),
    ),
    Topic(
        ("snit|identification.*cheptel|tracabilite.*cheptel",),
        (("snit", "Signification du sigle"), ("sante-animale", "Identification et traçabilité")),
    ),
    Topic(("partenariat|cooper", "national|maroc"), (("partenariats", "Au Maroc"),)),
    Topic(
        ("partenariat|cooper", "international|bilateral"), (("partenariats", "À l’international"),)
    ),
    Topic(
        ("bulletin officiel|fait foi|consolid", "reglementation|juridique|texte"),
        (("reglementation", "Portée juridique"),),
    ),
    Topic(
        ("reglementation", "transvers|sectoriel|connexe"),
        (("reglementation", "Trois familles de textes"),),
    ),
    Topic(
        ("avis|recrutement|concours", "archiv|ancien|ouvert|delai"),
        (("avis-annonces", "Archives et délais"),),
    ),
    Topic(
        ("agrement|autorisation", "semence|plant"),
        (
            ("decision-semences", "Pièces du dossier"),
            ("decision-semences", "Conditions d’exercice"),
        ),
    ),
    Topic(
        ("agrement|autorisation", "agroaliment|etablissement|aliment|dossier sanitaire"),
        (("agrements", "Établissements alimentaires"),),
    ),
    Topic(
        ("mission|role|joue", "animaux|vegetaux|sanitaire"),
        (("institution", "Sécurité sanitaire"), ("institution", "Autres attributions")),
    ),
    Topic(
        ("laboratoire", "liste|analys|agre|autorise|reconnu"),
        (("laboratoires", "Réseau"), ("laboratoires", "Vérification")),
    ),
    Topic(("risque", "evalu|phytosanitaire"), (("risques", "Mission"), ("risques", "Veille"))),
    Topic(("codex", "commission|fao|oms|normalisation"), (("normes-sps", "Codex"),)),
)


@dataclass(frozen=True)
class Evidence:
    chunk: RetrievedChunk
    category: str
    heading: str
    excerpt: str
    link: str | None = None


def _passages(category: str, chunk: RetrievedChunk) -> list[Evidence]:
    passages = []
    current: list[str] = []
    for raw in chunk.content.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line in {
            "Pages utiles du site officiel",
            "Documents officiels associés",
            "Menus du site officiel",
        }:
            break
        if line.startswith("Synthèse documentaire • Relevé du") or line.startswith(
            "Répertoire documentaire • Tableau ONSSA"
        ):
            current.clear()
            continue
        if line.startswith("https://"):
            if current:
                directory = category.startswith("certificats-")
                heading = "Répertoire des certificats" if directory else current[0]
                body = normalize_excerpt(" ".join(current if directory else current[1:]))
                if 50 <= len(body) <= 650:
                    link = (
                        line
                        if directory and _valid_host(line) and line.lower().endswith(".pdf")
                        else None
                    )
                    passages.append(Evidence(chunk, category, heading, body, link))
            current = []
        elif " " in line or not any(mark in line for mark in ("/", ".pdf", "%")):
            current.append(line)
    return passages


def _valid_host(url: str | None) -> bool:
    if not url:
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = parsed.hostname or ""
    return parsed.scheme == "https" and (host == "onssa.gov.ma" or host.endswith(".onssa.gov.ma"))


def _select(
    passages: list[Evidence], query: str, topic: Topic | None, codes: list[str]
) -> list[Evidence]:
    if codes:
        selected = []
        for code in codes:
            for item in passages:
                match = next(
                    (m for m in _CODE.finditer(item.excerpt) if m.group().upper() == code), None
                )
                if match:
                    end = item.excerpt.find(". ", match.end())
                    excerpt = item.excerpt[
                        match.start() : end + 1 if end >= 0 else len(item.excerpt)
                    ]
                    selected.append(Evidence(item.chunk, item.category, item.heading, excerpt))
                    break
        return selected if len(selected) == len(codes) else []
    if topic:
        by_heading = {(p.category, _fold(p.heading)): p for p in passages}
        return [
            by_heading[category, _fold(heading)]
            for category, heading in topic.targets
            if (category, _fold(heading)) in by_heading
        ]
    words = _words(query)
    direction = ""
    folded_query = _fold(query)
    if "export" in folded_query and "import" not in folded_query:
        direction = "exportation"
    elif "import" in folded_query and "export" not in folded_query:
        direction = "importation"
    candidates = []
    for item in passages:
        if item.category.startswith("certificats-"):
            if not direction or not _fold(item.excerpt).startswith(direction):
                continue
            matches = _directory_words(query) & _directory_words(item.excerpt)
            if len(matches) >= 2:
                candidates.append((len(matches), -len(item.excerpt), item))
            continue
        intersection = words & _words(item.excerpt + " " + item.heading)
        if len(intersection) >= max(2, min(4, len(words) // 2)):
            candidates.append((len(intersection), -len(item.excerpt), item))
    if not candidates:
        return []
    candidates.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return [candidates[0][2]]


async def load_onssa_chunks(
    tenant: TenantContext, groups: list[str], *, source_url: str | None = None
) -> list[tuple[str, RetrievedChunk]]:
    """Load approved ONSSA passages from the current tenant index."""
    async with tenant.db_session() as session:
        candidates = (
            select(KBDocument, KBChunk)
            .join(KBChunk, KBChunk.document_id == KBDocument.id)
            .where(
                KBDocument.category.startswith(PREFIX),
                KBDocument.language == "fr",
                KBDocument.status == KBDocumentStatus.indexed,
                KBDocument.source_authority
                == "Office National de Sécurité Sanitaire des Produits Alimentaires (ONSSA)",
                KBDocument.validated_at.is_not(None),
                KBDocument.validated_by.is_not(None),
                *_complete_provenance(),
                or_(KBDocument.expires_at.is_(None), KBDocument.expires_at >= date.today()),
                KBChunk.index_version == KBDocument.active_index_version,
                KBChunk.qdrant_point_id.is_not(None),
            )
        )
        if source_url:
            candidates = candidates.where(KBDocument.source_url == source_url)
        if groups:
            candidates = candidates.where(
                KBDocument.category.in_([PREFIX + category for category in groups])
            )
        elif not source_url:
            candidates = candidates.where(
                or_(
                    KBDocument.source_version.startswith("Synthèse documentaire"),
                    KBDocument.source_version.startswith("Répertoire documentaire"),
                )
            )
        rows = (
            await session.execute(candidates.order_by(KBDocument.id, KBChunk.chunk_index))
        ).all()

    chunks = []
    for doc, row in rows:
        if not _valid_host(doc.source_url):
            continue
        category = doc.category.removeprefix(PREFIX)
        chunk = RetrievedChunk(
            row.qdrant_point_id,
            str(doc.id),
            row.content,
            0.0,
            {
                "title": doc.title,
                "source_authority": doc.source_authority,
                "source_reference": doc.source_reference,
                "source_version": doc.source_version,
                "source_url": doc.source_url,
                "published_at": doc.published_at.isoformat() if doc.published_at else None,
                "language": doc.language,
                "page_numbers": _safe_page_numbers((row.metadata_ or {}).get("page_numbers")),
            },
        )
        chunks.append((category, chunk))

    return chunks


async def answer_onssa_public_evidence(
    tenant: TenantContext, query: str, *, fallback: bool = False, language: str = "fr"
) -> dict | None:
    """Return exact excerpts only, with the same delivery check as generated answers."""
    if re.search(r"\[(?:CIN|DOSSIER|IBAN|PHONE|EMAIL)_\d+\]", query):
        return None
    target = public_topic(query) if language in {"ar", "darija"} else None
    if (language != "fr" and target is None) or (
        language == "fr" and re.search(r"[\u0600-\u06ff]", query)
    ):
        return None
    text = _fold(query)
    years = set(re.findall(r"\b(?:19|20)\d{2}\b", text))
    codes = list(dict.fromkeys(m.group().upper() for m in _CODE.finditer(text)))
    if codes and (
        years - {"2025"} or re.search(r"calcul|difference|ecart|total|pourcentage", text)
    ):
        codes = []
    topic = next((t for t in TOPICS if all(re.search(term, text) for term in t.terms)), None)
    if (
        topic
        and years
        and not all(
            category == "decision-semences" and years == {"2021"} for category, _ in topic.targets
        )
    ):
        topic = None
    if (
        topic
        and NUMERIC_QUESTION.search(query)
        and not (topic.targets[0][0] == "decision-semences" and "registre" in text)
    ):
        topic = None
    directories_only = any(word in text for word in ("certificat", "modele")) and any(
        word in text for word in ("export", "import")
    )
    if target:
        codes = []
        topic = Topic((), (target,))
    if not codes and not topic and not (fallback or directories_only):
        return None
    if not codes and not topic and (NUMERIC_QUESTION.search(query) or years):
        return None
    groups = (
        ["tarifs-avicoles"]
        if codes
        else [category for category, _ in topic.targets]
        if topic
        else []
    )

    passages = [
        item
        for category, chunk in await load_onssa_chunks(tenant, groups)
        if groups or not directories_only or category.startswith("certificats-")
        for item in _passages(category, chunk)
    ]
    selected = _select(passages, query, topic, codes)
    if not selected:
        return None
    localized_answer = None
    if target:
        original, arabic, darija = TRANSLATED_PASSAGES[target]
        if selected[0].excerpt != original:
            return None
        localized_answer = f"{darija if language == 'darija' else arabic} [1]"
    chunks = list({item.chunk.chunk_id: item.chunk for item in selected}.values())
    sources = GenerationService._build_sources(chunks)
    for source in sources:
        source["verified_public_tariff"] = bool(codes) and all(
            item.category == "tarifs-avicoles" for item in selected
        )
        source["passages"] = [
            {
                "number": i,
                "point_id": item.chunk.chunk_id,
                "excerpt": item.excerpt,
                "page_numbers": item.chunk.metadata["page_numbers"],
            }
            for i, item in enumerate(selected, 1)
            if item.chunk.document_id == source["document_id"]
        ]
    paragraphs = []
    for i, item in enumerate(selected, 1):
        title = (
            item.chunk.metadata["title"]
            .removeprefix("ONSSA — ")
            .removesuffix(" (synthèse documentaire)")
        )
        heading = f"{title}\n" if len(sources) > 1 else f"{item.heading}\n" if item.heading else ""
        link = (
            f"\nDocument référencé dans le répertoire des certificats : {item.link}"
            if item.link
            else ""
        )
        excerpt = (
            get_pii_masker()
            .mask(
                item.excerpt,
                preserve_public_amounts=bool(codes) and item.category == "tarifs-avicoles",
            )
            .masked_text
        )
        paragraphs.append(f"{heading}{excerpt} [{i}]{link}")
    return {
        "response": localized_answer or "\n\n".join(paragraphs),
        "language": "ar" if localized_answer else "fr",
        "intent": "onssa_public_evidence",
        "chunk_ids": [chunk.chunk_id for chunk in chunks],
        "sources": sources,
    }
