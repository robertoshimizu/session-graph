"""Resolve new entities against existing ones before upload.

For each entity that is not in the entity index yet, the nearest existing labels
are judged by the local decision model clef-flash (Ollama /v1/systemone). If the
two are the same concept, the new entity is merged into the existing one and its
spelling becomes skos:altLabel; otherwise nothing changes.

Labels with the same normalized word set are "same" without a model call. Every
other pair is decided by the model, given each entity's facts from the graph.
"""

from __future__ import annotations

import json
import os
import re

import numpy as np
import requests
from rdflib import RDF, RDFS, Graph, Literal, URIRef
from rdflib.namespace import SKOS

from pipeline import entity_index
from pipeline.common import DEVKG

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
JUDGE_MODEL = os.environ.get("DEVKG_JUDGE_MODEL", "clef-flash")
FUSEKI_URL = os.environ.get("FUSEKI_URL", "http://localhost:3030")
FUSEKI_DATASET = os.environ.get("FUSEKI_DATASET", "devkg")
FUSEKI_AUTH = (os.environ.get("FUSEKI_USER", "admin"), os.environ.get("FUSEKI_PASS", "admin"))
SAME_THRESHOLD = 0.8
CANDIDATES = 5
MIN_SIMILARITY = 0.6
DEFAULT_MAX_JUDGE_CALLS = 50
MAX_FACTS = 5

POLICY = (
    "Concept names come from a software-development knowledge graph. Each entity has a `label` and `facts`: "
    "relations it has in the graph, which show what the label refers to here. "
    "Two entities are the same concept only if either label could replace the other in any sentence: they differ "
    "only in spelling, hyphenation, abbreviation, plural or word order, or one adds the word 'layer'. "
    "A thing and its activity, design, configuration, operation, contents, cached data, pipeline, kind or part "
    "are different concepts."
)
QUESTIONS = {
    "same": {
        "type": "noul",
        "instructions": "Under `policy`, are `new` and `existing` the same concept?",
        "criteria": {
            "true": "They are one and the same concept under two names.",
            "false": "They are different concepts, including when one is a kind, part, activity, design, "
                     "configuration, operation, contents or pipeline of the other.",
        },
    },
}
_TOKEN_MAP = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "db": "database"}
_FILLER = {"layer", "the", "a", "an"}


def _words(label: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", label.lower()) if t]


def _token_list(label: str) -> list[str]:
    out = []
    for t in _words(label):
        if t in _FILLER:
            continue
        t = _TOKEN_MAP.get(t, t)
        if len(t) > 3 and t.endswith("ies"):
            t = t[:-3] + "y"
        elif len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]
        out.append(t)
    return out


def _tokens(label: str) -> frozenset[str]:
    return frozenset(_token_list(label))


def graph_facts(graph: Graph, entity: URIRef) -> list[str]:
    """Up to MAX_FACTS 'subject predicate object' relations of the entity in this session graph."""
    facts = []
    for s, p, o in list(graph.triples((entity, None, None))) + list(graph.triples((None, None, entity))):
        if not str(p).startswith(str(DEVKG)) or (o, RDF.type, DEVKG.Entity) not in graph \
                or (s, RDF.type, DEVKG.Entity) not in graph:
            continue
        s_label, o_label = graph.value(s, RDFS.label), graph.value(o, RDFS.label)
        if s_label is not None and o_label is not None:
            facts.append(f"{s_label} {p.removeprefix(str(DEVKG))} {o_label}")
        if len(facts) >= MAX_FACTS:
            break
    return facts


def stored_facts(entity: URIRef) -> list[str]:
    """Up to MAX_FACTS 'subject predicate object' relations of the entity in Fuseki."""
    query = (
        f"SELECT DISTINCT ?sl ?p ?ol WHERE {{ "
        f"{{ VALUES ?s {{ {entity.n3()} }} ?s ?p ?o }} UNION {{ VALUES ?o {{ {entity.n3()} }} ?s ?p ?o }} "
        f'FILTER(STRSTARTS(STR(?p), "{DEVKG}")) '
        f"?s a <{DEVKG.Entity}> ; <{RDFS.label}> ?sl . ?o a <{DEVKG.Entity}> ; <{RDFS.label}> ?ol . "
        f'FILTER(LANG(?sl) = "" && LANG(?ol) = "") }} LIMIT {MAX_FACTS}'
    )
    resp = requests.post(
        f"{FUSEKI_URL}/{FUSEKI_DATASET}/sparql",
        data={"query": query},
        headers={"Accept": "application/sparql-results+json"},
        timeout=30,
        auth=FUSEKI_AUTH,
    )
    resp.raise_for_status()
    return [f"{b['sl']['value']} {b['p']['value'].removeprefix(str(DEVKG))} {b['ol']['value']}"
            for b in resp.json()["results"]["bindings"]]


def _ask(new: dict, existing: dict) -> float:
    resp = requests.post(
        f"{OLLAMA_URL}/v1/systemone",
        json={
            "model": JUDGE_MODEL,
            "state": {"policy": POLICY, "new": new, "existing": existing},
            "questions": QUESTIONS,
            "keep_alive": "30m",
        },
        timeout=120,
    )
    resp.raise_for_status()
    return resp.json()["answers"]["same"]["noul"]


def judge(new_label: str, new_facts: list[str], existing_label: str, existing_facts: list[str]) -> bool:
    """True if the new entity is the same concept as the existing one."""
    if _tokens(new_label) == _tokens(existing_label):
        return True
    p = _ask({"label": new_label, "facts": new_facts}, {"label": existing_label, "facts": existing_facts})
    return p >= SAME_THRESHOLD


def _merge(graph: Graph, new: URIRef, existing: URIRef) -> None:
    """Point every statement about `new` at `existing`; keep the new spelling as skos:altLabel."""
    labels = [label for label in graph.objects(new, RDFS.label)]
    for s, p, o in list(graph.triples((new, None, None))):
        graph.remove((s, p, o))
        if p not in (RDFS.label, RDF.type):
            graph.add((existing, p, o))
    for s, p, o in list(graph.triples((None, None, new))):
        graph.remove((s, p, o))
        graph.add((s, p, existing))
    graph.add((existing, RDF.type, DEVKG.Entity))
    for label in labels:
        graph.add((existing, SKOS.altLabel, label))


class Resolver:
    """Holds the entity index in memory; one instance per consumer process."""

    def __init__(self, index_path=entity_index.INDEX_PATH):
        self.conn = entity_index.open_index(index_path)
        self.uris, self.labels, self.matrix = entity_index.load(self.conn)
        self.known = set(self.uris)

    def resolve(self, graph: Graph, max_judge_calls: int = DEFAULT_MAX_JUDGE_CALLS) -> dict:
        """Merge the graph's new entities into existing ones; return stats and the entities to index after upload."""
        stats = {"new": 0, "same": 0, "judge_calls": 0, "pending": []}
        new = [(e, str(graph.value(e, RDFS.label))) for e in graph.subjects(RDF.type, DEVKG.Entity)
               if str(e) not in self.known and graph.value(e, RDFS.label) is not None]
        if not new:
            return stats
        stats["new"] = len(new)
        vectors = entity_index.embed([label for _, label in new])
        for (entity, label), vector in zip(new, vectors):
            merged = False
            for i, similarity in entity_index.nearest(self.matrix, vector, CANDIDATES):
                if similarity < MIN_SIMILARITY or stats["judge_calls"] >= max_judge_calls:
                    break
                candidate = URIRef(self.uris[i])
                if candidate == entity:
                    continue
                stats["judge_calls"] += 1
                if judge(label, graph_facts(graph, entity), self.labels[i], stored_facts(candidate)):
                    _merge(graph, entity, candidate)
                    stats["same"] += 1
                    merged = True
                    break
            if not merged:
                stats["pending"].append((str(entity), label, vector))
        return stats

    def remember(self, pending: list[tuple[str, str, np.ndarray]]) -> None:
        """Add uploaded entities to the index so later sessions resolve against them."""
        if not pending:
            return
        uris, labels, vectors = zip(*pending)
        entity_index.add(self.conn, list(uris), list(labels), np.vstack(vectors))
        self.uris.extend(uris)
        self.labels.extend(labels)
        self.known.update(uris)
        block = np.vstack(vectors).astype(np.float16)
        self.matrix = block if self.matrix.size == 0 else np.vstack([self.matrix, block])


def summary(stats: dict) -> str:
    return json.dumps({k: v for k, v in stats.items() if k != "pending"})
