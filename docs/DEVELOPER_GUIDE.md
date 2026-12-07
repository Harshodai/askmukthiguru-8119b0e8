# AskMukthiGuru — Developer Guide

> A complete, end-to-end onboarding document for new contributors.
> If you have just cloned this repo, read this top-to-bottom before changing anything.

---

## 1. What this project is

AskMukthiGuru is an AI spiritual companion grounded in the public teachings of
Sri Preethaji and Sri Krishnaji. It pairs a React/Vite/TypeScript frontend
(published through **Lovable**; backend on **Railway**) with a Python FastAPI backend
that runs a **12-layer** retrieval-augmented-generation (RAG) pipeline.

Current runtime defaults (updated 2026-08-01; see `AGENTS.md` for invariants):

- **LLM provider**: OpenRouter is the code default (`backend/app/config.py:71`,
  `llm_provider: str = "openrouter"`); Sarvam Cloud 30B and NIM stay selectable —
  set via `LLM_PROVIDER` env var.
- **Safety guardrails**: `GUARDRAILS_PROVIDER=lightweight` — 13 regex-based topic
  categories + prompt injection detection + emotional wellness redirects.
  NeMo Guardrails is available in `backend/guardrails/` but not the runtime default.
- **Hosting**: Railway.app (backend, via `backend/Dockerfile.railway`); Lovable
  (frontend build and publish; Vercel removed 2026-12-07). `docker-compose.prod.yml` is for self-hosted.
- **Target**: < 3 s TTFT, < 1 % hallucination rate (measured by eval harness).

> ⚠️ `docs/SPEC_DEV.md` describes the original v1 zero-budget / local-Ollama
> architecture. It is **historical only** — not the current production constraints.

### Guardrail providers (`backend/guardrails/`)

`GUARDRAILS_PROVIDER` selects the input-rail implementation (`chain.py`):

- **`lightweight`** (default) — 13 regex-based topic categories + prompt
  injection detection + emotional wellness redirects. No model downloads.
- **`llama_guard`** — `LlamaGuardHandler` (`llama_guard_handler.py`) wraps
  `meta-llama/Llama-Guard-3-1B` (gated repo, pinned commit
  `acf7aafa60f0410f8f42b1fa35e077d705892029`, resolved via the HF API
  2026-08-01; do not bump to a repo head), mapped across its 14 safety
  categories S1–S14; a `RejectionClassifierHandler` runs alongside it.
- **`rejection_classifier`** — `RejectionClassifierHandler`
  (`rejection_handler.py`) wraps `protectai/distilroberta-base-rejection-v1`
  (pinned commit `86520b5f35829cf9209a449e1716b56c70ddd802`) with
  `REJECTION_THRESHOLD = 0.85`, auto-selecting cuda/mps/cpu. Model weights are
  pre-baked into offline images by `scripts/download_models.py`.

Neither model-backed provider is the active default; they exist for evaluation
and self-hosted deployments where the ML rail is acceptable.

---

## 2. Architecture at a glance

```
┌──────────────┐   HTTPS    ┌───────────────────┐   SQL/RLS  ┌────────────────┐
│  React UI    │◄──────────►│ Lovable /  │◄──────────►│   Supabase     │
│ (Vite, TS)   │  auth +    │ Supabase Auth     │            │ Postgres + RLS │
└──────┬───────┘  realtime  └───────────────────┘            └────────────────┘
       │
       │ SSE  POST /api/chat/stream
       ▼
┌──────────────┐  HTTP/gRPC ┌────────────────┐   Bolt     ┌─────────────────┐
│  FastAPI     │◄──────────►│    Qdrant      │            │    Memgraph     │
│  (12-layer   │  vector    │ (89k+ vectors) │            │ (LightRAG KG)   │
│   RAG)       │  search    └────────────────┘            └─────────────────┘
└──────┬───────┘
       │  LLM completions (cloud)
       ▼
┌─────────────────────────────────────────────────────────┐
│  LLM Provider (one of):                                 │
│    Sarvam Cloud 30B  |  OpenRouter Llama  |  NIM API   │
└─────────────────────────────────────────────────────────┘
```

Three deployable surfaces:

| Surface           | Hosted on                   | Entry file                     |
| ----------------- | --------------------------- | ------------------------------ |
| End-user web app  | Lovable + Railway    | `src/main.tsx` → `src/App.tsx` |
| Admin console     | Same bundle, `/admin`       | `src/admin/layout/AdminShell`  |
| FastAPI backend   | Railway (`backend/Dockerfile.railway`) | `backend/app/main.py` |

---

## 3. Repository tour

```
.
├── src/                          ← React app
│   ├── pages/                    ← Routed pages (Index, Auth, Chat, Profile, …)
│   ├── components/
│   │   ├── chat/                 ← ChatInterface, ChatMessage, DailyTeaching, …
│   │   ├── meditation/           ← Serene Mind 4-step flow
│   │   ├── landing/              ← Hero, Footer, FloatingParticles
│   │   ├── common/               ← Providers (Theme, SereneMind, Reminder, …)
│   │   └── ui/                   ← shadcn/ui primitives
│   ├── admin/                    ← Self-contained admin console (lazy candidate)
│   ├── hooks/                    ← useProfile, useRequireAuth, speech, TTS, …
│   ├── lib/                      ← aiService, chatStorage, persistence, utils
│   ├── integrations/
│   │   ├── supabase/             ← Auto-generated Supabase client + types
│   │   └── lovable/              ← Supabase Auth client
│   └── test/                     ← Vitest specs
├── backend/                      ← Python FastAPI
│   ├── app/                      ← FastAPI app, config, DI, dashboards
│   ├── rag/                      ← LangGraph pipeline (graph, nodes, prompts)
│   ├── ingest/                   ← YouTube + image ingestion + RAPTOR indexing
│   ├── services/                 ← Ollama, Qdrant, embeddings, OCR, cache
│   ├── guardrails/               ← NeMo input/output rails
│   ├── routers/                  ← admin + feedback HTTP routers
│   └── tests/                    ← pytest suite
├── supabase/migrations/          ← All schema changes (timestamped SQL)
├── docs/                         ← This guide, ROADMAP, admin docs, etc.
├── chat-ui/  ingest-ui/          ← Standalone HTML utilities served by FastAPI
├── public/                       ← Static assets (favicon, robots.txt, sitemap)
├── README.md  SETUP.md  AGENTS.md  CLAUDE.md
└── package.json  vite.config.ts  tailwind.config.ts  tsconfig.json
```

---

## 4. Day-1 setup

### 4a. Frontend only

```bash
npm install
npm run dev          # http://localhost:8080
```

Set `VITE_SUPABASE_URL` and `VITE_SUPABASE_PUBLISHABLE_KEY` in `.env.local` (Lovable injects them on its builds).
Chat will fall back to placeholder responses unless `VITE_BACKEND_URL` points
at a running FastAPI backend.

### 4b. Full stack locally

```bash
# 1. Backend (in another terminal)
cd backend
cp .env.example .env                 # fill secrets: LLM_PROVIDER, SARVAM_API_KEY, etc.

# Start infrastructure containers (Qdrant, Memgraph, Redis)
bash ../scripts/docker-safe.sh docker compose up -d qdrant memgraph redis

# Run FastAPI on host (override docker hostnames for local)
export QDRANT_URL=http://localhost:6333 NEO4J_URI=bolt://localhost:7687 \
       REDIS_URL=redis://:${REDIS_PASSWORD}@localhost:6379/0
.venv/bin/uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# 2. Frontend
cp .env.example .env.local
# .env.local:
#   VITE_BACKEND_URL=http://localhost:8000
#   VITE_USE_NATIVE_OAUTH=true       # only if running outside browser hosting origin
npm install
npm run dev
```

> **Note**: Ollama is available as a fallback LLM provider (`LLM_PROVIDER=ollama`)
> for fully offline dev, but is not used in production. Cloud providers
> (Sarvam, OpenRouter, NIM) are the defaults.

## 4c. Package manager policy (single lockfile, P1-OPS-4)

- **Python**: `backend/requirements.txt` is the **only** dependency source — Docker
  (`uv pip install --system -r requirements.txt`), `pip-audit` CI, and `cache-warm`
  all install from it. `backend/uv.lock` was removed 2026-08-10 (nothing consumed
  it). Local dev may use `uv pip install -e ".[dev]"` (pyproject ranges) or
  `uv pip install -r requirements.txt` for prod parity — never reintroduce a
  second lockfile.
- **JS**: `package-lock.json` + npm are the **only** dependency track (declared via
  `"packageManager": "npm@10.9.8"` in `package.json`). All CI uses `npm ci`.
  Do not add `bun.lock`/`pnpm-lock.yaml` — `bun` is used only by the Claude-Mem
  background worker outside this repo.

OpenTelemetry traces are exported to Jaeger when `OTEL_ENABLED=true`:

```bash
OTEL_SERVICE_NAME=mukthiguru-backend
OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4317
OTEL_PYTHON_FASTAPI_EXCLUDED_URLS='^(?!.*\/api\/chat(?:\/stream)?(?:\?.*)?$).*'
OPENINFERENCE_HIDE_EMBEDDINGS_VECTORS=true
VITE_JAEGER_UI_URL=http://localhost:16686
```

Smoke check: open http://localhost:8000/docs, http://localhost:8080, and http://localhost:16686.

---

## 5. Authentication flow

```
User → /auth ──signup/signin──► Supabase Auth ──onAuthStateChange──► /chat
                  │
                  └──Google──► supabase.auth.signInWithOAuth('google')
                                  │
                                  └─ browser hosting origin → Google → callback → session
```

- **Email/password**: standard Supabase. Email confirmation **required** by
  default; users get a verification link.
- **Google**: configured in Supabase Auth; no client-ID setup needed.
- **Password reset**: `/reset-password` page handles the recovery hash and
  calls `supabase.auth.updateUser`.
- **Auth gate**: `useRequireAuth` hook wraps `ChatPage`; unauthenticated users
  are redirected to `/auth`.
- **Admin role**: stored in `public.user_roles` (never on `profiles`).
  `useAdminGuard` calls `has_role(auth.uid(), 'admin')` (SECURITY DEFINER RPC).

---

## 6. Chat request lifecycle

```
ChatInterface.handleSend()
   │
   ▼
sendMessageStreaming()  in src/lib/aiService.ts
   │
   │   POST  ${VITE_BACKEND_URL}/api/chat/stream
   │   body: { messages, user_message, meditation_step, session_id }
   ▼
FastAPI /api/chat/stream  (backend/app/main.py)
   │
   ▼
Normalize session_id ─► Load compact memory context
   │
   ▼
Input Rail (GUARDRAILS_PROVIDER=lightweight by default)
   │  13 regex topic categories + prompt injection + emotional wellness redirects.
   │  NeMo/LlamaGuard available in backend/guardrails/ but not the active default.
   │
   ▼
Depression Detector ─► 12-layer RAG pipeline
                              │
                              ▼
   intent_router → decompose → retrieve (Qdrant + Neo4j)
                              │
                              ▼
                    rerank (cross-encoder) → grade (CRAG ≤3×)
                              │
                              ▼
                    extract_hints → 3-Pass Generation:
                              │   Pass 1: inline citation verification
                              │   Pass 2: factually grounded draft
                              │   Pass 3: Guru voice tone adapter
                              ▼
                    CoVe verify → faithfulness gate
                              │
                              ▼
                       format_final_answer
                              │
                              ▼
                    Output Rail (lightweight regex)
   │
   │  SSE events:
   │     event: token            { text }
   │     event: thinking         { step, status }
   │     event: done             { intent, citations, meditation_step }
   ▼
Frontend yields StreamChunks → ChatInterface updates message
   - tokens append to current guru bubble (markdown-rendered)
   - "done" event sets citations and triggers Serene Mind if intent==='DISTRESS'
   - response cache keys include the selected language; language changes clear the in-memory frontend cache
   - Regenerate removes the last guru bubble and replays the existing user turn without appending a duplicate query
```

Memory notes:
- `ChatInterface` passes the active conversation id as `session_id` on both
  streaming and non-streaming calls.
- The backend semantic cache prefixes entries with preferred language. This is
  required so Telugu/Hindi/etc. responses never reuse an English cached answer.
- If the user selects an Indic output language but types English text, the
  backend keeps the user query in English and only translates the final answer
  back to the selected language.
- `backend/rag/memory.py` maps local non-UUID ids to deterministic UUIDs with
  `uuid5`, preserving browser continuity while satisfying Supabase UUID tables.
- The generated prompt treats memory as personalization and reference-resolution
  context only; spiritual facts must still come from retrieved teachings.

### Adding a serving pipeline module (plug-and-play, 2026-10-03)

Serving pipelines run as registry-dispatched modules **inside** the LangGraph
(`backend/rag/pipeline_registry.py`); the old builder-stage splice is gone. To add
a new serving pipeline:

1. Write an async node in `backend/rag/nodes/<name>.py` that returns a state
   update on claim (e.g. `{"<name>_result": PipelineResult}`) or `{}` to fall
   through — and fail open on any exception (bridge infra never fails chat).
2. Append one `PipelineModule(name, enabled, claims, route, priority)` entry to
   `PIPELINE_MODULES` (`general` stays last with `route=None`). `enabled()` is
   read **live per request**, so a kill-switch flip applies to the next request
   without recompiling any graph.
3. Wire the static topology once per strategy in `rag/graph_strategies.py`:
   `graph.add_node("<name>", node)`, add `"<name>"` to the START conditional
   path_map, and `graph.add_conditional_edges("<name>", after_edge)` where the
   after-edge returns `END` on claim or `parallel_start(state)` on fall-through.
4. If the module short-circuits the stage chain, unwrap its result to a
   top-level `PipelineResult` in `GraphStage` (the coalescer already round-trips
   that type via its serializer's type marker).
5. Prove it in `tests/test_pipeline_registry.py` — add, remove, disable, and
   claim/fall-through proofs are the acceptance bar.

Topology stays static and compiled once; only routing is dynamic (LangGraph
guidance: never build/compile a subgraph per request). Reference
implementation: `rag/nodes/first_person.py` + `tests/test_first_person_bridge.py`.

---

### Chat attachments and evidence boundary

The composer accepts documents, PDFs, images, audio, and video. It sends each file to `POST /api/chat/upload` as multipart form data rather than embedding bytes in JSON. The route enforces five files maximum, a 10 MB per-file cap, and a 50 MB combined cap; it returns bounded `attachment_context` plus extraction metadata. Extraction is ephemeral: text/OOXML/PDF extraction, OCR, and local Whisper transcription run in temporary files, which are deleted before the response, and no upload is written to the corpus, Second Brain, Qdrant, or Neo4j automatically.

The next `/api/chat` or `/api/chat/stream` request carries `attachment_context` as a separate field capped at 8,000 characters. `GraphStage` places it in `GraphState.attachment_context`; generation wraps it in an explicit untrusted-evidence fence and never treats it as personal memory. Cache reads/writes are bypassed for attachment-backed requests, and graph coalescing includes a bounded SHA-256 attachment digest. Unsupported or failed extraction produces a truthful metadata-only notice rather than inferred media content.

The MVP intentionally does not claim page-level PDF citations, frame-level video citations, malware scanning, resumable uploads, or durable file search. Those capabilities require a separate asynchronous artifact/index lifecycle and explicit user consent.

## 7. Daily Teaching lifecycle

```
Admin /admin/daily-teaching
   │  upload image (storage bucket: daily-teachings)
   │  insert row in public.daily_teachings (expires_at = now+24h)
   ▼
Postgres realtime publication: supabase_realtime
   │  INSERT broadcast to subscribed clients
   ▼
src/components/chat/DailyTeaching.tsx
   .channel('daily-teachings-feed').on('postgres_changes', INSERT, …)
   refetch latest active row, render banner
   dismiss state keyed by teaching id, so a fresh upload re-shows
```

RLS: anyone authenticated can `SELECT` rows where `expires_at > now()`; only
admins can `INSERT`/`DELETE`.

---

## 8. Database

Tables (all under `public`):

| Table                | Purpose                              | Owner        |
| -------------------- | ------------------------------------ | ------------ |
| `profiles`           | display name, avatar, language       | self         |
| `conversations`      | one per chat                         | self         |
| `chat_messages`      | turns (role, content, citations)     | self via FK  |
| `conversation_memories` | compact backend continuity summaries | backend service |
| `meditation_sessions`| Serene Mind tracking                 | self         |
| `daily_teachings`    | admin-uploaded card                  | admins       |
| `user_roles`         | role assignments (admin, …)          | admins       |

Schema changes go through `supabase/migrations/*.sql`. Never edit
`src/integrations/supabase/types.ts` — it is auto-generated.

---

## 9. Testing

```bash
npm test                       # Vitest unit tests
npm run lint                   # ESLint
cd backend && pytest -q        # backend unit tests
```

Add a test next to the file you change. Match `src/**/*.{test,spec}.{ts,tsx}`.

**The suite must never write to the live telemetry database.** `backend/.env` carries
real `SUPABASE_URL`/`SUPABASE_KEY`, so until 2026-11-12 every run inserted rows into
`public.corpus_gate_rejections` (one `-k` selection moved it 3,088 → 3,112; 23 rows carry
a pytest `MagicMock` in `gate_layer`). `app/telemetry_db.py::_get_client()` now returns
`None` under `PYTEST_CURRENT_TEST` unless `ALLOW_TELEMETRY_DB_IN_TESTS=1`. Tests that
assert persistence patch `_get_client` itself, which replaces the function holding the
guard, so a real assertion still works. A test that genuinely needs a database is an
integration test: opt in explicitly with `ALLOW_TELEMETRY_DB_IN_TESTS=1`, point it at a
scratch project, and prove the guard with a before/after row count around the run.

---

## 10. Deployment

- **Lovable**: publishes the Vite build; `VITE_*` come from the Lovable project settings.
- **Self-hosted Docker**:
  ```bash
  docker compose -f docker-compose.prod.yml up -d --build
  ```
  Reverse-proxy `/api/*` to FastAPI and serve the Vite build at root.

Railway deploys run `python start_railway.py`, which REQUIRES `FORWARDED_ALLOW_IPS` set to an explicit non-wildcard proxy allowlist (e.g. `10.0.0.0/8`) — startup fails by design when it is missing or `*`, because trusting a wildcard forwarded header would let any peer spoof a client IP past per-IP rate limiting. Docker compose runs plain uvicorn (`backend/Dockerfile`) and does not need it.

---

## 11. Production Benchmarking

The production-readiness harness lives under `backend/benchmarks/`.

```bash
# Full coordinated suite: HTTP ruthless benchmark + native faithfulness eval
python3 backend/benchmarks/run_all.py --endpoint http://localhost:8000

# Fast CLI/import check
python3 backend/benchmarks/run_all.py --help

# HTTP-only benchmark
python3 backend/benchmarks/ruthless_benchmark.py --endpoint http://localhost:8000
```

Reports are written to `backend/benchmarks/reports/`. The HTTP benchmark expects `/api/chat` to expose `faithfulness_score`, `relevancy_score`, `confidence_score`, `verification`, and `hallucination_flag` so the suite can score answer quality, trajectory-adjacent verification, citations, multi-turn retention, and performance without relying only on exact output matching.

Use `.venv/bin/python` or `backend/.venv/bin/python` for local verification. The macOS system Python 3.9 cannot import the backend because the project uses Python 3.10+ type syntax.

### Ops scripts — first-person calibration & speaker verification (2026-10-18)

**`backend/scripts/ops/gold_label_cli.py`** — keyboard gold-labelling CLI for the human calibration gate (target: 299 confident labels, 0 errors, which is what `evals/gold_set_v1/fit_threshold.py` requires before the first-person serving threshold may be fitted). Reads candidates from `.work/autoresearch_fp/to_label.jsonl`; optional AI hint labels from `.work/autoresearch_fp/labels.jsonl` are displayed as hints only and are NEVER written as gold. Appends gold rows (rater name + timestamp) to `gold_labels.jsonl` with a one-keypress label scheme: relevance `1/2/3` (unrelated / related-not-direct / direct answer), completeness `f/i`, risk flag `y/n`. `--order hard` (default) sorts AI-borderline items (relevance 2 / disagreement) to the front so the first labelling hour carries the most calibration value; `--status` prints progress + ETA. This tool is a **side-lane** hours-saver: the gold protocol itself is unchanged and lives in `evals/gold_set_v1/` (annotator CSV sheets, `score_gold.py` adjudication, `fit_threshold.py` with its 299-confident-zero-error gate).

**`backend/scripts/ops/batch_speaker_recheck.py`** — batch speaker-verification pass over unverified clips in a first-person Qdrant collection (default `first_person_v8`). Reuses the owner-validated 2026-10-11 strict criteria unchanged (`speaker_attribution.name_cluster` ECAPA centroid verdict **AND** per-window check with zero host(`O`)/abstain(`?`) windows overlapping the clip) — without the video's per-window speaker JSON evidence a clip never verifies. Modes: `unverified` (scroll unverified clips into a work list), `run` (ECAPA centroid scoring, resume-safe), `report` (aggregate outcomes), and `apply` (payload-only `set_payload speaker_verified=true` for clips passing BOTH criteria — read-only or payload-only; never reindexes). Runs host-side on the pilot venv (`~/mukthiguru_attribution_data/bakeoff_2026-09-25/venv`) because speechbrain + torch MPS live there; audio comes from `~/mukthiguru_attribution_data/audio_archive/wavs` (16k mono). Upstream reference: `~/mukthiguru_attribution_data/speaker_recheck_20261011/`.

### First-person ops tooling (2026-10-21)

**`backend/scripts/ops/audit_first_person_v10_strict.py`** — read-only strict audit of a live fp-context-v1 collection. Validates every payload against the strict pydantic contract (deterministic ids, clip hashes, `extra="forbid"`), re-checks the parent/child topology, joins every child to the archived ASR artifacts (`~/mukthiguru_attribution_data`) and re-derives the cited audio window from the word-timed transcripts. Run it **from the host**: it needs the attribution archive, and in-image it reports the ASR gates as unavailable rather than as failures. `backend/scripts/ops/capture_first_person_state.py` captures the read-only pre-mutation state (git, docker, env, Qdrant, file hashes). `scripts/ops/first_person_live_matrix.py` runs the live safety/correctness matrix against `/api/chat` and cross-checks every served citation against the stored span. `scripts/ops/first_person_final_verification.py` runs the verification commands and records their true exit codes.

**In-image ops imports.** `backend/scripts/` is **not** bind-mounted, so inside the runtime image `scripts.ops.*` resolves to the repo-root `scripts/` tree. `backend/docker-compose.yml` therefore mounts `backend/scripts` read-only at `/app/backend_scripts`, and any ops script that exists in both trees must be a **byte-identical copy** (pinned by `tests/test_repo_layout.py`), not a wrapper.

### First-person public-release ops tooling (2026-10-22)

**`backend/scripts/ops/rebuild_v10_asr_coordinates.py`** — read-only rebuild of the first-person v10 ASR word coordinates and citation audio windows from the immutable word-timed artifacts (`<attr-root>/<root>/transcripts_B/{video_id}.json`). Emits a **candidate** package plus a quarantine package; it has no Qdrant client and `--apply-to-qdrant` is refused with exit code 2. Run it from the **host** (it needs `~/mukthiguru_attribution_data`). Artifacts: `audits/evidence/public_release_phase3_*_2026-10-21.*`.

**`backend/scripts/ops/regenerate_v10_span_ecapa_verdicts.py`** — read-only regeneration of per-span ECAPA speaker evidence for the Phase-3 exact candidate. Slices audio **only** from `~/mukthiguru_attribution_data/audio_archive/wavs/{video_id}.wav` (the ASR-root `audio/` directories hold header-only stubs) and uses the candidate's rebuilt `[audio_start_ms, audio_end_ms]`. The guru references are built from the two human-confirmed anchor moments in `backend/scripts/ops/speaker_attribution.py::ANCHORS`, recomputed with a **pinned** ECAPA revision; the decision floors come from a held-out impostor set on a video-disjoint split. Output: one verdict row per span **keyed by `source_span_id`**, a calibration record and a summary — all new versioned files under `audits/evidence/public_release_phase2_*_2026-10-22.*`. It has **no Qdrant client and no write mode** (`--write-to-qdrant` exits 2) and never touches `speaker_verified`. Audio is read with the **standard library** `wave` module (every archived WAV is 16-bit PCM / mono / 16 kHz), so `soundfile` is **not** required; `torch` / `speechbrain` / `scikit-learn` are imported lazily, so the tool runs host-side (it needs the attribution archive and the HF model cache) and the app import graph never depends on them. Run `backend/scripts/ops/run_public_release_phase2_verification.sh` for the full command/exit-code transcript.

### First-person corpus reingestion & span-boundary tooling (2026-11-12)

Full command chain, stop conditions and the gated alias flip: `docs/REINGESTION_RUNBOOK_2026-11-12.md`.

**`backend/scripts/ops/build_fp_context_from_v9.py`** (byte-identical copy in `scripts/ops/`) — builds an fp-context-v1 candidate (parents + retrieval children) from a **legacy clip** collection. Three behaviours matter when you run it:

- **Span boundaries are repaired at ingest, not relaxed at serve time.** A span whose text has a boundary defect (`ingest/verbatim/boundaries.py::boundary_defects`) is snapped to whole sentences and written with `boundary_status=repaired` and linking `previous_span_id`/`next_span_id`; when no sentence boundary can be recovered it is quarantined as `incomplete_span_no_sentence_boundary` and recorded via `persist_corpus_gate_rejection` (X40). `validate_release_grade` flags `boundary_status_repaired_with_defects` — a repair that did not actually repair anything is a defect, never a pass.
- **`--dry-run` writes nothing.** Every rejection goes through one `record_rejection()` closure gated on `persist_rejections=apply_mode`; a preview reports what it *would* have written under `report["rejections_not_persisted"]`. Before 2026-11-12 the four quarantine paths inserted into `public.corpus_gate_rejections` regardless of the flag (3,088 unattributable rows from local previews).
- **`--transcripts-dir` resolves against the filesystem.** The default is `_default_transcripts_dir()`: `<repo>/transcripts`, then `<backend>/transcripts` (`/app/transcripts` in the image, where compose mounts `../transcripts`). A source-tree-relative default resolved to `/transcripts` inside the image and quarantined 665 of 1,801 points as `transcript_missing`.

**`backend/scripts/ops/audit_fp_context_span_boundaries.py`** (byte-identical copy in `scripts/ops/`) — read-only residue audit over a live collection or an exported points JSON: parent/child boundary status, fragment children, null boundaries, single-child parents, neighbour-link coverage, and a rights check. `--check` exits 1 on a blocker, so it can gate a promotion.

**`scripts/ops/collection_fingerprint.py`** — read-only fingerprint of the served Qdrant collection (`{points, ids_sha256}`) for a graded run's manifest. `graded_capture.py` hardcodes `collection_fingerprint: None`, and the report tool calls a null fingerprint an **invalid** run, so every capture was invalid by construction until this existed. `--write` refuses once a report exists (a fingerprint added after the fact proves nothing) and an unreachable collection exits **2** rather than writing `{points: 0}`. Runbook step and the pre/post equality check: `docs/runbooks/GRADED_7_RUNBOOK.md` §3.

**`scripts/ops/run_conversation_cases.py`** — drives `evals/first_person/conversation_cases_draft.jsonl` (24 rows / 30 turns, both the multi-turn `turns` shape and single-turn `question`) through `/api/chat`, one anonymous session per case, polling the job and honouring `retry-after`. Records route, grounding, abstain cause, citation video ids and latency — never the seeker's or the teacher's text. Dry run is the default; executing requires `--execute --i-have-logged-the-spend`. Every output row is stamped `draft_needs_owner_review` and the summary says it is not a pass/fail verdict: only a human can score a draft row.

**`scripts/ops/build_human_review_packets.py`** — assembles the five human-gate packets (clinician crisis copy, native-speaker sheet, helpline call verification, rights sign-off, gold labels, seeded served-answer sample) from repo data, with every decision column empty and source sha256s in `PROVENANCE.json`. Regenerate rather than hand-edit; a packet whose input columns changed no longer matches its recorded hash. Current packet set: `docs/reviews/2026-11-14-human-gates/README.md`.

`FIRST_PERSON_CORPUS_VERSION` is reporting-only (`route_metadata.corpus_version`); the retrieval result stays the primary source, so leaving it empty is correct unless an environment's payloads carry no version.

---

## 12. Troubleshooting

| Symptom                                           | Likely cause / fix                                                 |
| ------------------------------------------------- | ------------------------------------------------------------------ |
| Chat shows placeholder responses                  | `VITE_BACKEND_URL` empty; set in `.env.local`                       |
| `useLocation()` outside `<Router>`                | Component imports moved outside `BrowserRouter`; keep them inside  |
| OAuth pop-up does nothing                         | `VITE_USE_NATIVE_OAUTH=true` outside browser hosting origin; set to `false` |
| 404 on `/api/chat`                                | Backend not running; `docker compose logs -f backend`              |
| Daily Teaching not refreshing                     | Realtime publication missing; re-run the migration in §7           |
| Admin login succeeds but `/admin` redirects out   | User has no row in `user_roles` with role `admin`                   |
| Neo4j UI connection fails (`WebSocket failure`)    | Browser blocks unencrypted `bolt://` when Neo4j UI is served via HTTPS (Mixed Content). Connect using `bolt+s://` or `neo4j+s://` with SSL config, or access UI via plain HTTP (`http://`). Note that connecting to `localhost` inside the browser will connect to the client machine, not the docker host; use the actual server IP/hostname instead. |

---

## 13. Glossary

- **Stimulus RAG** — extract key hint phrases from retrieved docs before generation.
- **CRAG** — Corrective RAG; grade docs and rewrite query (≤ 3 loops).
- **Self-RAG** — LLM checks its own answer for faithfulness.
- **CoVe** — Chain of Verification; sub-questions to fact-check.
- **RAPTOR** — recursive clustering + summarization of chunks (2-level tree).
- **Beautiful State** — core teaching: state of calm, joy, connection.
- **Serene Mind** — 4-step guided meditation flow triggered by distress detection.

---

## 14. Where to look next

Paths below are relative to the repository root.

- `ROADMAP.md` — prioritized backlog of pain points and benchmark moves.
- `SETUP.md` — focused environment-variable reference.
- `docs/ARCHITECTURE.md` — deeper architectural rationale.
- `docs/admin/` — admin-console internals.
- `docs/plans/AMMA_BHAGAVAN_ONBOARDING_PLAN_2026-10-25.md` — proposal for onboarding a third teacher (when approved).

Welcome aboard. 🌅

---

## 14. Performance & SEO conventions

- **Lazy-load admin chunk.** All `/admin/*` pages are imported via `React.lazy` in
  `src/App.tsx`. End-user bundle never pulls them. Keep this pattern when
  adding new admin pages.
- **Per-route SEO.** Use `usePageMeta({ title, description, canonical })`
  from `src/hooks/usePageMeta.ts` at the top of every public page. The hook
  restores previous meta on unmount so SPA navigation never leaks stale
  titles to crawlers.
- **JSON-LD.** Site-wide `WebApplication` schema lives in `index.html`.
  Per-route schema (e.g. `Article` for teachings) should be added inside the
  page component using `<script type="application/ld+json">`.
- **Sitemap & robots.** `public/sitemap.xml` and `public/robots.txt` are
  static. Update sitemap when you add a new public route.

## 15. Local + hosted parity checklist

When you ship a feature, verify both surfaces:

## 16. macOS Sleep Prevention & Resumable Ingestion

When running large-scale ingestion pipelines (e.g. transcribing 20+ video playlists sequentially using local Apple Neural Engine accelerated Whisper), execution times can span several hours. macOS automatically suspends idle processes by default, interrupting transcription or database writing.

To prevent this programmatically without requiring manual configuration changes, the ingestion framework incorporates a monitored `caffeinate` subprocess:
```python
import subprocess
import os

# Spawns caffeinate bound to the Python process PID
caffeinate_proc = subprocess.Popen(["caffeinate", "-w", str(os.getpid())])
```
This forces the host system to maintain full CPU, disk, and network activity exactly for the lifespan of the parent ingestion process.

Additionally, the pipeline writes successful step signatures to `scripts/ingestion_state.json`. If execution is manually aborted or interrupted by network dropouts, running the script again will resume exactly where it left off, avoiding redundant compute.

## 17. Asynchronous Supabase Telemetry Sink & Custom Agent Skills

### Asynchronous Telemetry Sink
Observability events (queries, responses, retrieval events, spans, trigger events, and safety evaluations) are logged to Supabase via `SupabaseTelemetrySink` located in [telemetry_sink.py](file:///Users/harshodaikolluru/Public/askmukthiguru-8119b0e8/backend/app/telemetry_sink.py).
To ensure database inserts do not impact client response latencies or block the main event loop, all database writes are delegated to a thread pool executor:
```python
loop = asyncio.get_running_loop()
await loop.run_in_executor(None, do_inserts)
```
The sink reads `SUPABASE_SERVICE_ROLE_KEY` from the environment to perform safe, authenticated inserts.

## 18. Local Codebase Intelligence & Memory MCP Layer

To enable maximum agent productivity and completely offline codebase analysis, three custom Model Context Protocol (MCP) servers reside in the `mcp-servers/` directory.

### Architecture and Components

1. **Graphify (`mcp-servers/graphify`)**:
   - Python-based codebase graph indexing framework using Abstract Syntax Tree (AST) scanning.
   - Outputs a structural graph index in `graphify-out/graph.json`.
   - Exposes robust semantic graph and impact radius tools.

2. **Claude-Mem (`mcp-servers/claude-mem`)**:
   - TypeScript/Node memory server running on Bun.
   - Manages episodic and semantic memory context with a background SQLite worker service.

3. **CodeGraph (`mcp-servers/codegraph`)**:
   - TypeScript/Node AST query engine leveraging WASM-compiled tree-sitter grammars.
   - Initializes a fast SQLite FTS5 index under `.codegraph/`.

### Strict Developer Constraints

- **Node 22 LTS (Strict Requirement)**: CodeGraph leverages WASM-based tree-sitter bindings. Modern Node `25.x` has a critical JIT Zone allocation bug that will crash during grammar parsing. Ensure your environment links explicitly to Node 22 (e.g. `/opt/homebrew/opt/node@22/bin` on macOS).
- **Bun Installation**: The memory worker uses Bun's fast SQLite/ChromaDB native bindings and requires `bun` to be installed on the host (`/opt/homebrew/bin/bun`).
- **Worktree Accumulation**: Make sure to run `git worktree prune` and delete any locked temporary agent worktrees under `.claude/worktrees/agent-*` regularly to prevent local shell lag.

### Local and Global Integration

These servers are fully registered:
- **Local Codex/Antigravity IDE**: Defined in `.mcp.json` at the project root.
- **Global Claude CLI**: Registered in `~/.claude.json`.
- **Global Hermes Agent CLI**: Registered in `~/.hermes/config.yaml`.


## Local Dev Without Docker (Jul 31, 2026)

`backend/.env` ships docker-network hostnames. To run backend/tests on the host, export overrides first:

```bash
export QDRANT_URL=http://localhost:6333 NEO4J_URI=bolt://localhost:7687 \
  REDIS_URL=redis://:${REDIS_PASSWORD}@localhost:6379/0 SUPABASE_URL=http://127.0.0.1:54321
# backend on a non-default port (8000 may be taken by another Docker stack):
cd backend && .venv/bin/python -m uvicorn app.main:app --port 8001
# frontend, pointing at it:
VITE_BACKEND_URL=http://localhost:8001 npm run dev   # Playwright reuses this server
```

Infra: `make dev-up` starts qdrant+redis (`mukthiguru-*` containers); local Supabase via `npx supabase start`. Playwright auto-starts Vite but NOT the backend.

Gotchas: delete `backend/dotenv/` if present (shadows python-dotenv → `.env` silently ignored); never kill docker-proxy processes to free a port (engine restarts).
