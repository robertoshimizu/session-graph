"""New entities are merged into, or related to, existing entities before upload."""

import numpy as np
import pytest
from rdflib import RDF, RDFS, Graph, Literal
from rdflib.namespace import SKOS

from pipeline import entity_index, entity_resolution
from pipeline.common import DATA, DEVKG, add_triples_to_graph, entity_uri


def no_model(*args, **kwargs):
    raise AssertionError("the decision model must not be called")


@pytest.mark.parametrize("new, existing", [
    ("front-end", "front end"),
    ("Write_Test", "write test"),
])
def test_same_words_are_same_without_the_model(monkeypatch, new, existing):
    monkeypatch.setattr(entity_resolution, "_ask", no_model)

    assert entity_resolution.judge(new, [], existing, [])


@pytest.mark.parametrize("new, existing", [
    ("machine state", "state machine"),
    ("link layer", "link"),
    ("dashboards", "dashboard"),
])
def test_other_labels_go_to_the_model(monkeypatch, new, existing):
    asked = []
    monkeypatch.setattr(entity_resolution, "_ask", lambda *a: asked.append(a) or 0.0)

    assert not entity_resolution.judge(new, [], existing, [])
    assert asked



def unit(*values):
    v = np.asarray(values, dtype=np.float32)
    return v / np.linalg.norm(v)


@pytest.fixture
def resolver(tmp_path, monkeypatch):
    conn = entity_index.open_index(tmp_path / "index.db")
    entity_index.add(conn, [str(entity_uri("article cache")), str(entity_uri("query"))], ["article cache", "query"],
                     np.vstack([unit(1, 0), unit(0, 1)]))
    conn.close()
    return entity_resolution.Resolver(tmp_path / "index.db")


def session_graph(*subjects):
    g = Graph()
    add_triples_to_graph(g, DATA["message/m1"], [{"subject": s, "predicate": "uses", "object": "qdrant"} for s in subjects],
                         DATA["session/s1"])
    return g


def test_same_entity_is_merged_and_keeps_its_spelling(resolver, monkeypatch):
    monkeypatch.setattr(entity_index, "embed", lambda labels: np.vstack([unit(1, 0) for _ in labels]))
    monkeypatch.setattr(entity_resolution, "stored_facts", lambda uri: [])
    monkeypatch.setattr(entity_resolution, "judge", lambda new, nf, existing, ef: new == "articles cache store")
    g = session_graph("articles cache store")
    new, existing = entity_uri("articles cache store"), entity_uri("article cache")

    stats = resolver.resolve(g)

    assert stats["same"] == 1
    assert list(g.triples((new, None, None))) == [] and list(g.triples((None, None, new))) == []
    assert (existing, DEVKG.uses, entity_uri("qdrant")) in g
    assert (existing, SKOS.altLabel, Literal("articles cache store")) in g
    assert (existing, RDFS.label, None) not in g


def test_judge_calls_are_capped(resolver, monkeypatch):
    calls = []
    monkeypatch.setattr(entity_index, "embed", lambda labels: np.vstack([unit(1, 1) for _ in labels]))
    monkeypatch.setattr(entity_resolution, "stored_facts", lambda uri: [])
    monkeypatch.setattr(entity_resolution, "judge", lambda new, nf, existing, ef: calls.append(1) or False)

    resolver.resolve(session_graph("a cache", "b cache", "c cache"), max_judge_calls=2)

    assert len(calls) == 2
