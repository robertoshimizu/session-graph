"""An entity already linked in Fuseki must not get a second Wikidata ID."""

from rdflib import RDF, RDFS, Graph, Literal
from rdflib.namespace import OWL

from docker import queue_consumer
from pipeline import link_entities as le
from pipeline.common import DEVKG, entity_uri


def test_stored_link_is_kept_and_unlinked_entity_is_still_linked(monkeypatch):
    graph = Graph()
    front_end, docker = entity_uri("front end"), entity_uri("docker")
    for node, label in ((front_end, "front end"), (docker, "docker")):
        graph.add((node, RDF.type, DEVKG.Entity))
        graph.add((node, RDFS.label, Literal(label)))

    stored = {(front_end, le.WD["Q70507976"])}
    monkeypatch.setattr(
        "pipeline.load_fuseki.find_existing_wikidata_links", lambda *a, **kw: stored
    )
    cache = {
        "front end": {"qid": "Q4130556", "confidence": 0.95},
        "docker": {"qid": "Q15206305", "confidence": 0.99},
    }
    monkeypatch.setattr(le, "cache_get", lambda conn, label: cache.get(label))

    queue_consumer._add_stored_wikidata_links(graph)
    le.link_entities_into_graph(graph, agentic=False)

    assert set(graph.objects(front_end, OWL.sameAs)) == {le.WD["Q70507976"]}
    assert set(graph.objects(docker, OWL.sameAs)) == {le.WD["Q15206305"]}
