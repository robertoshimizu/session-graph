"""The per-session Turtle file must stay complete when sessions are ingested incrementally."""

from datetime import datetime, timezone
from pathlib import Path

from rdflib import Graph, RDF
from rdflib.namespace import DCTERMS

from docker.queue_consumer import merge_into_session_file, write_turtle_atomic
from pipeline import jsonl_to_rdf
from pipeline.common import DATA, DEVKG

FIXTURE = Path(__file__).parent / "fixtures" / "sample_session.jsonl"

USER_1 = "a1b2c3d4-0001-4000-8000-000000000001"
ASSISTANT_1 = "a1b2c3d4-0002-4000-8000-000000000002"
USER_2 = "a1b2c3d4-0003-4000-8000-000000000003"


def build(jsonl_path: Path, known: set[str] | None = None) -> Graph:
    return jsonl_to_rdf.build_graph(str(jsonl_path), skip_extraction=True, known_message_ids=known)


def first_lines(tmp_path: Path, count: int) -> Path:
    """A copy of the fixture holding only its first `count` messages."""
    lines = FIXTURE.read_text().splitlines()[:count]
    # Same path for every prefix: the session node records its source file
    partial = tmp_path / "session.jsonl"
    partial.write_text("\n".join(lines) + "\n")
    return partial


def test_merged_file_equals_a_full_rebuild(tmp_path):
    session_file = tmp_path / "session.ttl"
    known = {USER_1, ASSISTANT_1, USER_2}
    write_turtle_atomic(build(first_lines(tmp_path, 3)), session_file)

    full_jsonl = first_lines(tmp_path, 5)
    merge_into_session_file(build(full_jsonl, known), session_file)

    merged = Graph().parse(session_file, format="turtle")
    assert set(merged) == set(build(full_jsonl))


def test_merged_file_keeps_a_single_end_time(tmp_path):
    session_file = tmp_path / "session.ttl"
    write_turtle_atomic(build(first_lines(tmp_path, 3)), session_file)

    merge_into_session_file(build(first_lines(tmp_path, 5), {USER_1, ASSISTANT_1, USER_2}), session_file)

    merged = Graph().parse(session_file, format="turtle")
    session = next(merged.subjects(RDF.type, DEVKG.Session))
    end_times = [value.toPython() for value in merged.objects(session, DCTERMS.modified)]
    assert end_times == [datetime(2026, 1, 15, 10, 1, 30, tzinfo=timezone.utc)]


def test_missing_file_is_created_from_the_new_messages(tmp_path):
    session_file = tmp_path / "session.ttl"
    increment = build(first_lines(tmp_path, 5), {USER_1, ASSISTANT_1, USER_2})

    merge_into_session_file(increment, session_file)

    written = Graph().parse(session_file, format="turtle")
    assert set(written) == set(increment)
    assert (DATA[f"message/{USER_1}"], None, None) not in written
