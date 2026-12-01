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
    ("three-level cache", "3-level cache"),
    ("auth db", "auth database"),
    ("semantic cache layer", "semantic cache"),
    ("databases", "database"),
])
def test_spelling_variants_are_same_without_the_model(monkeypatch, new, existing):
    monkeypatch.setattr(entity_resolution, "_ask", no_model)

    assert entity_resolution.judge(new, existing) == "same"


def test_label_that_adds_words_is_never_same(monkeypatch):
    monkeypatch.setattr(entity_resolution, "_ask", lambda a, b: {"synonym": 0.95, "new_kind": 0.1, "existing_kind": 0.9})

    assert entity_resolution.judge("3-level cache", "3-level semantic cache") == "broader"


def test_thing_is_never_a_kind_of_an_activity(monkeypatch):
    monkeypatch.setattr(entity_resolution, "_ask", lambda a, b: {"synonym": 0.1, "new_kind": 0.9, "existing_kind": 0.1})

    assert entity_resolution.judge("qdrant cache", "caching") == "different"



@pytest.mark.parametrize("new, existing", [("provenance query", "provenance"), ("spdm repo", "spdm"),
                                           ("query api", "query")])
def test_compound_with_a_different_head_word_is_not_a_kind(monkeypatch, new, existing):
    monkeypatch.setattr(entity_resolution, "_ask", lambda a, b: {"synonym": 0.1, "new_kind": 0.9, "existing_kind": 0.1})

    assert entity_resolution.judge(new, existing) == "different"


def test_compound_with_the_same_head_word_can_be_a_kind(monkeypatch):
    monkeypatch.setattr(entity_resolution, "_ask", lambda a, b: {"synonym": 0.1, "new_kind": 0.9, "existing_kind": 0.1})

    assert entity_resolution.judge("guaranteed debt", "debt") == "narrower"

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
    monkeypatch.setattr(entity_resolution, "judge", lambda new, existing: "same" if new == "articles cache store" else "different")
    g = session_graph("articles cache store")
    new, existing = entity_uri("articles cache store"), entity_uri("article cache")

    stats = resolver.resolve(g)

    assert stats["same"] == 1
    assert list(g.triples((new, None, None))) == [] and list(g.triples((None, None, new))) == []
    assert (existing, DEVKG.uses, entity_uri("qdrant")) in g
    assert (existing, SKOS.altLabel, Literal("articles cache store")) in g
    assert (existing, RDFS.label, None) not in g


def test_narrower_entity_gets_a_broader_link(resolver, monkeypatch):
    monkeypatch.setattr(entity_index, "embed", lambda labels: np.vstack([unit(0, 1) for _ in labels]))
    monkeypatch.setattr(entity_resolution, "judge", lambda new, existing: "narrower" if existing == "query" else "different")
    g = session_graph("sparql query")

    stats = resolver.resolve(g)

    assert (entity_uri("sparql query"), SKOS.broader, entity_uri("query")) in g
    assert stats["narrower"] >= 1
    assert str(entity_uri("sparql query")) in [uri for uri, _, _ in stats["pending"]]


def test_judge_calls_are_capped(resolver, monkeypatch):
    calls = []
    monkeypatch.setattr(entity_index, "embed", lambda labels: np.vstack([unit(1, 1) for _ in labels]))
    monkeypatch.setattr(entity_resolution, "judge", lambda new, existing: calls.append(1) or "different")

    resolver.resolve(session_graph("a cache", "b cache", "c cache"), max_judge_calls=2)

    assert len(calls) == 2
