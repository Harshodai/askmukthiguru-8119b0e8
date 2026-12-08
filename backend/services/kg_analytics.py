"""Knowledge graph analytics and export utilities.

Computes network statistics with networkx and exports a self-contained interactive
HTML "Wisdom Map" (d3 v7 from a pinned CDN with SRI). This module has no side effects and no Neo4j dependency.
"""

from __future__ import annotations

import html
import json
import logging
import math
import secrets
from typing import Any

import networkx as nx

logger = logging.getLogger(__name__)


# Default analytics config
_MAX_NODES_FOR_HITS = 500  # HITS is O(N^2) per iteration; skip for huge graphs
_MAX_NODES_FOR_CLOSENESS = 1000  # closeness is all-pairs shortest path
_MAX_NODES_FOR_EXACT_BETWEENNESS = (
    2000  # exact betweenness is O(N^3); use k-sample approx above this
)


def _as_undirected(graph: dict[str, Any]) -> nx.Graph:
    """Build an undirected NetworkX graph from {nodes, edges}."""
    g = nx.Graph()
    for n in graph.get("nodes", []):
        nid = n.get("id")
        if nid:
            g.add_node(nid, **n)
    for e in graph.get("edges", []):
        src = e.get("source")
        dst = e.get("target")
        if src and dst and src != dst:
            g.add_edge(src, dst, **e)
    return g


def _as_directed(graph: dict[str, Any]) -> nx.DiGraph:
    """Build a directed NetworkX graph from {nodes, edges} (for HITS)."""
    g = nx.DiGraph()
    for n in graph.get("nodes", []):
        nid = n.get("id")
        if nid:
            g.add_node(nid, **n)
    for e in graph.get("edges", []):
        src = e.get("source")
        dst = e.get("target")
        if src and dst and src != dst:
            g.add_edge(src, dst, **e)
    return g


def _attach_analytics(
    graph: dict[str, Any],
    g: nx.Graph,
    directed_g: nx.DiGraph | None = None,
    compute_hits: bool = True,
    compute_closeness: bool = True,
) -> dict[str, Any]:
    """Return a new graph dict with analytics attached to each node.

    Uses the undirected ``g`` for community detection, centrality, and
    PageRank.  Uses ``directed_g`` (when provided) for HITS so the
    hub/authority decomposition respects distinct source→target roles.
    """
    if len(g.nodes) == 0:
        return graph

    degree = dict(g.degree)
    if len(g.nodes) > _MAX_NODES_FOR_EXACT_BETWEENNESS:
        sample_k = min(500, len(g.nodes))
        betweenness = nx.betweenness_centrality(g, k=sample_k, seed=42)
    else:
        betweenness = nx.betweenness_centrality(g)
    pagerank = nx.pagerank(g, weight="weight" if nx.is_weighted(g) else None)

    closeness: dict[str, float] = {}
    if compute_closeness:
        try:
            closeness = nx.closeness_centrality(g)
        except Exception as e:
            logger.warning(f"Closeness centrality failed: {e}")

    hubs: dict[str, float] = {}
    authorities: dict[str, float] = {}
    if compute_hits:
        try:
            hits_g = directed_g if directed_g is not None else g
            hubs, authorities = nx.hits(hits_g)
        except Exception as e:
            logger.warning(f"HITS failed: {e}")

    communities: list[set[str]] = []
    try:
        communities = nx.community.louvain_communities(g, seed=42)
    except Exception as e:
        logger.warning(f"Louvain community detection failed: {e}")
    community_map: dict[str, int] = {}
    for idx, comm in enumerate(communities):
        for nid in comm:
            community_map[nid] = idx

    node_by_id = {n["id"]: n for n in graph.get("nodes", [])}
    for nid in node_by_id:
        node_by_id[nid]["analytics"] = {
            "degree": degree.get(nid, 0),
            "betweenness": round(betweenness.get(nid, 0.0), 6),
            "closeness": round(closeness.get(nid, 0.0), 6) if closeness else 0.0,
            "pagerank": round(pagerank.get(nid, 0.0), 6),
            "hits_hub": round(hubs.get(nid, 0.0), 6) if hubs else 0.0,
            "hits_authority": round(authorities.get(nid, 0.0), 6) if authorities else 0.0,
        }
        node_by_id[nid]["community"] = community_map.get(nid, -1)

    return graph


def enrich_graph(
    graph: dict[str, Any],
    enabled: bool = True,
    max_nodes_for_hits: int = _MAX_NODES_FOR_HITS,
    max_nodes_for_closeness: int = _MAX_NODES_FOR_CLOSENESS,
) -> dict[str, Any]:
    """Attach network analytics to each node in the graph.

    Args:
        graph: Dict with ``nodes`` and ``edges``.
        enabled: If False, return the graph unchanged.
        max_nodes_for_hits: Skip HITS above this node count (perf guard).
        max_nodes_for_closeness: Skip closeness above this node count.

    Returns:
        The same dict reference with ``analytics`` and ``community`` added.
        Errors are logged and swallowed; the graph is returned unchanged on
        failure.
    """
    if not enabled or not graph:
        return graph

    try:
        g = _as_undirected(graph)
        dg = _as_directed(graph)
        return _attach_analytics(
            graph,
            g,
            directed_g=dg,
            compute_hits=len(g.nodes) <= max_nodes_for_hits,
            compute_closeness=len(g.nodes) <= max_nodes_for_closeness,
        )
    except Exception as e:
        logger.warning(f"Knowledge graph analytics failed: {e}")
        return graph


def _community_of(raw: dict[str, Any]) -> int:
    value = raw.get("community")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return -1


def _weight_of(raw: dict[str, Any]) -> float:
    value = raw.get("weight")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        if value > 0:
            return float(value)
    return 1.0


def _build_payload(graph: dict[str, Any], title: str) -> dict[str, Any]:
    """Reduce the enriched graph to the fields the Wisdom Map UI uses.

    Unknown or malformed nodes and edges are dropped here so the browser never
    receives a link whose endpoint is missing (d3 would throw on it).
    """
    nodes: list[dict[str, Any]] = []
    analytics_by_id: dict[str, dict[str, Any]] = {}
    ids: set[str] = set()
    for raw in graph.get("nodes") or []:
        if not isinstance(raw, dict) or raw.get("id") is None:
            continue
        nid = str(raw["id"])
        if nid in ids:
            continue
        ids.add(nid)
        analytics = raw.get("analytics")
        analytics_by_id[nid] = analytics if isinstance(analytics, dict) else {}
        nodes.append(
            {
                "id": nid,
                "label": str(raw.get("label") or nid),
                "type": str(raw.get("type") or ""),
                "community": _community_of(raw),
            }
        )

    links: list[dict[str, Any]] = []
    computed_degree = dict.fromkeys(ids, 0)
    for raw in graph.get("edges") or []:
        if not isinstance(raw, dict):
            continue
        src, dst = raw.get("source"), raw.get("target")
        if src is None or dst is None:
            continue
        s, t = str(src), str(dst)
        if s == t or s not in ids or t not in ids:
            continue
        links.append({"source": s, "target": t, "weight": _weight_of(raw)})
        computed_degree[s] += 1
        computed_degree[t] += 1

    for node in nodes:
        nid = node["id"]
        analytic_degree = analytics_by_id[nid].get("degree")
        if isinstance(analytic_degree, int) and not isinstance(analytic_degree, bool):
            node["degree"] = analytic_degree
        else:
            node["degree"] = computed_degree[nid]

    safe_title = html.unescape(str(title or "Wisdom Map")).strip()[:200] or "Wisdom Map"
    return {"title": safe_title, "nodes": nodes, "links": links}


def _json_for_script(value: Any) -> str:
    """JSON that is safe to place inside a <script> element.

    Escapes the characters that can end a script block or that JavaScript
    treats as line terminators, so no data value can open markup.
    """
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return (
        text.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )


_D3_URL = "https://cdn.jsdelivr.net/npm/d3@7.9.0/dist/d3.min.js"
_D3_SRI = "sha384-CjloA8y00+1SDAUkjs099PVfnY2KmDC2BZnws9kh8D/lX1s46w6EPhpXdqMfjK6i"

# Placeholders (@@...@@) are replaced with str.replace, never str.format, so the
# CSS and JS braces need no escaping. DATA is substituted last so that no user
# text is ever scanned for placeholders.
_PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src https://cdn.jsdelivr.net 'nonce-@@NONCE@@'; style-src 'nonce-@@NONCE@@'; connect-src 'none'; img-src 'none'; font-src 'none'; base-uri 'none'; form-action 'none'; object-src 'none'">
<meta name="referrer" content="no-referrer">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>@@TITLE@@</title>
<style nonce="@@NONCE@@">
:root{color-scheme:light dark;--bg:#f6f5f1;--fg:#1c1e22;--muted:#5d636d;--panel:rgba(255,255,255,.86);--line:#d4d6dc;--link:#8b919b;--ring:#ffffff;--halo:#f6f5f1;--focus:#1f5fd6}
@media (prefers-color-scheme:dark){:root{--bg:#121417;--fg:#e9ebef;--muted:#a3a9b3;--panel:rgba(27,30,36,.84);--line:#363b46;--link:#6e7581;--ring:#121417;--halo:#121417;--focus:#8db4ff}}
*{box-sizing:border-box}
html,body{height:100%;margin:0}
body{background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;display:flex;flex-direction:column}
[hidden]{display:none!important}
.wm-bar{display:flex;flex-wrap:wrap;align-items:center;gap:8px 16px;padding:10px 16px;border-bottom:1px solid var(--line)}
.wm-bar h1{font-size:18px;margin:0 8px 0 0;font-weight:650}
.muted{color:var(--muted);margin:0}
.wm-controls{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-left:auto}
.wm-controls form{display:flex;gap:6px;margin:0}
button,input{font:inherit;color:inherit;background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:6px 10px}
button{cursor:pointer}
button:hover{border-color:var(--focus)}
button:disabled,input:disabled{opacity:.5;cursor:default}
button:focus-visible,input:focus-visible,.node:focus-visible{outline:2px solid var(--focus);outline-offset:2px}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.wm-main{flex:1;display:flex;min-height:0}
#wm-root{position:relative;flex:1;min-width:0;min-height:60vh;overflow:hidden}
#wm-root>svg{position:absolute;inset:0;width:100%;height:100%;display:block;touch-action:none}
.wm-empty{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;padding:24px;text-align:center;color:var(--muted)}
.wm-legend{position:absolute;left:12px;bottom:12px;z-index:1;max-width:230px;max-height:50%;overflow:auto;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:8px 10px;font-size:12px;backdrop-filter:blur(4px)}
.wm-legend h2{font-size:12px;margin:0 0 4px;font-weight:650}
.wm-legend ul{list-style:none;padding:0;margin:0}
.wm-legend li{margin:0}
.wm-row{display:flex;align-items:center;gap:8px;width:100%;text-align:left;background:transparent;border:1px solid transparent;padding:2px 6px;border-radius:6px;font-size:12px}
.wm-row:hover{border-color:var(--line)}
.wm-row[aria-pressed="true"]{border-color:var(--focus)}
.wm-more{padding:2px 6px;color:var(--muted)}
.swatch{width:10px;height:10px;border-radius:50%;flex:none}
.wm-tip{position:absolute;pointer-events:none;max-width:260px;background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:8px 10px;box-shadow:0 4px 16px rgba(0,0,0,.18);font-size:13px;z-index:2}
.wm-tip strong{display:block;margin-bottom:2px}
.link{stroke:var(--link);stroke-opacity:.45;fill:none;transition:stroke-opacity .15s}
.node{cursor:pointer;transition:opacity .15s}
.node circle{stroke:var(--ring);stroke-width:calc(1.5px / var(--k,1))}
.node.pinned circle{stroke:var(--focus);stroke-dasharray:3 2}
.node.focus circle{stroke:var(--focus);stroke-width:calc(3px / var(--k,1))}
.node text{fill:var(--fg);font-size:calc(11px / var(--k,1));paint-order:stroke;stroke:var(--halo);stroke-width:calc(3px / var(--k,1));stroke-linejoin:round;pointer-events:none}
.node text.lbl-off:not(.lbl-on){display:none}
.node.dim{opacity:.15}
.link.dim{stroke-opacity:.05}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
</style>
</head>
<body>
<header class="wm-bar">
  <h1 id="wm-title">@@TITLE@@</h1>
  <p id="wm-stats" class="muted"></p>
  <div class="wm-controls" role="toolbar" aria-label="Graph controls">
    <form id="wm-search-form" role="search">
      <label for="wm-search" class="sr">Search nodes by label</label>
      <input id="wm-search" type="search" placeholder="Search nodes ( / )" autocomplete="off">
      <button type="submit" id="wm-find" aria-label="Find node">Find</button>
    </form>
    <button type="button" id="wm-fit" aria-label="Fit graph to view">Fit to view</button>
    <button type="button" id="wm-in" aria-label="Zoom in">+</button>
    <button type="button" id="wm-out" aria-label="Zoom out">&minus;</button>
    <button type="button" id="wm-unpin" aria-label="Release all pinned nodes">Unpin all</button>
  </div>
  <p id="wm-status" role="status" aria-live="polite" class="muted"></p>
</header>
<main class="wm-main">
  <div id="wm-root">
    <div id="wm-empty" class="wm-empty" hidden>No nodes to show yet. Add memories or teachings and this map will grow.</div>
    <div id="wm-error" class="wm-empty" hidden>The graph renderer could not be loaded. Check your connection and reload the page.</div>
    <div id="wm-tip" class="wm-tip" role="tooltip" hidden></div>
    <div id="wm-legend" class="wm-legend" role="region" aria-labelledby="wm-legend-title">
      <h2 id="wm-legend-title">Communities</h2>
      <ul id="wm-legend-list"></ul>
    </div>
  </div>
</main>
<script id="wisdom-data" type="application/json">@@DATA@@</script>
<script src="@@D3_URL@@" integrity="@@SRI@@" crossorigin="anonymous"></script>
<script nonce="@@NONCE@@">
(function () {
  "use strict";
  var data = JSON.parse(document.getElementById("wisdom-data").textContent);
  var nodes = data.nodes;
  var links = data.links;
  var statusEl = document.getElementById("wm-status");
  var controlIds = ["wm-search", "wm-find", "wm-fit", "wm-in", "wm-out", "wm-unpin"];
  function disableControls() {
    controlIds.forEach(function (id) { document.getElementById(id).disabled = true; });
  }

  document.title = data.title;
  document.getElementById("wm-title").textContent = data.title;
  var communityIds = {};
  nodes.forEach(function (n) { communityIds[n.community] = true; });
  var clusterCount = Object.keys(communityIds).filter(function (c) { return c !== "-1"; }).length;
  document.getElementById("wm-stats").textContent =
    nodes.length + " nodes · " + links.length + " links · " + clusterCount + " communities";

  if (!nodes.length) {
    document.getElementById("wm-empty").hidden = false;
    document.getElementById("wm-legend").hidden = true;
    disableControls();
    return;
  }
  if (!window.d3) {
    document.getElementById("wm-error").hidden = false;
    document.getElementById("wm-legend").hidden = true;
    disableControls();
    return;
  }

  var d3 = window.d3;
  var reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var MAX_TICKS = 400;
  var TOP_LABELS = 25;
  var LABEL_ZOOM_ALL = 1.6;
  var FIT_MIN = 0.2;
  var FIT_MAX = 1.4;
  var FIT_MAX_SMALL = 3.0;
  var FIT_FILL = 0.7;

  var adjacency = new Map();
  nodes.forEach(function (n) { adjacency.set(n.id, new Set([n.id])); });
  links.forEach(function (l) {
    adjacency.get(l.source).add(l.target);
    adjacency.get(l.target).add(l.source);
  });
  var maxDegree = d3.max(nodes, function (n) { return n.degree; }) || 1;
  var maxWeight = d3.max(links, function (l) { return l.weight; }) || 1;
  nodes.slice()
    .sort(function (a, b) { return b.degree - a.degree || (a.label < b.label ? -1 : a.label > b.label ? 1 : 0); })
    .forEach(function (n, i) { n.rank = i; });

  var palette = d3.schemeTableau10;
  function colour(c) { return c >= 0 ? palette[c % palette.length] : "#8b919b"; }
  // Node radius in screen pixels (constant on zoom). Denser graphs get smaller
  // nodes: max radius ~28/sqrt(N/20), clamped to 6-22 px; min 3 px.
  var N = nodes.length;
  var maxRadius = Math.min(22, Math.max(6, 28 / Math.sqrt(N / 20)));
  var minRadius = 3;
  function radius(n) { return minRadius + (maxRadius - minRadius) * Math.sqrt(n.degree / maxDegree); }
  function shortLabel(s) { return s.length > 28 ? s.slice(0, 27) + "…" : s; }
  function communityName(c) { return c >= 0 ? "Community " + (c + 1) : "Unclustered"; }

  var root = document.getElementById("wm-root");
  var width = 0;
  var height = 0;
  function measure() {
    var r = root.getBoundingClientRect();
    width = Math.max(r.width, 320);
    height = Math.max(r.height, 320);
  }
  measure();

  var svg = d3.select(root).insert("svg", ":first-child")
    .attr("viewBox", "0 0 " + width + " " + height)
    .attr("role", "img")
    .attr("aria-label", data.title + ": " + nodes.length + " nodes and " + links.length + " links");
  svg.style("--k", 1);
  var layer = svg.append("g");
  var linkSel = layer.append("g").selectAll("line").data(links).join("line")
    .attr("class", "link")
    .attr("stroke-width", function (l) { return 0.8 + 2.2 * (l.weight / maxWeight); });
  var nodeSel = layer.append("g").selectAll("g").data(nodes).join("g")
    .attr("class", "node")
    .attr("tabindex", 0)
    .attr("role", "button")
    .attr("aria-label", function (n) {
      return n.label + ", " + (n.type || "node") + ", " + n.degree + " connections";
    });
  nodeSel.append("circle")
    .attr("r", radius)
    .attr("fill", function (n) { return colour(n.community); });
  nodeSel.append("text")
    .attr("class", "lbl-off")
    .attr("text-anchor", "middle")
    .attr("dy", function (n) { return radius(n) + 10; })
    .text(function (n) { return shortLabel(n.label); });

  // Keep node radii, label size, offsets and strokes constant on screen as the
  // user zooms: layer units are divided by the current zoom scale k.
  var currentK = 1;
  function applyZoomScale() {
    svg.style("--k", currentK);
    nodeSel.select("circle").attr("r", function (n) { return radius(n) / currentK; });
    nodeSel.select("text").attr("dy", function (n) { return (radius(n) + 10) / currentK; });
    linkSel.attr("stroke-width", function (l) { return (0.8 + 2.2 * (l.weight / maxWeight)) / currentK; });
    updateLabels();
  }
  var zoom = d3.zoom().scaleExtent([0.1, 8]).on("zoom", function (event) {
    layer.attr("transform", event.transform);
    currentK = event.transform.k;
    applyZoomScale();
  });
  svg.call(zoom).on("dblclick.zoom", null);

  function animated(sel) { return reduceMotion ? sel : sel.transition().duration(350); }

  // Labels: greedy placement in screen space. Candidates in rank order (top
  // TOP_LABELS when zoomed out, all when zoomed in); a label is shown only if
  // its box does not overlap a label already placed.
  function updateLabels() {
    var t = d3.zoomTransform(svg.node());
    var ordered = nodes.slice().sort(function (a, b) { return a.rank - b.rank; });
    var candidates = t.k >= LABEL_ZOOM_ALL ? ordered : ordered.slice(0, TOP_LABELS);
    var placed = [];
    var shown = new Set();
    candidates.forEach(function (n) {
      var x = t.applyX(n.x);
      var y = t.applyY(n.y) + radius(n) + 1;
      var w = shortLabel(n.label).length * 6.2 + 4;
      var box = { x0: x - w / 2, x1: x + w / 2, y0: y, y1: y + 13 };
      for (var i = 0; i < placed.length; i++) {
        var p = placed[i];
        if (box.x0 < p.x1 && box.x1 > p.x0 && box.y0 < p.y1 && box.y1 > p.y0) { return; }
      }
      placed.push(box);
      shown.add(n.id);
    });
    nodeSel.select("text").classed("lbl-off", function (n) { return !shown.has(n.id); });
  }

  function updatePositions() {
    linkSel
      .attr("x1", function (l) { return l.source.x; })
      .attr("y1", function (l) { return l.source.y; })
      .attr("x2", function (l) { return l.target.x; })
      .attr("y2", function (l) { return l.target.y; });
    nodeSel.attr("transform", function (n) { return "translate(" + n.x + "," + n.y + ")"; });
  }

  function percentile(values, p) {
    var sorted = values.slice().sort(function (a, b) { return a - b; });
    return sorted[Math.round((sorted.length - 1) * p)];
  }

  // Frame the bulk of the graph (2nd-98th percentile), ignoring stray outliers.
  var fitted = false;
  function fit(animate) {
    var xs = nodes.map(function (n) { return n.x; });
    var ys = nodes.map(function (n) { return n.y; });
    var x0 = percentile(xs, 0.02);
    var x1 = percentile(xs, 0.98);
    var y0 = percentile(ys, 0.02);
    var y1 = percentile(ys, 0.98);
    var spanX = Math.max(x1 - x0, 1);
    var spanY = Math.max(y1 - y0, 1);
    // Bulk of the graph fills ~70% of the viewport; small graphs may zoom in further.
    var maxK = nodes.length < 15 ? FIT_MAX_SMALL : FIT_MAX;
    var k = Math.min(maxK, Math.max(FIT_MIN, FIT_FILL * Math.min(width / spanX, height / spanY)));
    var t = d3.zoomIdentity
      .translate(width / 2 - k * (x0 + x1) / 2, height / 2 - k * (y0 + y1) / 2)
      .scale(k);
    (animate ? animated(svg) : svg).call(zoom.transform, t);
    fitted = true;
  }

  // Highlight state: a hovered or searched node wins over a legend community.
  var activeId = null;
  var hoverNode = null;
  var hoverComm = null;
  var lockComm = null;
  function refresh() {
    var nid = hoverNode !== null ? hoverNode : activeId;
    var comm = hoverComm !== null ? hoverComm : lockComm;
    if (nid !== null) {
      var keep = adjacency.get(nid);
      nodeSel
        .classed("dim", function (n) { return !keep.has(n.id); })
        .classed("focus", function (n) { return n.id === nid; });
      linkSel.classed("dim", function (l) { return l.source.id !== nid && l.target.id !== nid; });
      nodeSel.select("text").classed("lbl-on", function (n) { return n.id === nid; });
    } else if (comm !== null) {
      nodeSel
        .classed("dim", function (n) { return n.community !== comm; })
        .classed("focus", false);
      linkSel.classed("dim", function (l) { return l.source.community !== comm || l.target.community !== comm; });
      nodeSel.select("text").classed("lbl-on", false);
    } else {
      nodeSel.classed("dim", false).classed("focus", false);
      linkSel.classed("dim", false);
      nodeSel.select("text").classed("lbl-on", false);
    }
    legendRows.attr("aria-pressed", function (c) { return String(lockComm === c); });
  }

  var tip = d3.select("#wm-tip");
  function showTip(n) {
    var t = d3.zoomTransform(svg.node());
    var x = t.applyX(n.x);
    var y = t.applyY(n.y);
    tip.selectAll("*").remove();
    tip.append("strong").text(n.label);
    tip.append("div").text("Type: " + (n.type || "not set"));
    tip.append("div").text("Connections: " + n.degree);
    tip.append("div").text("Community: " + (n.community >= 0 ? String(n.community + 1) : "unclustered"));
    tip.append("div").text(n.fx != null ? "Pinned. Click to release." : "Click to pin.");
    tip
      .style("left", Math.min(x + radius(n) + 10, width - 240) + "px")
      .style("top", Math.min(y + 10, height - 120) + "px")
      .attr("hidden", null);
  }
  function hideTip() { tip.attr("hidden", true); }

  function setActive(id) {
    activeId = id;
    refresh();
  }

  function markPinned() {
    nodeSel.classed("pinned", function (n) { return n.fx != null; });
  }

  var ticks = 0;
  var dragging = false;
  var settled = false;
  function reheat() {
    ticks = 0;
    if (!reduceMotion) { sim.alpha(0.3).restart(); }
  }

  function togglePin(n) {
    if (n.fx != null) {
      n.fx = null;
      n.fy = null;
    } else {
      n.fx = n.x;
      n.fy = n.y;
    }
    markPinned();
    reheat();
  }

  // Runs once, when the layout has settled (or after the synchronous ticks).
  function finish() {
    if (settled) { return; }
    settled = true;
    fit(false);
  }

  // Centring forces keep isolated and low-degree nodes from drifting away.
  var centreStrength = function (n) { return n.degree === 0 ? 0.12 : 0.06; };
  var forceX = d3.forceX(width / 2).strength(centreStrength);
  var forceY = d3.forceY(height / 2).strength(centreStrength);
  var sim = d3.forceSimulation(nodes)
    .force("link", d3.forceLink(links).id(function (d) { return d.id; })
      .distance(function (l) { return 30 + 6 * Math.sqrt(l.source.degree + l.target.degree); })
      .strength(0.6))
    .force("charge", d3.forceManyBody().strength(-Math.min(120, 40 + N / 3)).distanceMax(600))
    .force("x", forceX)
    .force("y", forceY)
    .force("collide", d3.forceCollide().radius(function (n) { return radius(n) + 1.5; }).iterations(1));
  sim.on("tick", function () {
    updatePositions();
    ticks += 1;
    if (ticks >= MAX_TICKS && !dragging) {
      sim.stop();
      finish();
    }
  });
  sim.on("end", finish);
  if (reduceMotion) {
    sim.stop();
    sim.tick(300);
    updatePositions();
    finish();
  }
  updatePositions();
  updateLabels();
  markPinned();

  var drag = d3.drag()
    .clickDistance(4)
    .on("start", function (event, d) {
      dragging = true;
      ticks = 0;
      if (!reduceMotion) { sim.alphaTarget(0.3).restart(); }
      d.fx = d.x;
      d.fy = d.y;
    })
    .on("drag", function (event, d) {
      d.fx = event.x;
      d.fy = event.y;
      if (reduceMotion) {
        d.x = d.fx;
        d.y = d.fy;
        updatePositions();
      }
    })
    .on("end", function () {
      dragging = false;
      if (!reduceMotion) { sim.alphaTarget(0); }
      markPinned();
    });
  nodeSel.call(drag);

  nodeSel
    .on("click", function (event, n) { togglePin(n); showTip(n); })
    .on("mouseenter", function (event, n) { hoverNode = n.id; refresh(); showTip(n); })
    .on("mouseleave", function () { hoverNode = null; refresh(); hideTip(); })
    .on("focus", function (event, n) { hoverNode = n.id; refresh(); showTip(n); })
    .on("blur", function () { hoverNode = null; refresh(); hideTip(); })
    .on("keydown", function (event, n) {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        togglePin(n);
        showTip(n);
      } else if (event.key === "Escape") {
        setActive(null);
        hideTip();
      }
    });

  // Legend: the ten largest communities, each a button that highlights its nodes.
  var counts = d3.rollups(nodes, function (v) { return v.length; }, function (n) { return n.community; })
    .sort(function (a, b) { return b[1] - a[1] || a[0] - b[0]; });
  var legendList = d3.select("#wm-legend-list");
  var shown = counts.slice(0, 10);
  var legendRows = legendList.selectAll("li").data(shown).join("li").append("button")
    .attr("type", "button")
    .attr("class", "wm-row")
    .attr("aria-pressed", "false")
    .attr("aria-label", function (p) {
      return "Highlight " + communityName(p[0]) + ", " + p[1] + " nodes";
    })
    .on("mouseenter", function (event, p) { hoverComm = p[0]; refresh(); })
    .on("mouseleave", function () { hoverComm = null; refresh(); })
    .on("focus", function (event, p) { hoverComm = p[0]; refresh(); })
    .on("blur", function () { hoverComm = null; refresh(); })
    .on("click", function (event, p) {
      lockComm = lockComm === p[0] ? null : p[0];
      refresh();
      statusEl.textContent = lockComm === null ? "Community highlight cleared." : "Highlighting " + communityName(p[0]) + ".";
    });
  legendRows.each(function (p) {
    var btn = d3.select(this);
    btn.append("span").attr("class", "swatch").style("background", colour(p[0]));
    btn.append("span").text(communityName(p[0]) + " · " + p[1]);
  });
  if (counts.length > shown.length) {
    legendList.append("li").attr("class", "wm-more").text("+" + (counts.length - shown.length) + " more");
  }

  function centerOn(n) {
    var k = Math.max(currentK, 1.8);
    var t = d3.zoomIdentity.translate(width / 2 - k * n.x, height / 2 - k * n.y).scale(k);
    animated(svg).call(zoom.transform, t);
  }

  var input = document.getElementById("wm-search");
  function findNode(query) {
    var q = query.trim().toLowerCase();
    if (!q) {
      setActive(null);
      statusEl.textContent = "Type a label to search.";
      return;
    }
    var matches = nodes.filter(function (n) { return n.label.toLowerCase().indexOf(q) !== -1; });
    if (!matches.length) {
      setActive(null);
      statusEl.textContent = "No node matches that search.";
      return;
    }
    matches.sort(function (a, b) {
      var aStart = a.label.toLowerCase().indexOf(q) === 0 ? 0 : 1;
      var bStart = b.label.toLowerCase().indexOf(q) === 0 ? 0 : 1;
      return aStart - bStart || a.rank - b.rank;
    });
    var best = matches[0];
    setActive(best.id);
    centerOn(best);
    statusEl.textContent = "Showing " + best.label + " (" + matches.length + " match" + (matches.length === 1 ? "" : "es") + ").";
  }

  document.getElementById("wm-search-form").addEventListener("submit", function (event) {
    event.preventDefault();
    findNode(input.value);
  });
  input.addEventListener("keydown", function (event) {
    if (event.key === "Escape") {
      input.value = "";
      setActive(null);
      statusEl.textContent = "Search cleared.";
    }
  });
  document.addEventListener("keydown", function (event) {
    var tag = event.target && event.target.tagName;
    if (event.key === "/" && tag !== "INPUT") {
      event.preventDefault();
      input.focus();
    }
    if (event.key === "Escape" && (activeId !== null || lockComm !== null)) {
      activeId = null;
      lockComm = null;
      refresh();
      statusEl.textContent = "Highlight cleared.";
    }
  });

  document.getElementById("wm-fit").addEventListener("click", function () {
    fit(true);
    statusEl.textContent = "Fitted the whole map to view.";
  });
  document.getElementById("wm-in").addEventListener("click", function () {
    animated(svg).call(zoom.scaleBy, 1.4);
  });
  document.getElementById("wm-out").addEventListener("click", function () {
    animated(svg).call(zoom.scaleBy, 1 / 1.4);
  });
  document.getElementById("wm-unpin").addEventListener("click", function () {
    var released = 0;
    nodes.forEach(function (n) {
      if (n.fx != null) {
        n.fx = null;
        n.fy = null;
        released += 1;
      }
    });
    markPinned();
    reheat();
    statusEl.textContent = "Released " + released + " pinned node" + (released === 1 ? "" : "s") + ".";
  });

  var resizeTimer = null;
  window.addEventListener("resize", function () {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () {
      measure();
      svg.attr("viewBox", "0 0 " + width + " " + height);
      forceX.x(width / 2);
      forceY.y(height / 2);
      if (!reduceMotion) { reheat(); }
      else if (fitted) { fit(false); }
    }, 150);
  });
})();
</script>
</body>
</html>
"""


def export_d3blocks_html(graph: dict[str, Any], title: str = "Wisdom Map") -> str:
    """Render the graph as one self-contained interactive HTML document.

    Uses d3 v7 (ISC) from a pinned CDN URL with Subresource Integrity. The page
    CSP allows scripts only from that CDN and from one per-render nonce, and
    no other network requests. Node labels reach the page only as JSON data
    read through ``textContent``; they are never interpolated into markup.

    Args:
        graph: Dict with ``nodes`` and ``edges``. Nodes use ``id``, ``label``,
            ``type``, ``community`` and optional ``analytics.degree``; edges use
            ``source``, ``target`` and optional ``weight``.
        title: Page title. Callers may pass HTML-escaped text; it is unescaped
            once and then escaped once for the page, so it never double-escapes.

    Returns:
        HTML string. An empty graph yields a page with an empty-state message.
    """
    payload = _build_payload(graph or {}, title)
    nonce = secrets.token_urlsafe(16)
    return (
        _PAGE_TEMPLATE.replace("@@NONCE@@", nonce)
        .replace("@@TITLE@@", html.escape(payload["title"], quote=True))
        .replace("@@D3_URL@@", _D3_URL)
        .replace("@@SRI@@", _D3_SRI)
        .replace("@@DATA@@", _json_for_script(payload))
    )


if __name__ == "__main__":
    g = {
        "nodes": [
            {"id": "a", "label": "A", "type": "Concept"},
            {"id": "b", "label": "B", "type": "Concept"},
            {"id": "c", "label": "C", "type": "Concept"},
        ],
        "edges": [{"source": "a", "target": "b"}, {"source": "b", "target": "c"}],
    }
    enriched = enrich_graph(g)
    print("Enriched nodes:", enriched["nodes"])
