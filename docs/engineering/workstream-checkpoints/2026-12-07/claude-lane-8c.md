# Lane 8c: graph scope and offsets (Astra finding 8 graph part; rows 26.2.3, 26.1.9 offsets)

Changed: rag/kg_expansion.py, services/graphrag_fusion.py (positional param dict -> kwargs), scripts/ops/build_teaching_unit_graph.py (+ scripts/ops copy), config/teaching_unit_graph_queries.json, new tests: tests/test_tu_offset_canonical_parity.py, tests/integration/test_graph_scope_walk_and_offsets_disposable.py + run_graph_scope_walk_and_offsets_disposable.sh. Graph-route work already in tree (unit tests tests/test_graph_scope_all_paths.py, 14 pass): kg.py, ontology_exporter, ontology_rag, memgraph_community_service, kg_algorithms, rag/nodes/*, federated_engine.

Evidence: disposable Memgraph run (41 passed, 0 skipped): 2-hop walk stops at cross-tenant/cross-corpus/withdrawn/unreviewed intermediates and cross-tenant edge; no scope -> []; TU node offsets equal canonical span (start_ms/end_ms/start_char/end_char/word). Graph data is synthetic.

Open: TU builder writes no tenant_id/corpus_id on nodes/edges, so a builder-built graph returns nothing from the scoped TU expansion (fails closed); needs a tenant/corpus decision for shared TUTopic/TUConcept nodes. 428 word divergences and 68-asset decision untouched.
