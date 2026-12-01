"""build_graph must skip messages that are already stored in the triplestore."""

from pathlib import Path

import pytest
from rdflib import RDF

from pipeline import jsonl_to_rdf
from pipeline.common import DATA, DEVKG

FIXTURE = str(Path(__file__).parent / "fixtures" / "sample_session.jsonl")

# sample_session.jsonl: user, assistant, user, assistant, assistant
USER_1 = "a1b2c3d4-0001-4000-8000-000000000001"
ASSISTANT_1 = "a1b2c3d4-0002-4000-8000-000000000002"
USER_2 = "a1b2c3d4-0003-4000-8000-000000000003"
ASSISTANT_2 = "a1b2c3d4-0004-4000-8000-000000000004"
ASSISTANT_3 = "a1b2c3d4-0005-4000-8000-000000000005"
ALL_IDS = {USER_1, ASSISTANT_1, USER_2, ASSISTANT_2, ASSISTANT_3}


def message_ids(graph) -> set[str]:
    """IDs of the message nodes present in the graph."""
    prefix = str(DATA) + "message/"
    nodes = set(graph.subjects(RDF.type, DEVKG.UserMessage))
    nodes |= set(graph.subjects(RDF.type, DEVKG.AssistantMessage))
    return {str(node)[len(prefix):] for node in nodes}


@pytest.fixture
def fake_extraction(monkeypatch):
    """Replace the LLM and the cache; return the list of message IDs sent to the LLM."""
    extracted_ids: list[str] = []

    def fake_extract(model, text, trace_metadata=None):
        extracted_ids.append(trace_metadata["message_id"])
        return [{"subject": "fastapi", "predicate": "uses", "object": "pydantic"}]

    monkeypatch.setattr(jsonl_to_rdf, "extract_triples_gemini", fake_extract)
    monkeypatch.setattr(jsonl_to_rdf, "get_cached_triples", lambda uuid: None)
    monkeypatch.setattr(jsonl_to_rdf, "cache_triples", lambda uuid, triples, text: None)
    monkeypatch.setattr(jsonl_to_rdf.time, "sleep", lambda seconds: None)
    return extracted_ids


def test_without_known_ids_every_message_is_built():
    graph = jsonl_to_rdf.build_graph(FIXTURE, skip_extraction=True)

    assert message_ids(graph) == ALL_IDS


def test_known_messages_get_no_node():
    graph = jsonl_to_rdf.build_graph(
        FIXTURE, skip_extraction=True, known_message_ids={USER_1, ASSISTANT_1}
    )

    assert message_ids(graph) == {USER_2, ASSISTANT_2, ASSISTANT_3}
    known_node = DATA[f"message/{ASSISTANT_1}"]
    assert list(graph.predicate_objects(known_node)) == []


def test_new_message_keeps_parent_link_to_known_message():
    graph = jsonl_to_rdf.build_graph(
        FIXTURE, skip_extraction=True, known_message_ids={USER_1, ASSISTANT_1}
    )

    new_node = DATA[f"message/{USER_2}"]
    known_parent = DATA[f"message/{ASSISTANT_1}"]
    assert (new_node, DEVKG.hasParentMessage, known_parent) in graph


def test_known_assistant_messages_are_never_sent_to_the_llm(fake_extraction):
    graph = jsonl_to_rdf.build_graph(
        FIXTURE, model=object(), known_message_ids={USER_1, ASSISTANT_1, USER_2, ASSISTANT_2}
    )

    assert fake_extraction == [ASSISTANT_3]
    sources = set(graph.objects(None, DEVKG.extractedFrom))
    assert sources == {DATA[f"message/{ASSISTANT_3}"]}


def test_all_messages_known_adds_no_messages_and_no_extraction(fake_extraction):
    graph = jsonl_to_rdf.build_graph(FIXTURE, model=object(), known_message_ids=ALL_IDS)

    assert message_ids(graph) == set()
    assert fake_extraction == []
    assert list(graph.subjects(RDF.type, DEVKG.KnowledgeTriple)) == []
