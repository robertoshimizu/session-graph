"""Import one completed Hexagon run by ID. The SDK reads the local control plane.

    python -m pipeline.hexagon_to_rdf RUN_ID turn.ttl
    python -m pipeline.hexagon_to_rdf RUN_ID turn.ttl --extract

The Turtle file contains the prompt and final answer. Only --extract sends
the answer to the configured extraction provider.
"""

import argparse
from pathlib import Path
from uuid import UUID

from rdflib import Graph

from pipeline.common import (
    add_triples_to_graph,
    create_graph,
    create_message_node,
    create_session_node,
)


def build_graph(
    run_id: str, skip_extraction: bool = False, model=None, *, client=None
) -> Graph:
    """Read one turn. A caller with an existing SDK client can pass it directly."""
    run_id = str(UUID(run_id))
    if client is None:
        from hexagon import Hexagon

        client = Hexagon.local()

    run = client.run(run_id)
    if run["id"] != run_id or run["state"] != "completed":
        raise ValueError("Expected the requested, completed Hexagon run")
    output = run.get("output")
    prompt = run.get("input")
    answer = (
        output.get("text")
        if isinstance(output, dict) and output.get("role") == "assistant"
        else None
    )
    if not all(isinstance(text, str) and text.strip() for text in (prompt, answer)):
        raise ValueError("The run needs a prompt and a final assistant message")

    graph = create_graph()
    session_id = f"hexagon-{UUID(run['session_id'])}"
    session = create_session_node(graph, session_id, "hexagon")
    # Several runs can share one session. Keep each reply paired with its own prompt.
    question = create_message_node(
        graph,
        f"hexagon-{run_id}-user",
        "user",
        session,
        timestamp=run.get("created_at"),
        content=prompt,
    )
    message_id = f"hexagon-{run_id}-assistant"
    reply = create_message_node(
        graph,
        message_id,
        "assistant",
        session,
        parent_uri=question,
        timestamp=run.get("updated_at"),
        content=answer,
    )
    if not skip_extraction and model is not None:
        from pipeline.triple_extraction import extract_triples_gemini

        triples = extract_triples_gemini(
            model,
            answer,
            trace_metadata={
                "source_platform": "hexagon",
                "session_id": session_id,
                "message_id": message_id,
            },
        )
        add_triples_to_graph(graph, reply, triples, session)
    return graph


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "run_id", help="ID of a completed run in the local control plane"
    )
    parser.add_argument(
        "output", type=Path, help="Turtle file containing both messages"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--extract",
        action="store_true",
        help="Send the final answer to the extraction model",
    )
    mode.add_argument(
        "--skip-extraction", action="store_true", help="Keep the import local (default)"
    )
    parser.add_argument("--model", help="Extraction model override for --extract")
    args = parser.parse_args()
    if args.model and not args.extract:
        parser.error("--model requires --extract")

    model = None
    if args.extract:
        from pipeline.llm_providers import get_extraction_model

        model = get_extraction_model(model_name=args.model)
    try:
        graph = build_graph(args.run_id, model=model)
    except ModuleNotFoundError as error:
        if error.name != "hexagon":
            raise
        parser.error("Install the optional hexagon-agent-sdk in this environment first")
    except ValueError as error:
        parser.error(str(error))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    graph.serialize(destination=args.output, format="turtle")


if __name__ == "__main__":
    main()
