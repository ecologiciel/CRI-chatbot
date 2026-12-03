"""Offline regressions based on public demo responses, no provider access."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

RAG = Path(__file__).parents[1] / "app/services/rag"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, RAG / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_arabic_available_documents_are_not_mistaken_for_institution_wide_claim():
    scope = load("scope_fixture", "claim_scope.py")
    text = "بناءً على الوثائق المتوفرة، لا تحدد الوثائق رسوماً دقيقة لطلبات محددة."
    assert not scope.unscoped_global_absence(text)
    assert scope.unscoped_global_absence("الوثائق المتوفرة تشير إلى أن المؤسسة لا تحدد رسوماً.")


def test_capitalized_destination_translation_is_detected_even_if_in_source(monkeypatch):
    fake = ModuleType("app.schemas.rag")
    fake.RetrievedChunk = object
    monkeypatch.setitem(sys.modules, "app.schemas.rag", fake)
    quality = load("quality_fixture", "language_quality.py")
    chunks = [SimpleNamespace(content="Les exigences du pays de destination.", metadata={"title": "Guide"})]
    answer = "احترام تنظيمات بلد Destination (الوجهة)."
    assert quality.unexpected_arabic_script(answer, "ما مجالات المراقبة؟", chunks)
    assert not quality.unexpected_arabic_script(answer, "ما معنى Destination؟", chunks)
