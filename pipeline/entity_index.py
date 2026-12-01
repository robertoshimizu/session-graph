"""Embedding index of entity labels, used to find candidate duplicates of a new entity.

One row per entity URI: its rdfs:label and the label's embedding (float16) from a
local Ollama embedding model. Stored in SQLite next to the other caches.

Build or extend the index from Fuseki:
    python -m pipeline.entity_index build
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

import numpy as np
import requests

INDEX_PATH = Path(__file__).parent / "cache" / "entity_index.db"
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
EMBEDDING_MODEL = os.environ.get("DEVKG_EMBEDDING_MODEL", "qwen3-embedding:0.6b")
BATCH_SIZE = 100


def open_index(path: Path = INDEX_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS entity_embeddings ("
        " uri TEXT PRIMARY KEY, label TEXT NOT NULL, model TEXT NOT NULL, vector BLOB NOT NULL)"
    )
    return conn


def embed(labels: list[str]) -> np.ndarray:
    """Unit-normalized embeddings, one row per label."""
    rows = []
    for start in range(0, len(labels), BATCH_SIZE):
        resp = requests.post(
            f"{OLLAMA_URL}/api/embed",
            json={"model": EMBEDDING_MODEL, "input": labels[start:start + BATCH_SIZE]},
            timeout=300,
        )
        resp.raise_for_status()
        rows.extend(resp.json()["embeddings"])
    vectors = np.asarray(rows, dtype=np.float32)
    return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)


def add(conn: sqlite3.Connection, uris: list[str], labels: list[str], vectors: np.ndarray) -> None:
    conn.executemany(
        "INSERT OR REPLACE INTO entity_embeddings (uri, label, model, vector) VALUES (?, ?, ?, ?)",
        [(u, l, EMBEDDING_MODEL, v.astype(np.float16).tobytes()) for u, l, v in zip(uris, labels, vectors)],
    )
    conn.commit()


def load(conn: sqlite3.Connection) -> tuple[list[str], list[str], np.ndarray]:
    """All indexed entities as (uris, labels, matrix) for in-memory search."""
    uris, labels, blobs = [], [], []
    for uri, label, blob in conn.execute(
        "SELECT uri, label, vector FROM entity_embeddings WHERE model = ?", (EMBEDDING_MODEL,)
    ):
        uris.append(uri)
        labels.append(label)
        blobs.append(np.frombuffer(blob, dtype=np.float16))
    matrix = np.vstack(blobs) if blobs else np.zeros((0, 0), dtype=np.float16)
    return uris, labels, matrix


def nearest(matrix: np.ndarray, vector: np.ndarray, k: int = 5) -> list[tuple[int, float]]:
    """Indices and cosine similarities of the k nearest rows (rows and vector are unit-normalized)."""
    if matrix.shape[0] == 0:
        return []
    scores = matrix.astype(np.float32) @ vector.astype(np.float32)
    k = min(k, len(scores))
    top = np.argpartition(-scores, k - 1)[:k]
    return [(int(i), float(scores[i])) for i in top[np.argsort(-scores[top])]]


def _entity_labels(fuseki_url: str, dataset: str, auth) -> list[tuple[str, str]]:
    query = (
        "PREFIX devkg: <http://devkg.local/ontology#> "
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
        "SELECT ?e (MIN(?l) AS ?label) WHERE { ?e a devkg:Entity ; rdfs:label ?l . "
        'FILTER(LANG(?l) = "") } GROUP BY ?e'
    )
    resp = requests.post(
        f"{fuseki_url}/{dataset}/sparql", data={"query": query},
        headers={"Accept": "application/sparql-results+json"}, timeout=300, auth=auth,
    )
    resp.raise_for_status()
    return [(b["e"]["value"], b["label"]["value"]) for b in resp.json()["results"]["bindings"]]


def build(fuseki_url: str, dataset: str, auth, path: Path = INDEX_PATH) -> int:
    """Embed every entity not yet in the index; resumable. Returns the number added."""
    conn = open_index(path)
    done = {row[0] for row in conn.execute("SELECT uri FROM entity_embeddings WHERE model = ?", (EMBEDDING_MODEL,))}
    todo = [(u, l) for u, l in _entity_labels(fuseki_url, dataset, auth) if u not in done]
    for start in range(0, len(todo), 1000):
        chunk = todo[start:start + 1000]
        add(conn, [u for u, _ in chunk], [l for _, l in chunk], embed([l for _, l in chunk]))
        print(f"[entity_index] {start + len(chunk)}/{len(todo)}", file=sys.stderr)
    conn.close()
    return len(todo)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["build"])
    parser.add_argument("--fuseki-url", default=os.environ.get("FUSEKI_URL", "http://localhost:3030"))
    parser.add_argument("--dataset", default=os.environ.get("FUSEKI_DATASET", "devkg"))
    args = parser.parse_args()
    auth = (os.environ.get("FUSEKI_USER", "admin"), os.environ.get("FUSEKI_PASS", "admin"))
    print(f"added {build(args.fuseki_url, args.dataset, auth)} entities")


if __name__ == "__main__":
    main()
