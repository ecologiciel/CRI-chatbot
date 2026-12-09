"""Verify extracted numbers against published passages and do arithmetic locally."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.schemas.rag import RetrievedChunk
from app.services.rag.retrieval import _safe_page_numbers

NUMERIC_QUESTION = re.compile(
    r"\b(?:combien|nombre\s+d[eu’']|quantit[ée]\w*|tonnages?|taux|pourcentages?|"
    r"calcul(?:e[rz]?)?|arrondi\w*|[ée]cart|diff[ée]rence|"
    r"somme|quel(?:le)?s?\s+(?:part|d[ée]lais?|dur[ée]e|volume|prix|tarif|montant|total))\b",
    re.IGNORECASE,
)
_VALUE = re.compile(r"[+-]?(?:[0-9]{1,3}(?: [0-9]{3})+|[0-9]{1,16})(?:[,.][0-9]{1,12})?")
_UNIT = re.compile(r"[^\W\d_][^\d\n\r\[\]<>]{0,89}|%", re.UNICODE)
_EXCERPT_BOUNDARY = re.compile(r"[.!?](?=\s)|[;•➢✓]")

NUMERIC_INSTRUCTION = """
Pour cette question chiffrée, renvoie uniquement un objet JSON.
Si le chiffre demandé, son unité, sa période ou un opérande manque, renvoie {"operation":"missing","operands":[]}.
N'utilise que les passages numérotés. L'historique peut préciser la demande, il ne constitue pas une source.
Ne substitue jamais une unité à une autre (par exemple tonnes et lots).
Sinon, renvoie {"operation":"read","operands":[{"passage":1,"excerpt":"copie exacte du passage justificatif",
"value":"nombre tel qu'écrit","unit":"unité exacte avec le nom de la quantité"}]}.
Chaque extrait doit contenir le nombre et, immédiatement après celui-ci, son unité telle qu'imprimée
(« de » peut les relier). Recopie chaque donnée de la source sans conversion ni arrondi.
Pour un calcul, choisis sum, subtract, difference ou percent à la place de read.
Pour subtract et percent, mets le premier opérande puis celui à soustraire ou le dénominateur.
Pour difference, l'écart est absolu. Fournis les mêmes unités pour tous les opérandes d'un calcul.
Pour une question à plusieurs chiffres, chaque opérande doit répondre à une partie de la question.
L'application effectue le calcul et le formatage.
""".strip()


def normalize_excerpt(text: str) -> str:
    return " ".join(text.split())


def _contextual_excerpt(content: str, start: int, end: int) -> str:
    """Include the clause or bullet describing the measure, even for a short quote."""
    left = max((mark.end() for mark in _EXCERPT_BOUNDARY.finditer(content, 0, start)), default=0)
    right_mark = _EXCERPT_BOUNDARY.search(content, end - 1)
    right = right_mark.end() if right_mark else len(content)
    if right - left <= 650:
        return content[left:right].strip()
    margin = (650 - (end - start)) // 2
    return content[max(left, start - margin) : min(right, end + margin)].strip()


class _Operand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    passage: int = Field(ge=1, le=20)
    excerpt: str = Field(min_length=1, max_length=650)
    value: str = Field(min_length=1, max_length=33)
    unit: str = Field(min_length=1, max_length=90)


class _Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation: Literal["missing", "read", "sum", "subtract", "difference", "percent"]
    operands: list[_Operand] = Field(max_length=6)

    @model_validator(mode="after")
    def check_arity(self) -> _Plan:
        count = len(self.operands)
        allowed = {
            "missing": count == 0,
            "read": count >= 1,
            "sum": count >= 2,
            "subtract": count == 2,
            "difference": count == 2,
            "percent": count == 2,
        }
        if not allowed[self.operation]:
            raise ValueError("Invalid operand count")
        return self


@dataclass(frozen=True)
class NumericAnswer:
    text: str
    chunks: list[RetrievedChunk]
    passages: dict[str, list[dict]]


def format_rounded(value: Fraction, precision: int) -> str:
    """Round half away from zero using integers, including exact halfway cases."""
    scale = 10**precision
    integer, remainder = divmod(abs(value.numerator) * scale, value.denominator)
    integer += remainder * 2 >= value.denominator
    whole, decimals = divmod(integer, scale)
    sign = "-" if value < 0 and integer else ""
    spaced_whole = f"{whole:,}".replace(",", " ")
    return f"{sign}{spaced_whole},{decimals:0{precision}d}" if precision else sign + spaced_whole


def _precision(question: str) -> int | None:
    words = {"zéro": 0, "une": 1, "deux": 2, "trois": 3, "quatre": 4, "cinq": 5, "six": 6}
    match = re.search(
        r"(\d{1,3}|zéro|une|deux|trois|quatre|cinq|six)\s+décimales?\b", question, re.I
    )
    if not match:
        return None
    raw = match.group(1).lower()
    return int(raw) if raw.isdecimal() else words[raw]


def validate_numeric_answer(
    output: str, query: str, chunks: list[RetrievedChunk]
) -> NumericAnswer | None:
    output = output.strip()
    if output.startswith("```json\n") and output.endswith("\n```"):
        output = output[8:-4]
    try:
        plan = _Plan.model_validate_json(output)
    except ValidationError:
        return None
    if plan.operation == "missing":
        return None
    precision = _precision(query)
    if precision is not None and precision > 12:
        return None
    if re.search(r"\b(?:[ée]cart|diff[ée]rence)\b", query, re.I) and plan.operation != "difference":
        return None
    if re.search(r"\b(?:somme|additionne[rz]?)\b", query, re.I) and plan.operation != "sum":
        return None
    asks_for_rate = bool(re.search(r"\b(?:pourcentage|proportion|taux)\b", query, re.I))
    if asks_for_rate and plan.operation not in {"read", "percent"}:
        return None
    # A count requested for an explicit entity must use that entity as its unit.
    count = re.search(r"\b(?:combien|nombre)\s+(?:de\s+|d['’])([a-zà-ÿ]+)", query, re.I)
    asked_unit = count.group(1).lower().rstrip("s") if count else None
    years = set(re.findall(r"\b(?:19|20)[0-9]{2}\b", query))
    values: list[Fraction] = []
    units: list[str] = []
    expressions: list[str] = []
    used: dict[str, RetrievedChunk] = {}
    passages: dict[str, list[dict]] = {}
    seen: set[tuple[str, str, str]] = set()
    for number, item in enumerate(plan.operands, start=1):
        if item.passage > len(chunks):
            return None
        chunk = chunks[item.passage - 1]
        excerpt, value, unit = map(normalize_excerpt, (item.excerpt, item.value, item.unit))
        content = normalize_excerpt(chunk.content)
        start = content.find(excerpt)
        source_years = set(
            re.findall(r"\b(?:19|20)[0-9]{2}\b", f"{chunk.metadata.get('title', '')}\n{content}")
        )
        if (
            not _VALUE.fullmatch(value)
            or not _UNIT.fullmatch(unit)
            or (
                asked_unit not in {None, "temp"}
                and not re.match(rf"^{re.escape(asked_unit)}s?\b", unit, re.I)
            )
            or (asks_for_rate and plan.operation == "read" and unit != "%")
            or (years and not years & source_years)
            or start < 0
        ):
            return None
        measures = re.finditer(
            rf"(?<![0-9,.+\-])({_VALUE.pattern}) *(?:de )?{re.escape(unit)}(?!\w)", content
        )
        if not any(
            match.group(1) == value
            and start <= match.start()
            and match.end() <= start + len(excerpt)
            for match in measures
        ):
            return None
        evidence = (excerpt, value, unit)
        if evidence in seen:
            return None
        seen.add(evidence)
        try:
            values.append(Fraction(Decimal(value.replace(" ", "").replace(",", "."))))
        except InvalidOperation:
            return None
        units.append(unit)
        shown_value = (
            format_rounded(values[-1], precision)
            if plan.operation == "read" and precision is not None
            else value
        )
        expressions.append(f"{shown_value} {unit} [{number}]")
        used[chunk.chunk_id] = chunk
        passages.setdefault(chunk.document_id, []).append(
            {
                "number": number,
                "point_id": chunk.chunk_id,
                "excerpt": _contextual_excerpt(content, start, start + len(excerpt)),
                "page_numbers": _safe_page_numbers(chunk.metadata.get("page_numbers")),
            }
        )

    if plan.operation == "read":
        text = "\n".join(expressions) + "."
    else:
        if len({unit.casefold() for unit in units}) != 1:
            return None
        if precision is None:
            precision = (
                2
                if plan.operation == "percent"
                else max(
                    len(re.split(r"[,.]", item.value)[-1]) if re.search(r"[,.]", item.value) else 0
                    for item in plan.operands
                )
            )
        if plan.operation == "percent":
            if not values[1]:
                return None
            result = format_rounded(100 * values[0] / values[1], precision)
            text = f"{expressions[0]} ÷ {expressions[1]} × 100 = {result} %."
        elif plan.operation == "sum":
            result = format_rounded(sum(values, Fraction()), precision)
            text = f"{' + '.join(expressions)} = {result} {units[0]}."
        else:
            delta = values[0] - values[1]
            operands = f"{expressions[0]} − {expressions[1]}"
            if plan.operation == "difference":
                delta = abs(delta)
                operands = f"|{operands}|"
            result = format_rounded(delta, precision)
            text = f"{operands} = {result} {units[0]}."
    return NumericAnswer(text, list(used.values()), passages)
