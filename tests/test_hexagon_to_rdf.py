"""Use the SDK's run response shape. No account or SDK needed."""

from unittest.mock import Mock
from uuid import uuid4

import pytest
from rdflib import RDF, Graph, Literal

from pipeline.common import DEVKG, SIOC
from pipeline.hexagon_to_rdf import build_graph


@pytest.fixture
def run():
    return {
        "id": str(uuid4()),
        "session_id": str(uuid4()),
        "state": "completed",
        "input": "Where does free delivery start?",
        "output": {
            "role": "assistant",
            "text": "Free delivery starts at 500, including 500.",
            "artifacts": ["private-file"],
        },
        "origin": {"channel": "private-room"},
    }


def test_two_turns_one_session_and_no_duplicate_on_reimport(run):
    client = Mock()
    client.run.return_value = run
    first = build_graph(run["id"], client=client)
    client.run.assert_called_once_with(run["id"])
    graph = Graph().parse(data=first.serialize(format="turtle"), format="turtle")
    graph += build_graph(run["id"], client=client)
    second = dict(run, id=str(uuid4()), input="What about 499?")
    client.run.return_value = second
    graph += build_graph(second["id"], client=client)

    assert len(set(graph.subjects(RDF.type, DEVKG.Session))) == 1
    replies = set(graph.subjects(RDF.type, DEVKG.AssistantMessage))
    assert len(replies) == 2
    prompts = {graph.value(r, DEVKG.hasParentMessage) for r in replies}
    assert prompts == set(graph.subjects(RDF.type, DEVKG.UserMessage))
    assert {graph.value(p, SIOC.content) for p in prompts} == {
        Literal(run["input"]),
        Literal(second["input"]),
    }
    assert "private-" not in graph.serialize(format="turtle")


@pytest.mark.parametrize(
    "change",
    [
        {"state": "running"},
        {"state": "failed"},
        {"id": str(uuid4())},
        {"output": None},
        {"output": {"role": "tool", "text": "private"}},
    ],
)
def test_invalid_turn_never_reaches_extraction(run, change):
    client = Mock()
    client.run.return_value = {**run, **change}
    with pytest.raises(ValueError):
        build_graph(run["id"], client=client, model=Mock())


def test_extract_only_from_final_answer(run):
    client, model = Mock(), Mock()
    client.run.return_value = run
    build_graph(run["id"], model=model, skip_extraction=True, client=client)
    model.invoke.assert_not_called()
    model.invoke.return_value.text = (
        '[{"subject": "shop", "predicate": "uses", "object": "delivery"}]'
    )
    graph = build_graph(run["id"], model=model, client=client)
    assert model.invoke.call_count == 1
    prompt = model.invoke.call_args.args[0]
    assert run["output"]["text"] in prompt
    assert run["input"] not in prompt and "private-" not in prompt
    (reply,) = graph.subjects(RDF.type, DEVKG.AssistantMessage)
    assert list(graph.subjects(DEVKG.extractedFrom, reply))
