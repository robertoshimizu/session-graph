"""Resolve new entities against existing ones before upload.

For each entity that is not in the entity index yet, the nearest existing labels
are judged by the local decision model clef-flash (Ollama /v1/systemone):

- same      -> the new entity is merged into the existing one; its spelling becomes skos:altLabel
- narrower  -> new skos:broader existing
- broader   -> existing skos:broader new
- different -> nothing

Deterministic cases are decided in code, as the decision-model docs advise:
pure spelling variants are "same" without a model call, a label that only adds
words to the other is never "same", and a thing is never a kind of an activity.
Thresholds were fixed on a labelled cache cluster and checked on an unseen
database cluster (0 false merges in 108 pairs).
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
SYNONYM_THRESHOLD = 0.8
KIND_THRESHOLD = 0.65
KIND_GAP = 0.2
CANDIDATES = 5
MIN_SIMILARITY = 0.6
DEFAULT_MAX_JUDGE_CALLS = 50

POLICY = (
    "Concept names come from a software-development knowledge graph. "
    "Two names are the same concept only if either could replace the other in any sentence: they differ only in "
    "spelling, hyphenation, abbreviation, plural or word order, or one adds the word 'layer'. "
    "A thing and its activity, design, configuration, operation, contents, cached data or pipeline are different "
    "concepts. A name is a kind of another only if every instance of it is an instance of the other; a part, an "
    "operation, or something that uses or stores it is not a kind."
)
_NOT_KIND = ("it is unrelated, the same thing, more general, or a part, operation, configuration, design, "
             "contents or user of it")
QUESTIONS = {
    "synonym": {
        "type": "noul",
        "instructions": "Under `policy`, are `new_label` and `existing_label` two names for one and the same thing?",
        "criteria": {
            "true": "They are synonyms: the same thing under two names.",
            "false": "They are different things, or one is a kind, part, activity, design, configuration, "
                     "operation, contents or pipeline of the other.",
        },
    },
    "new_kind": {
        "type": "noul",
        "instructions": "Under `policy`, is `new_label` a type of `existing_label`?",
        "criteria": {
            "true": "Every `new_label` is an `existing_label`: it is a subtype or specific variety of it.",
            "false": f"`new_label` is not a subtype of `existing_label`: {_NOT_KIND}.",
        },
    },
    "existing_kind": {
        "type": "noul",
        "instructions": "Under `policy`, is `existing_label` a type of `new_label`?",
        "criteria": {
            "true": "Every `existing_label` is a `new_label`: it is a subtype or specific variety of it.",
            "false": f"`existing_label` is not a subtype of `new_label`: {_NOT_KIND}.",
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


def _is_activity(label: str) -> bool:
    words = _words(label)
    return bool(words) and len(words[-1]) >= 6 and words[-1].endswith("ing")


def _ask(new_label: str, existing_label: str) -> dict[str, float]:
    resp = requests.post(
        f"{OLLAMA_URL}/v1/systemone",
        json={
            "model": JUDGE_MODEL,
            "state": {"policy": POLICY, "new_label": new_label, "existing_label": existing_label},
            "questions": QUESTIONS,
            "keep_alive": "30m",
        },
        timeout=120,
    )
    resp.raise_for_status()
    return {name: answer["noul"] for name, answer in resp.json()["answers"].items()}


def judge(new_label: str, existing_label: str) -> str:
    """Return same, narrower, broader or different for new_label relative to existing_label."""
    new_tokens, existing_tokens = _tokens(new_label), _tokens(existing_label)
    if new_tokens == existing_tokens:
        return "same"
    p = _ask(new_label, existing_label)
    adds_words = new_tokens > existing_tokens or existing_tokens > new_tokens
    if p["synonym"] >= SYNONYM_THRESHOLD and not adds_words:
        return "same"
    # A thing is never a kind of an activity. In an English compound the last word is the head:
    # "provenance query" is a query, so it cannot be a kind of "provenance".
    new_list, existing_list = _token_list(new_label), _token_list(existing_label)
    heads_differ = bool(new_tokens & existing_tokens) and new_list[-1:] != existing_list[-1:]
    same_nature = _is_activity(new_label) == _is_activity(existing_label) and not heads_differ
    if same_nature and p["new_kind"] >= KIND_THRESHOLD and p["new_kind"] - p["existing_kind"] >= KIND_GAP:
        return "narrower"
    if same_nature and p["existing_kind"] >= KIND_THRESHOLD and p["existing_kind"] - p["new_kind"] >= KIND_GAP:
        return "broader"
    return "different"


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
        """Merge or relate the graph's new entities; return stats and the entities to index after upload."""
        stats = {"new": 0, "same": 0, "narrower": 0, "broader": 0, "judge_calls": 0, "pending": []}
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
                relation = judge(label, self.labels[i])
                if relation == "same":
                    _merge(graph, entity, candidate)
                    stats["same"] += 1
                    merged = True
                    break
                if relation == "narrower":
                    graph.add((entity, SKOS.broader, candidate))
                    stats["narrower"] += 1
                elif relation == "broader":
                    graph.add((candidate, SKOS.broader, entity))
                    stats["broader"] += 1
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
