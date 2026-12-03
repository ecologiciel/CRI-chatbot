"""The parser's actual module can be tested without provider or web dependencies."""

import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "topic_verdict_fixture", Path(__file__).parents[1] / "app/services/guardrails/topic_verdict.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


@pytest.mark.parametrize(("response", "blocked"), [
    ("oui", False),
    ("Oui, ce n'est pas non plus hors sujet.", False),
    ("information non disponible", False),
    ("non", True),
    ("Non, le sujet est différent.", True),
    (" non. ", True),
    ("nonobstant", False),
    ("**non**", True),
    ('"non", hors sujet', True),
    ("« non »", True),
    ("**oui** : réponse non applicable", False),
    ("**non", False),  # Still malformed; retains legacy fail-open policy.
    ("", False),
])
def test_verdict_parser(response, blocked):
    assert module.is_explicitly_off_topic(response) is blocked
