"""A failed LLM call must fail the job, never be cached as "no triples"."""

import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import codex_to_rdf, cursor_to_rdf, jsonl_to_rdf, pi_to_rdf
from pipeline.triple_extraction import MAX_RETRIES, ExtractionError, extract_triples_gemini

FIXTURES = Path(__file__).parent / "fixtures"
TEXT = "FastAPI uses Pydantic for data validation and serialization of request bodies."


class FailingModel:
    def __init__(self):
        self.calls = 0

    def invoke(self, prompt, config=None):
        self.calls += 1
        raise RuntimeError("404 model not found")


class EmptyAnswerModel:
    def invoke(self, prompt, config=None):
        return SimpleNamespace(text="[]")


def test_api_error_on_every_attempt_raises():
    model = FailingModel()

    with pytest.raises(ExtractionError, match="404 model not found"):
        extract_triples_gemini(model, TEXT)

    assert model.calls == 1 + MAX_RETRIES


def test_answer_with_no_triples_is_not_an_error():
    assert extract_triples_gemini(EmptyAnswerModel(), TEXT) == []


def session_path(parser, tmp_path: Path) -> str:
    if parser is cursor_to_rdf:
        target = tmp_path / "cur-sess-001" / "cur-sess-001.jsonl"
        target.parent.mkdir()
        shutil.copy(FIXTURES / "cursor_session.jsonl", target)
        return str(target)
    return str(FIXTURES / {
        jsonl_to_rdf: "sample_session.jsonl",
        pi_to_rdf: "pi_session.jsonl",
        codex_to_rdf: "codex_session.jsonl",
    }[parser])


@pytest.mark.parametrize(
    "parser",
    [jsonl_to_rdf, pi_to_rdf, codex_to_rdf, cursor_to_rdf],
    ids=["claude", "pi", "codex", "cursor"],
)
def test_parser_fails_without_caching_when_extraction_fails(parser, tmp_path, monkeypatch):
    cached: list[str] = []

    def failing_extract(model, text, trace_metadata=None):
        raise ExtractionError("LLM call failed")

    monkeypatch.setattr(parser, "extract_triples_gemini", failing_extract)
    monkeypatch.setattr(parser, "get_cached_triples", lambda message_id: None)
    monkeypatch.setattr(parser, "cache_triples", lambda message_id, triples, text: cached.append(message_id))
    monkeypatch.setattr(parser.time, "sleep", lambda seconds: None)

    with pytest.raises(ExtractionError):
        parser.build_graph(session_path(parser, tmp_path), model=object())

    assert cached == []
