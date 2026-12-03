"""Narrow checks for observed script corruption in Arabic generated answers.

This is not an Arabic grammar, factuality or translation validator.
"""

from __future__ import annotations

import re

from app.schemas.rag import RetrievedChunk

_DEVANAGARI = re.compile(r"[\u0900-\u097f]")
_MIXED_PREFIX = re.compile(r"[\u0621-\u065f\u0670][a-zà-öø-ÿ]{4,}")
_MIXED_SUFFIX = re.compile(r"(?<![A-Za-z])[a-z]{3,}[\u0621-\u065f\u0670]")
_LOWER_LATIN = re.compile(r"(?<![A-Za-zÀ-ÖØ-öø-ÿ])([a-zà-öø-ÿ]{4,})(?![A-Za-zÀ-ÖØ-öø-ÿ])")
_LATIN_BEFORE_ARABIC = re.compile(
    r"(?<![A-Za-zÀ-ÖØ-öø-ÿ])([a-zà-öø-ÿ]{4,})\s*\(\s*[\u0600-\u06ff]"
)
# Common translated procedure words are not proper names merely because a
# model capitalized them or because they appeared in a French source.
_CAPITAL_PROCEDURE_TRANSLATION = re.compile(
    r'(?<![A-Za-zÀ-ÖØ-öø-ÿ])(Importation|Exportation|Certification|Contrôle|Controle|Tarif|Entry|Destination)'
    r'["«»\s]*\(\s*[\u0600-\u06ff]'
)
_FRENCH_ELISION = re.compile(r"(?<![A-Za-zÀ-ÖØ-öø-ÿ])(?:d|l)['’][a-zà-öø-ÿ]{3,}")
_CAPITAL_LATIN = re.compile(r"(?<![A-Za-z])([A-Z][a-z]{3,})(?![A-Za-z])")
_URL = re.compile(r"https?://\S+", re.IGNORECASE)


def unexpected_arabic_script(answer: str, query: str, chunks: list[RetrievedChunk]) -> bool:
    """Identify some unwanted mixing while allowing names and original-script quotations.

    Devanagari is allowed when it appears in the query or retrieved evidence.
    Uppercase acronyms, URLs and terms in the question or document titles are
    not treated as stray lowercase words. Capitalized Latin names are allowed
    when present in the query or source text.
    """
    titles = [c.metadata.get("title") for c in chunks]
    evidence = "\n".join([query, *(c.content for c in chunks),
                          *(title for title in titles if isinstance(title, str))])
    if _DEVANAGARI.search(answer) and not _DEVANAGARI.search(evidence):
        return True
    if _MIXED_SUFFIX.search(answer) and not _MIXED_SUFFIX.search(query):
        return True
    if any(token.casefold() not in query.casefold()
           for token in _MIXED_PREFIX.findall(_URL.sub("", answer))):
        return True
    if any(token.casefold() not in query.casefold()
           for token in _FRENCH_ELISION.findall(_URL.sub("", answer))):
        return True
    if any(word.casefold() not in evidence.casefold()
           for word in _CAPITAL_LATIN.findall(_URL.sub("", answer))):
        return True
    query_terms = set(_LOWER_LATIN.findall(query.lower()))
    if any(word.casefold() not in query.casefold()
           for word in _CAPITAL_PROCEDURE_TRANSLATION.findall(_URL.sub("", answer))):
        return True
    if any(word not in query_terms for word in _LATIN_BEFORE_ARABIC.findall(answer)):
        return True
    allowed = set(query_terms)
    for title in titles:
        if isinstance(title, str):
            allowed.update(_LOWER_LATIN.findall(title.lower()))
    stray = [word for word in _LOWER_LATIN.findall(_URL.sub("", answer)) if word not in allowed]
    return len(stray) >= 2
