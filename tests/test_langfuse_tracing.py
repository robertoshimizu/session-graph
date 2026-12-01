from types import SimpleNamespace
from unittest.mock import patch

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda
from langfuse import Langfuse
from langfuse.span_filter import is_langfuse_span
from langsmith.utils import tracing_is_enabled
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from pipeline import agentic_linker_langgraph as linker
from pipeline.llm_providers import _mask_trace_spans, get_langfuse_client, traced_model_call
from pipeline.triple_extraction import extract_triples_gemini


class SyntheticModel(GenericFakeChatModel):
    model_name: str = "synthetic-model"

    def bind_tools(self, tools, **kwargs):
        return self

    def with_structured_output(self, schema, **kwargs):
        return RunnableLambda(lambda _: schema(
            qid="Q1", confidence=1.0, label="Synthetic entity",
            description="Synthetic result", reasoning="Synthetic match",
        ))


def run_probe(session_id):
    metadata = {"source_platform": "synthetic", "session_id": session_id}
    extraction_model = SyntheticModel(messages=iter([AIMessage(
        content='[{"subject":"python","predicate":"isTypeOf","object":"language"}]',
        usage_metadata={"input_tokens": 12, "output_tokens": 8, "total_tokens": 20},
    )]))
    triples = extract_triples_gemini(
        extraction_model, "Synthetic source text for trace verification.", trace_metadata=metadata,
    )
    assert len(triples) == 1

    linking_model = SyntheticModel(messages=iter([
        AIMessage(content="", tool_calls=[{
            "name": "search_wikidata", "args": {"query": "Synthetic entity"}, "id": "test-call",
        }]),
        AIMessage(content="Synthetic response"),
    ]))
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"search": []})
    with patch.object(linker, "_get_shared_model", return_value=linking_model), patch.object(
        linker.requests, "get", return_value=response,
    ):
        match, _ = linker.link_entity("Synthetic entity", "Synthetic context", trace_metadata=metadata)
    assert match.qid == "Q1"


def test_langfuse_exports_both_paths_without_payloads(monkeypatch):
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_MEDIA_UPLOAD_ENABLED", "false")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "test-public")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "test-secret")
    monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "1")
    exporter = InMemorySpanExporter()
    client = Langfuse(
        tracer_provider=TracerProvider(), span_exporter=exporter,
        mask_otel_spans=_mask_trace_spans, should_export_span=is_langfuse_span,
    )
    try:
        run_probe("synthetic-session")
        client.flush()
        spans = exporter.get_finished_spans()
        roots = {span.name: span for span in spans if span.parent is None}
        assert set(roots) == {"devkg.triple_extraction", "devkg.wikidata_linking"}
        extraction = roots["devkg.triple_extraction"]
        linking = roots["devkg.wikidata_linking"]
        assert extraction.attributes["langfuse.observation.type"] == "generation"
        assert linking.attributes["langfuse.observation.type"] == "agent"
        assert extraction.attributes["langfuse.observation.model.name"] == "synthetic-model"
        assert '"total": 20' in extraction.attributes["langfuse.observation.usage_details"]
        assert extraction.attributes["session.id"] == "synthetic-session"
        assert extraction.attributes["langfuse.trace.name"] == "devkg.triple_extraction"
        assert extraction.attributes["langfuse.observation.metadata.attempt"] == "1"
        assert any(
            span.name == "search_wikidata" and span.parent is not None
            and span.context.trace_id == linking.context.trace_id
            for span in spans
        )
        assert all(
            key not in span.attributes for span in spans
            for key in ("langfuse.observation.input", "langfuse.observation.output")
        )
    finally:
        client.shutdown()


@pytest.mark.parametrize("disabled,keys_present", [(True, True), (False, False)])
def test_langfuse_skip_preserves_run_config(monkeypatch, disabled, keys_present):
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "false" if disabled else "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "test-public" if keys_present else "")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "test-secret")
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    assert get_langfuse_client() is None
    with traced_model_call("test", ["test"], {"attempt": 1}) as config:
        assert not tracing_is_enabled()
        assert config == {"run_name": "test", "tags": ["test"], "metadata": {"attempt": 1}}
