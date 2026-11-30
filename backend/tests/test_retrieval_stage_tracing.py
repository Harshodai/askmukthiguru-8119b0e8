"""Regression pins for privacy-safe retrieval-stage OpenTelemetry spans."""

from __future__ import annotations

import inspect
import re

from rag.nodes import retrieval

_SOURCE = inspect.getsource(retrieval)


def test_retrieval_stages_have_manual_spans():
    for span_name in (
        "rag.retrieval.embed_queries",
        "rag.retrieval.qdrant_hybrid",
        "rag.retrieval.bm25",
        "rag.retrieval.neo4j_context",
    ):
        assert span_name in _SOURCE


def test_retrieval_spans_do_not_record_raw_query_or_document_payloads():
    span_calls = re.findall(r"rag_span\((.*?)\) as span", _SOURCE, re.DOTALL)
    assert span_calls
    for call in span_calls:
        assert "query=" not in call
        assert "retrieved_text" not in call
        assert "source_url" not in call
