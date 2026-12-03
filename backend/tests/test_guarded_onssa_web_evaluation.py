"""Offline CLI tests: no database, provider or live chatbot access."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

path = Path(__file__).parents[1] / "app/scripts/guarded_onssa_web_evaluation.py"
spec = importlib.util.spec_from_file_location("guarded_onssa_web_evaluation", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


@pytest.fixture
def case_file(tmp_path):
    path = tmp_path / "cases.json"
    path.write_text(json.dumps({"cases": [{"id": "a", "question": "secret fixture question"}]}), encoding="utf-8")
    return path


def test_dry_run_never_calls_network_or_prints_question(case_file, monkeypatch, capsys):
    async def forbidden(*args):
        raise AssertionError("no network")

    monkeypatch.setattr(module, "execute", forbidden)
    monkeypatch.setattr("sys.argv", ["runner", "--cases", str(case_file), "--tenant", "fixture",
                                     "--case-id", "a"])
    assert module.main() == 0
    assert "secret fixture question" not in capsys.readouterr().out


def test_existing_output_refuses_to_run(case_file, tmp_path, monkeypatch):
    target = tmp_path / "output.json"
    target.write_text("keep", encoding="utf-8")

    async def forbidden(*args):
        raise AssertionError("must not run")

    monkeypatch.setattr(module, "execute", forbidden)
    monkeypatch.setattr("sys.argv", ["runner", "--cases", str(case_file), "--tenant", "fixture",
                                     "--case-id", "a", "--execute", "--output", str(target)])
    assert module.main() == 2
    assert target.read_text(encoding="utf-8") == "keep"


def test_explicit_run_saves_output_and_suppresses_sensitive_logs(case_file, tmp_path, monkeypatch, capsys):
    target = tmp_path / "result.json"

    async def fake(cases, slug, condition):
        print("secret provider detail")
        return {"results": [{"response": "private answer"}], "tenant": slug, "condition": condition}

    monkeypatch.setattr(module, "execute", fake)
    monkeypatch.setattr("sys.argv", ["runner", "--cases", str(case_file), "--tenant", "fixture",
                                     "--case-id", "a", "--execute", "--output", str(target)])
    assert module.main() == 0
    captured = capsys.readouterr()
    assert "secret provider detail" not in captured.out + captured.err
    assert "private answer" not in captured.out + captured.err
    assert json.loads(target.read_text(encoding="utf-8"))["results"][0]["response"] == "private answer"


def test_candidate_label_does_not_install_candidate(case_file, tmp_path, monkeypatch):
    target = tmp_path / "candidate.json"

    async def fake(cases, slug, condition):
        return {"condition": condition}

    monkeypatch.setattr(module, "execute", fake)
    monkeypatch.setattr("sys.argv", ["runner", "--cases", str(case_file), "--tenant", "fixture",
                                     "--case-id", "a", "--execute", "--condition", "candidate",
                                     "--output", str(target)])
    assert module.main() == 0
    assert json.loads(target.read_text(encoding="utf-8"))["condition"] == "candidate"


def test_duplicate_cases_rejected(case_file):
    case_file.write_text(json.dumps({"cases": [{"id": "a", "question": "one"},
                                                {"id": "a", "question": "two"}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        module.select_cases(case_file, ["a"])


def test_fingerprint_tracks_settings_without_secret():
    settings = SimpleNamespace(gemini_model="model", gemini_fallback_model="backup",
                               gemini_max_output_tokens=100, gemini_temperature=0.3,
                               gemini_timeout=15, embedding_model="embed", embedding_dimension=768, embedding_batch_size=100,
                               rag_hybrid_search_enabled=True, gemini_api_key="secret fixture key")
    initial = module.runtime_fingerprint(settings)
    settings.gemini_api_key = "different secret"
    assert module.runtime_fingerprint(settings) == initial
    settings.gemini_model = "different-model"
    assert module.runtime_fingerprint(settings) != initial
    settings.gemini_model = "model"
    settings.embedding_batch_size = 42
    assert module.runtime_fingerprint(settings) != initial


def test_source_tree_fingerprint_changes_with_python_code(tmp_path):
    (tmp_path / "first.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "ignored.txt").write_text("ignore", encoding="utf-8")
    first = module.implementation_fingerprint(tmp_path)
    (tmp_path / "ignored.txt").write_text("different", encoding="utf-8")
    assert module.implementation_fingerprint(tmp_path) == first
    (tmp_path / "first.py").write_text("x = 2\n", encoding="utf-8")
    assert module.implementation_fingerprint(tmp_path) != first


def test_empty_source_tree_rejected(tmp_path):
    with pytest.raises(ValueError, match="Empty source tree"):
        module.implementation_fingerprint(tmp_path)
