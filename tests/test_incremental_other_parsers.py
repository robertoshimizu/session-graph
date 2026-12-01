"""pi, Codex and Cursor parsers must skip messages already stored in the triplestore."""

import shutil
from pathlib import Path

import pytest
from rdflib import RDF

from pipeline import codex_to_rdf, cursor_to_rdf, pi_to_rdf
from pipeline.common import DATA, DEVKG

FIXTURES = Path(__file__).parent / "fixtures"
CURSOR_SESSION = "cur-sess-001"


def fixture_path(parser, tmp_path: Path) -> str:
    """Path to the platform's fixture; Cursor takes its session ID from the directory name."""
    if parser is cursor_to_rdf:
        target = tmp_path / CURSOR_SESSION / f"{CURSOR_SESSION}.jsonl"
        target.parent.mkdir()
        shutil.copy(FIXTURES / "cursor_session.jsonl", target)
        return str(target)
    name = "pi_session.jsonl" if parser is pi_to_rdf else "codex_session.jsonl"
    return str(FIXTURES / name)


def message_ids(graph) -> set[str]:
    prefix = str(DATA) + "message/"
    nodes = set(graph.subjects(RDF.type, DEVKG.UserMessage))
    nodes |= set(graph.subjects(RDF.type, DEVKG.AssistantMessage))
    return {str(node)[len(prefix):] for node in nodes}


def fake_extraction(monkeypatch, parser) -> list[str]:
    """Replace the LLM and the cache in `parser`; return the message IDs sent to the LLM."""
    sent: list[str] = []

    def fake_extract(model, text, trace_metadata=None):
        sent.append(trace_metadata["message_id"])
        return [{"subject": "fastapi", "predicate": "uses", "object": "pydantic"}]

    monkeypatch.setattr(parser, "extract_triples_gemini", fake_extract)
    monkeypatch.setattr(parser, "get_cached_triples", lambda message_id: None)
    monkeypatch.setattr(parser, "cache_triples", lambda message_id, triples, text: None)
    monkeypatch.setattr(parser.time, "sleep", lambda seconds: None)
    return sent


PARSERS = [pi_to_rdf, codex_to_rdf, cursor_to_rdf]


@pytest.mark.parametrize("parser", PARSERS, ids=["pi", "codex", "cursor"])
def test_list_message_ids_matches_the_ids_build_graph_assigns(parser, tmp_path):
    path = fixture_path(parser, tmp_path)

    ids = parser.list_message_ids(path)

    assert len(ids) == 5
    assert set(ids) == message_ids(parser.build_graph(path, skip_extraction=True))


@pytest.mark.parametrize("parser", PARSERS, ids=["pi", "codex", "cursor"])
def test_known_messages_get_no_node(parser, tmp_path):
    path = fixture_path(parser, tmp_path)
    ids = parser.list_message_ids(path)

    graph = parser.build_graph(path, skip_extraction=True, known_message_ids=set(ids[:2]))

    assert message_ids(graph) == set(ids[2:])
    for known in ids[:2]:
        assert list(graph.predicate_objects(DATA[f"message/{known}"])) == []


@pytest.mark.parametrize("parser", PARSERS, ids=["pi", "codex", "cursor"])
def test_known_assistant_messages_are_never_sent_to_the_llm(parser, tmp_path, monkeypatch):
    path = fixture_path(parser, tmp_path)
    ids = parser.list_message_ids(path)
    sent = fake_extraction(monkeypatch, parser)

    graph = parser.build_graph(path, model=object(), known_message_ids=set(ids[:4]))

    assert sent == [ids[4]]
    assert set(graph.objects(None, DEVKG.extractedFrom)) == {DATA[f"message/{ids[4]}"]}


@pytest.mark.parametrize("parser", PARSERS, ids=["pi", "codex", "cursor"])
def test_all_messages_known_adds_nothing(parser, tmp_path, monkeypatch):
    path = fixture_path(parser, tmp_path)
    sent = fake_extraction(monkeypatch, parser)

    graph = parser.build_graph(path, model=object(), known_message_ids=set(parser.list_message_ids(path)))

    assert message_ids(graph) == set()
    assert sent == []


@pytest.mark.parametrize("parser", [pi_to_rdf, cursor_to_rdf], ids=["pi", "cursor"])
def test_new_message_keeps_parent_link_to_known_message(parser, tmp_path):
    path = fixture_path(parser, tmp_path)
    ids = parser.list_message_ids(path)

    graph = parser.build_graph(path, skip_extraction=True, known_message_ids=set(ids[:2]))

    first_new, last_known = DATA[f"message/{ids[2]}"], DATA[f"message/{ids[1]}"]
    assert (first_new, DEVKG.hasParentMessage, last_known) in graph


def test_codex_positional_id_is_unchanged_when_earlier_messages_are_skipped():
    path = str(FIXTURES / "codex_session.jsonl")
    ids = codex_to_rdf.list_message_ids(path)

    graph = codex_to_rdf.build_graph(path, skip_extraction=True, known_message_ids=set(ids[:4]))

    assert ids[4] == "codex-sess-001-msg-4"
    assert message_ids(graph) == {"codex-sess-001-msg-4"}
