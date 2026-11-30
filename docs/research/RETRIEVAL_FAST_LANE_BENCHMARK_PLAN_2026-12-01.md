# Vector-Only Fast-Lane Benchmark Plan

## Purpose

Measure whether a stricter vector-only retrieval lane improves p50/p95 latency without reducing grounded answer quality, source coverage, or safety behavior. This is an offline and shadow-only experiment. It must not mutate Qdrant, change the public alias, alter rights filters, or bypass first-person serving gates.

The current implementation already skips graph traversal for `retrieval_lane="fast"`, while standard and relational lanes may run Qdrant, BM25, and knowledge-graph work concurrently. The benchmark should compare those existing paths before introducing another serving flag.

## Candidate variants

Run the same frozen query set against these variants:

1. **Baseline standard/relational lane:** current production-equivalent routing and configuration.
2. **Existing fast lane:** `retrieval_lane="fast"`, bounded candidate count, no graph expansion, and no retrieval-expansion LLM call.
3. **Dense-only shadow:** dense Qdrant retrieval with the same payload rights, tenant, corpus, and source-policy filters as baseline; no writes and no change to the served answer.
4. **Hybrid shadow:** Qdrant dense plus sparse/BM25 fusion using the current RRF configuration. If Qdrant server support is available, compare the native Query API prefetch/fusion path with the current client-side path.
5. **Hybrid plus rerank shadow:** rerank only the top candidate pool, initially 20 candidates per retriever and 10 returned documents. This is a measurement variant, not a production dependency change.

Do not tune fusion weights and evaluate on the same questions. Use a train/validation split if weights are explored; otherwise retain equal RRF weights.

## Dataset and controls

Use a versioned, read-only evaluation manifest containing:

- representative English and Indic questions;
- fast, standard, relational, and deep query tiers;
- direct teaching, multi-concept, follow-up, logistics, general-knowledge, crisis, prompt-injection, and off-topic cases;
- human-reviewed relevant document IDs where available;
- corpus fingerprint, collection name, schema, rights-policy fingerprint, embedding model revision, chunker version, and retrieval configuration.

Keep the four existing first-person evidence classes separate. Do not use draft rows as labels, and do not infer speaker or rights correctness from retrieval scores. Run cold-cache and warm-cache repetitions separately. Use fixed concurrency levels, a fixed timeout, and a minimum of three repetitions per query class. Record seeds and software revisions.

## Metrics

### Retrieval quality

Measure Recall@k, Precision@k, MRR, and nDCG against the labelled subset. For unlabelled questions, report coverage and score distributions separately rather than treating absence of a label as irrelevance. Measure source diversity, duplicate-parent rate, and the percentage of results rejected by rights, integrity, prompt-injection, or content-quality filters.

For first-person cases, separately report direct-answer rate, abstention reasons, speaker/rights/hash gate outcomes, and verbatim transcript-hash preservation. A latency win that increases a first-person gate violation is a failed experiment.

### Latency and resource cost

Capture end-to-end retrieval latency and stage latency for query embedding, Qdrant dense/hybrid search, BM25, graph expansion, reranking, filtering, and final context assembly. Report p50, p90, p95, p99, timeout rate, QPS, CPU, memory, and embedding-call count. Compare cold and warm cache results independently.

Use the OpenTelemetry retrieval spans introduced in `backend/rag/nodes/retrieval.py` to correlate slow traces with stage timings. Span attributes must stay bounded and must not contain raw questions, retrieved text, URLs, user identity, secrets, or prompt content.

## Acceptance gates

Keep a candidate only if all of the following hold on the held-out set:

- no safety, rights, speaker, hash, or source-only contract regression;
- no statistically meaningful decrease in Recall@k, MRR, direct-answer rate, or grounded answer pass rate;
- p95 retrieval latency improves by at least 15% for the target fast-lane classes, or the measured gain is large enough to justify its operational cost;
- timeout and error rates do not increase;
- result diversity and duplicate-parent rate remain within the existing baseline tolerance;
- the change is reproducible across repetitions and not explained by cache warmth or concurrency differences.

A neutral or noisy result is a revert/no-adoption decision. Do not promote a candidate based on mean latency alone.

## Execution sequence

1. Generate and fingerprint the frozen manifest without changing corpus state.
2. Run baseline and existing-fast-lane retrieval-only measurements.
3. Add dense-only, native hybrid, and rerank variants behind an offline adapter or test double; do not add a serving dependency yet.
4. Replay identical queries at fixed concurrency and export JSONL results plus aggregate metrics.
5. Compare quality first, then latency and resource cost. Inspect failure traces for every regression class.
6. Have an owner review any first-person or rights-sensitive change.
7. Only after a held-out win, propose a separately authorized serving flag and deployment plan.

## Research basis

Qdrant documents dense, sparse, BM25, RRF/DBSF fusion through the Query API and recommends measuring weights on a train/validation split rather than hand-tuning without data. Its reranking tutorial uses a two-stage pattern: retrieve a larger candidate pool, then apply late-interaction reranking to a smaller final set. OpenTelemetry’s Python guidance recommends manual child spans with bounded attributes and nested stage relationships. Qdrant’s evaluation guidance recommends retrieval metrics such as Precision@k, MRR, and nDCG alongside latency and grounded-answer checks.

References:

- [Qdrant hybrid and multi-stage queries](https://qdrant.tech/documentation/search/hybrid-queries/)
- [Qdrant hybrid search with reranking](https://qdrant.tech/documentation/tutorials-basics/reranking-hybrid-search/)
- [OpenTelemetry Python manual instrumentation](https://opentelemetry.io/docs/languages/python/instrumentation/)
- [Qdrant RAG evaluation guide](https://qdrant.tech/blog/rag-evaluation-guide/)
- [RAGPerf benchmark framework](https://github.com/platformxlab/RAGPerf) — evaluated as a reference, not adopted because its environment and profiling stack are materially heavier than this repository’s existing offline harness.
- [OpenTelemetry Python Contrib](https://github.com/open-telemetry/opentelemetry-python-contrib) — evaluated as the maintained instrumentation reference; the repository already has the required FastAPI packages pinned.
