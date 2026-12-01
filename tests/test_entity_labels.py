"""An entity keeps one rdfs:label; other spellings are stored as skos:altLabel."""

from rdflib import RDFS, Graph, Literal
from rdflib.namespace import SKOS

from pipeline.common import DATA, add_triples_to_graph, entity_uri


def build(*subjects: str) -> Graph:
    g = Graph()
    triples = [{"subject": s, "predicate": "uses", "object": "redis"} for s in subjects]
    add_triples_to_graph(g, DATA["message/m1"], triples, DATA["session/s1"])
    return g


def test_first_spelling_is_the_label_and_later_spellings_are_alt_labels():
    g = build("article cache", "article_cache", "article-cache")
    entity = entity_uri("article cache")

    assert set(g.objects(entity, RDFS.label)) == {Literal("article cache")}
    assert set(g.objects(entity, SKOS.altLabel)) == {Literal("article_cache"), Literal("article-cache")}


def test_repeated_spelling_adds_no_alt_label():
    g = build("redis cache", "redis cache")

    assert list(g.objects(entity_uri("redis cache"), SKOS.altLabel)) == []


def test_spelling_new_to_the_store_becomes_alt_label(monkeypatch):
    from docker import queue_consumer

    g = build("article_cache", "article cache")
    entity = entity_uri("article cache")
    monkeypatch.setattr(
        "pipeline.load_fuseki.find_existing_labels",
        lambda *a, **kw: {entity: {"article cache"}},
    )

    queue_consumer._keep_stored_labels(g)

    assert set(g.objects(entity, RDFS.label)) == set()
    assert set(g.objects(entity, SKOS.altLabel)) == {Literal("article_cache")}
