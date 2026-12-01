"""The entity index stores label embeddings and returns the nearest entities."""

import numpy as np

from pipeline import entity_index


def unit(*values):
    v = np.asarray(values, dtype=np.float32)
    return v / np.linalg.norm(v)


def test_nearest_returns_closest_entities_first(tmp_path):
    conn = entity_index.open_index(tmp_path / "index.db")
    entity_index.add(conn, ["e/cache", "e/postgres", "e/docker"], ["cache", "postgres", "docker"],
                     np.vstack([unit(1, 0, 0), unit(0, 1, 0), unit(0, 0, 1)]))

    uris, labels, matrix = entity_index.load(conn)
    hits = entity_index.nearest(matrix, unit(0.9, 0.1, 0), k=2)

    assert [labels[i] for i, _ in hits] == ["cache", "postgres"]
    assert hits[0][1] > hits[1][1]


def test_empty_index_returns_no_candidates(tmp_path):
    _, _, matrix = entity_index.load(entity_index.open_index(tmp_path / "index.db"))

    assert entity_index.nearest(matrix, unit(1, 0, 0)) == []
