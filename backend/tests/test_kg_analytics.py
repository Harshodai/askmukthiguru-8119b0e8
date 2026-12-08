import json
import re
from pathlib import Path

import pytest

from services.kg_analytics import enrich_graph, export_d3blocks_html


@pytest.fixture
def sample_graph():
    return {
        "nodes": [
            {"id": "concept:A", "label": "A", "type": "Concept"},
            {"id": "concept:B", "label": "B", "type": "Concept"},
            {"id": "concept:C", "label": "C", "type": "Concept"},
            {"id": "memory:1", "label": "M1", "type": "Memory"},
        ],
        "edges": [
            {"source": "concept:A", "target": "concept:B"},
            {"source": "concept:B", "target": "concept:C"},
            {"source": "memory:1", "target": "concept:A"},
        ],
    }


def test_enrich_graph_adds_analytics_fields(sample_graph):
    result = enrich_graph(sample_graph, enabled=True)
    assert len(result["nodes"]) == 4
    a = next(n for n in result["nodes"] if n["id"] == "concept:B")
    assert "analytics" in a
    assert set(a["analytics"].keys()) == {
        "pagerank",
        "betweenness",
        "closeness",
        "degree",
        "hits_hub",
        "hits_authority",
    }
    assert "community" in a
    assert isinstance(a["community"], int)


def test_enrich_graph_disabled_returns_unchanged(sample_graph):
    result = enrich_graph(sample_graph, enabled=False)
    for n in result["nodes"]:
        assert "analytics" not in n
        assert "community" not in n


def test_enrich_graph_empty_graph():
    result = enrich_graph({"nodes": [], "edges": []}, enabled=True)
    assert result == {"nodes": [], "edges": []}


_DATA_BLOCK = re.compile(r'<script id="wisdom-data" type="application/json">(.*?)</script>', re.S)
_HOSTILE = "</script><script>alert(1)</script>"


def _embedded_nodes(html_text: str) -> list[dict]:
    match = _DATA_BLOCK.search(html_text)
    assert match, "data block missing"
    return json.loads(match.group(1))["nodes"]


def test_export_is_full_document_with_pinned_d3_and_csp(sample_graph):
    html_text = export_d3blocks_html(sample_graph, title="Test Map")
    assert html_text.startswith("<!DOCTYPE html>")
    assert "</html>" in html_text
    assert (
        '<script src="https://cdn.jsdelivr.net/npm/d3@7.9.0/dist/d3.min.js" '
        'integrity="sha384-' in html_text
    )
    assert 'crossorigin="anonymous"' in html_text
    csp = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)"', html_text)
    assert csp, "CSP meta missing"
    assert "script-src https://cdn.jsdelivr.net 'nonce-" in csp.group(1)
    assert "connect-src 'none'" in csp.group(1)
    assert "<title>Test Map</title>" in html_text


def test_hostile_label_cannot_break_out_of_script(sample_graph):
    sample_graph["nodes"][0]["label"] = _HOSTILE
    html_text = export_d3blocks_html(sample_graph)
    assert _HOSTILE not in html_text
    assert "<script>alert(1)</script>" not in html_text
    # Only the data block, the pinned d3 tag and the inline renderer may open a script.
    assert html_text.count("<script") == 3
    nodes = _embedded_nodes(html_text)
    assert any(n["label"] == _HOSTILE for n in nodes)


def test_title_is_unescaped_once_then_escaped_once():
    html_text = export_d3blocks_html({"nodes": [], "edges": []}, title="A &amp; B <i>")
    assert "<title>A &amp; B &lt;i&gt;</title>" in html_text
    assert "&amp;amp;" not in html_text


def test_empty_graph_renders_empty_state():
    html_text = export_d3blocks_html({"nodes": [], "edges": []})
    assert "<!DOCTYPE html>" in html_text
    assert "No nodes to show yet" in html_text
    assert _embedded_nodes(html_text) == []


def test_single_node_no_edges_renders():
    graph = {"nodes": [{"id": "solo", "label": "Solo", "type": "Concept"}], "edges": []}
    html_text = export_d3blocks_html(graph)
    nodes = _embedded_nodes(html_text)
    assert [n["id"] for n in nodes] == ["solo"]
    assert json.loads(_DATA_BLOCK.search(html_text).group(1))["links"] == []


def test_every_input_node_id_is_embedded(sample_graph):
    html_text = export_d3blocks_html(sample_graph)
    embedded = {n["id"] for n in _embedded_nodes(html_text)}
    assert embedded == {n["id"] for n in sample_graph["nodes"]}


def test_edges_to_unknown_nodes_are_dropped(sample_graph):
    sample_graph["edges"].append({"source": "concept:A", "target": "ghost"})
    html_text = export_d3blocks_html(sample_graph)
    links = json.loads(_DATA_BLOCK.search(html_text).group(1))["links"]
    assert all(link["target"] != "ghost" for link in links)
    assert len(links) == 3


def test_module_does_not_import_gpl_or_pandas_stack():
    source = (Path(__file__).parents[1] / "services" / "kg_analytics.py").read_text(
        encoding="utf-8"
    )
    for name in ("d3blocks", "d3graph", "matplotlib", "pandas"):
        assert not re.search(rf"^\s*(import|from)\s+{name}\b", source, re.M), name


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__]))
