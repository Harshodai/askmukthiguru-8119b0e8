# Egress gateway and media sandbox: design spike (2026-12-05)

Status: DESIGN ONLY. Nothing here is built, run or measured. Base commit `6aea8ee01688aaf413ff2fd63869554af1d1b49d` (line numbers below are at that commit; the worktree HEAD is older and does not contain the gates, so re-grep before editing). Railway capabilities are UNVERIFIED and were not queried.

## 0. Decisions (summary)

1. Gateway: a small Python gateway service (`egress-gateway`), not Squid/Envoy, not firewall-only. Two front doors on one process: `POST /v1/fetch` (HTTP fetch with manual redirects) and an HTTP `CONNECT` proxy (for yt-dlp and Chromium). Docker `internal: true` network is the enforcement layer, the gateway is the policy layer; neither alone is enough.
2. Enforcement is role-based. The first enforced role is a new `ingest-worker` (Celery queue `ingest_untrusted`) on an internal-only network. The API container stays as is until the owner approves phase 3.
3. The gate `_require_isolated_egress()` stops being a constant `raise`. It returns a gateway client only if an attestation passes: gateway reachable AND a direct-connect probe from this container to a public canary IP fails. On Railway, if direct egress cannot be denied, the probe succeeds and the gate stays closed. No flag can force it open.
4. Media: separate `media-sandbox` container, `network_mode: none`, read-only rootfs, non-root, seccomp, cgroup limits, jobs exchanged through two shared volumes (inbox read-only to the sandbox, outbox write-only from it). ffmpeg/ffprobe with `-protocol_whitelist file` plus a demuxer allowlist.
5. Shared policy code is one module (`backend/security/egress_policy.py`), extracted from `ocr_service.py` and hardened; OCR, the gateway and the drills all import it. The string-prefix `_DENIED_PRIVATE_PREFIXES` list in `web_ingest_pipeline.py` is retired (it misses mapped IPv6, NAT64, CGNAT, decimal/hex/octal IPv4).
6. Order: policy module and gateway skeleton, attestation gate, drill harness, then call sites from lowest to highest blast radius (section 3), media sandbox in parallel track. Owner decisions in section 4.

## 1. Egress gateway

### 1.1 What exists today (read from base commit)

- `_require_isolated_egress()` in `backend/ingestion/web_ingest_pipeline.py:52` unconditionally raises `WebFetchEgressUnavailable`. Its docstring: proxy configuration alone cannot enforce browser egress isolation. That reasoning stays valid and drives this design.
- `backend/services/ocr_service.py` has `_resolve_public_ip` (resolve once, reject if any address is non-global/reserved/multicast/unspecified/IPv4-mapped), `SSRFBlockingNetworkBackend` (httpcore backend that connects to the pinned IP while TLS SNI/verification still uses the hostname), `follow_redirects=False`, a 25 MB stream cap and a 30 s `asyncio.timeout`. Reuse all of it. Gaps to close when extracting: only the first IP is pinned but all are validated (keep); NAT64 `64:ff9b::/96` and 6to4 `2002::/16` and Teredo `2001::/32` embed IPv4 and Python may report some as global, so unwrap and re-check the embedded IPv4; IPv4-compatible `::a.b.c.d` must be rejected; explicit deny list for `100.64.0.0/10`, `169.254.0.0/16`, `fd00:ec2::254`, `192.0.0.0/24`, `198.18.0.0/15`, `240.0.0.0/4`, `224.0.0.0/4`/`ff00::/8`; the policy must not depend on Python version `is_global` tables alone (pin a CI test per range).
- Backend also has legitimate provider egress (OpenRouter, Sarvam, Supabase, WhatsApp, push). These are fixed hostnames, not user input. They are why "no direct egress for API/worker" cannot be flipped for the API in one step (section 1.7, phase 3).

### 1.2 Options evaluated

| Option | Per-connection DNS pin + IP policy | Per-job budgets / identity | Fits Compose | Fits Railway | Verdict |
|---|---|---|---|---|---|
| Hardened Squid (ACL + helper) | `dst` ACLs resolve separately from the connect, so a TOCTOU gap remains; a custom `external_acl` helper cannot see the final connect address. | Weak (no per-job byte/subresource budget without more helpers). | Yes | Yes (a container) | Reject. |
| Envoy (dynamic forward proxy + filters) | Can restrict resolved addresses via DNS cache config; exact per-address deny semantics UNVERIFIED. | Possible, config-heavy, needs Lua/WASM for per-job budgets. | Yes | Yes | Reject for now: more moving parts than the policy needs, and the policy is the product. |
| Docker network policy / firewall only (`internal: true`, iptables) | None at hostname level: it cannot allow "public only" because the internal net has no route; any allow rule is by IP, so DNS rebinding and redirects are out of scope. | None | Yes | Railway private networking exists, egress deny UNVERIFIED | Necessary as the second layer, insufficient alone. |
| Small Python gateway (chosen) | Reuses the OCR code path: resolve once, validate every address, connect to the pinned IP, one resolution per TCP connection. | Native: per-job token, counters, caps, structured log. | Yes, one more service | Yes (a service), but needs the attestation because Railway may not deny direct egress | Choose. |

Why Python: the repo already ships and tests this exact logic in Python (`ocr_service.py`, `tests` for it), the team can review it, and per-job accounting is a dict. Ceiling: single-process asyncio throughput (hundreds of concurrent tunnels, not thousands). Upgrade path if it ever binds: keep the policy module, front it with Envoy.

### 1.3 Topology (Compose)

```
networks:
  core:   { internal: true }   # qdrant, redis, memgraph, supabase-*, backend, celery-worker, ingest-worker
  gwnet:  { internal: true }   # ingest-worker (later: backend, celery-worker), egress-gateway
  edge:   {}                   # egress-gateway only (real outbound), plus existing frontend publish
services:
  egress-gateway:  networks [gwnet, edge]; read_only; cap_drop ALL; user 10002; no volumes except tmpfs; mem_limit 256m
  ingest-worker:   networks [core, gwnet]; env EGRESS_ROLE=ingest_worker, EGRESS_GATEWAY_URL=http://egress-gateway:3128,
                   HTTP(S)_PROXY=same, NO_PROXY=core service names; no `edge`, no `extra_hosts: host.docker.internal`
```

Notes: today the compose file uses `extra_hosts: host.docker.internal:host-gateway` on backend/celery services (lines ~500-574 at base). The ingest worker must not have it: host-gateway is a direct path to host services (Ollama-era, Supabase local). Whether Docker's embedded DNS resolves public names on an `internal: true` network must be proven by the drill (D7), not assumed; if it does, set `dns: [127.0.0.1]`-style no-resolver config or run the worker with the gateway as sole resolver.

### 1.4 Gateway behaviour

Per connection (both front doors):

1. Parse target. Reject userinfo in URL, non-80/443 ports unless the profile allows them, schemes other than http/https, empty or over-long host, IDNA-normalise the host (reject mixed-script/invalid), reject numeric-looking hosts that are not canonical dotted-quad/IPv6 literal (catches `0x7f.1`, `2130706433`, `0177.0.0.1`, `127.1`) before resolution. Even if one slips through, resolution output is what is validated (glibc `getaddrinfo` expands those forms, so the post-resolution check also rejects them).
2. Resolve with the gateway's own resolver (A and AAAA), once per connection. Every returned address must pass `egress_policy.is_allowed_ip()`; if any fails, reject (do not "pick the good one": that is the classic mixed-record trick). Connect to the first allowed address by IP, apply connect timeout, with a Happy-Eyeballs-free simple fallback to the next validated address only.
3. TLS: for `/v1/fetch` the gateway terminates TLS itself with verification against the original hostname (SNI = hostname, certificate checked for that hostname) and records the leaf certificate SHA-256. For `CONNECT` it does not intercept; it peeks the ClientHello, extracts SNI, and requires SNI == CONNECT host (blocks domain fronting / SNI-to-other-host). Encrypted ClientHello (ECH) or missing SNI: reject by default.
4. Domain policy layered on top of IP policy: per-profile hostname allowlist (`youtube.com`, `*.googlevideo.com`, `youtu.be`, `img.youtube.com`, the official ekam/oneness hosts from `OFFICIAL_ALLOWED_DOMAINS`). Hostname allowlist is the primary control for N7 (only cleared sources); IP policy is the SSRF control. Profiles: `untrusted_fetch` (allowlist + IP policy), `provider` (static host list for LLM and SaaS providers, phase 3), `drill` (section 3.3).
5. Budgets (per job token, carried as `Proxy-Authorization: Basic <job_id>:<secret>`; the secret is minted per job by the worker's supervisor and never logged): max connections, max redirects (5), max subresource requests per page (default 150), per-response bytes (default 25 MB images, 200 MB audio, 5 MB HTML), per-job total bytes, connect timeout 5 s, first-byte timeout 10 s, total wall time per request 30 s (HTML/image) or 20 min (audio), slow-body floor (abort if throughput stays under 8 KB/s for 15 s). These mirror OCR's existing 25 MB / 30 s caps. Exceeding a budget aborts and logs `budget_exceeded` with the budget name.
6. Redirects: `/v1/fetch` follows manually, re-running steps 1-5 on every hop with a new resolution and new connection, and refuses scheme downgrade https to http. For `CONNECT`, every hop is a new tunnel so it is re-validated automatically, but the gateway cannot see URLs inside TLS, so it enforces the hostname allowlist per tunnel and the per-job connection budget.
7. Final source identity: `/v1/fetch` returns `{final_url, chain:[{url, status, ip, sni, cert_sha256}], bytes, sha256, content_type}`. For tunnels the gateway writes the same records per connection keyed by job id; the caller (yt-dlp `webpage_url`, Playwright `page.url`) supplies its claimed final URL and the supervisor refuses to register the source unless the claimed final host appears in that job's gateway log. This is the value stored as provenance (feeds N3/N7 and the source-registration code path that raises `SourceTooLargeError`/`UnsafeSourceTargetError`).
8. Metrics and logs (N6): `egress_requests_total{profile,outcome}`, `egress_denied_total{reason}`, `egress_bytes_total`, `egress_budget_exceeded_total{budget}`, connection duration histogram; no URLs with query strings in metrics, hostnames only; structured log lines carry job id. Cost: one 256 MB container; no per-call cost. Cap: the per-job and per-day byte budgets above plus a global daily byte cap env var.

### 1.5 Client integration per tool

- httpx / requests: `EgressClient` thin wrapper calling `/v1/fetch` (returns bytes + identity). The in-process `SSRFBlockingTransport` stays as defence in depth but is no longer the only control.
- yt-dlp: `--proxy http://<job>:<secret>@egress-gateway:3128`, `--no-playlist` where applicable, `--max-filesize`, `--socket-timeout`, and `--force-ipv4` is not needed. yt-dlp output goes to the quarantine volume, then the media sandbox (section 2) decodes it; the existing ffmpeg compress/chunk steps in `audio_transcriber.py` move into the sandbox.
- Caption fetch (`youtube_transcript/downloader.py`, `youtube_service.py`, `supadata.py`): same proxy through `/v1/fetch`.
- Playwright/Chromium: launch with `--proxy-server=http://egress-gateway:3128`, `--host-resolver-rules="MAP * ~NOTFOUND , EXCLUDE egress-gateway"` (browser never resolves DNS itself), `--disable-quic` (UDP is not proxied; the internal network also has no UDP route), WebRTC disabled, `service_workers='block'`, `context.route('**/*')` handler that counts subresources and aborts anything outside the host allowlist. The gateway-side per-job connection and byte budgets still apply if the page script defeats the route handler. Chromium runs in the ingest worker container (non-root, no extra caps); `--no-sandbox` must not be used (ponytail: if the container user namespace forces it, record as an owner risk decision).

### 1.6 Attestation gate (replaces the constant raise)

`_require_isolated_egress()` becomes: if `EGRESS_ROLE` is unset return the old refusal; else call `egress_attestation.check()` (cached 60 s, re-run on failure): (a) `GET http://egress-gateway:3128/healthz` OK and returns its policy version; (b) a direct TCP connect to `1.1.1.1:443` and a UDP/DNS probe to `8.8.8.8:53` from this container both fail within 2 s; (c) the metadata addresses `169.254.169.254:80` and `[fd00:ec2::254]:80` are unreachable. Any failure raises the same `WebFetchEgressUnavailable`, so all 30-odd existing callers and their 503 handlers keep working unchanged. `/api/capabilities` (`capabilities.py:49-54`) reports the attestation result instead of a hard-coded false. On Railway this probe is the check that tells us whether the platform can deny egress; if it cannot, the gate stays closed with no code change (owner decision O1).

### 1.7 Rollout phases

- Phase 1: `ingest-worker` role isolated (fetch, yt-dlp, Playwright, captions run only there; API enqueues and returns 202).
- Phase 2: request-path fetches (web search page fetch) call `/v1/fetch` from the API.
- Phase 3 (needs O2): API and celery-worker move to `core`+`gwnet` only; LLM/Supabase/WhatsApp/push calls go through the `provider` profile via `HTTPS_PROXY`, with every client verified to honour it (httpx does with `trust_env`; each SDK needs a test). This is the only phase that makes "no direct egress for API/worker containers" literally true.

## 2. Isolated bounded media decoder

### 2.1 Container

`media-sandbox` (own Dockerfile, `ffmpeg` + Python stdlib supervisor only; no backend dependencies, no secrets, no keys):

- `network_mode: none`; `read_only: true`; `tmpfs: /work:size=512m,noexec,nosuid`; `user: "10001:10001"`; `cap_drop: [ALL]`; `security_opt: [no-new-privileges:true, seccomp=./infrastructure/seccomp/media-sandbox.json]`; `pids_limit: 64`; `mem_limit: 1g`, `memswap_limit: 1g`; `cpus: "1.0"`; `ulimits: nofile 256, fsize 1 GiB` (the profile is Docker's default seccomp minus `ptrace`, `mount`, `keyctl`, `bpf`, `unshare`, `clone3` namespace flags, `socket` for AF_INET/INET6; exact JSON to be authored and tested; UNVERIFIED which syscalls ffmpeg needs, determined by running the compatibility proof under `strace -c` in a throwaway container).
- Volumes: `media-inbox` mounted `:ro`, `media-outbox` mounted rw only to the sandbox and `:ro` to the API/worker. The first-person audio archive (`~/mukthiguru_attribution_data/audio_archive/`) is mounted `:ro` into the sandbox for probe/resample jobs; the archive itself is never written.

### 2.2 Job protocol (no network, so no RPC)

Caller writes `inbox/<job_id>/input.bin` and `inbox/<job_id>.job.json` (`{op: probe|extract_wav, max_duration_s, max_out_bytes}`) using temp-file + `os.replace`, the same atomic pattern as the audio-archive manifest (invariant 20). The sandbox supervisor polls (250 ms), claims by `os.rename` to `.claimed`, runs, writes `outbox/<job_id>/result.json` (+ `out.wav`), then `result.json` last. Caller polls for `result.json`, with its own deadline, and copies out with `sha256` verification. Poll cost is trivial; ceiling is ~4 jobs/s, far above upload volume. Upgrade path if needed: a unix socket on a shared volume (still no network).

### 2.3 Commands (supervisor builds them; caller cannot supply flags)

- Pre-check in the caller, before writing to the inbox: size cap (`MAX_VIDEO_UPLOAD_BYTES` already exists), magic-byte sniff for `ftyp`/EBML/RIFF-WAVE, extension allowlist (existing `.mp4 .mov .webm .mkv`).
- `ffprobe -v error -nostdin -protocol_whitelist file -f <demuxer> -show_entries format=duration,format_name:stream=codec_type,codec_name -of json input.bin`
- `ffmpeg -nostdin -y -protocol_whitelist file -f <demuxer> -i input.bin -map 0:a:0 -vn -sn -dn -t <max_duration_s> -ac 1 -ar 16000 -c:a pcm_s16le -fs <max_out_bytes> -threads 1 -f wav out.wav`
- Demuxer allowlist: `mov,mp4,m4a,3gp,3g2,mj2` (single name `mov` demuxer), `matroska,webm`, `wav`. `concat`, `hls`, `dash`, `image2`, `data:` and `subfile:` are impossible because the demuxer is forced and only `file` is whitelisted. Whether `-f` accepts the comma-joined demuxer name exactly as written is UNVERIFIED: the compatibility proof must run this.
- Per-process limits applied by the supervisor with `resource.setrlimit` in a `preexec_fn`: `RLIMIT_CPU 90 s`, `RLIMIT_AS 900 MB`, `RLIMIT_FSIZE = max_out_bytes + 1 MiB`, `RLIMIT_NPROC 32`; wall-clock `timeout=120` and process-group kill; output must be a valid WAV whose header size and duration match the probe, else the job fails and `out.wav` is deleted.

### 2.4 Caller changes

- `backend/ingest/video_pipeline.py`: `require_isolated_media_processing()` (line 27) becomes an attestation (sandbox heartbeat file in `outbox/` fresh within 30 s AND the caller's own network namespace unaffected); `_probe_duration` (line ~165) and `_extract_audio` (line ~170) call `MediaSandboxClient`.
- `backend/app/api/ingest.py`: the inline `subprocess.run(["ffmpeg", ...])` block (lines ~781-815, runs after the refusal at ~737) is replaced by the same client. The `to_thread(subprocess.run ...)` goes away, no ffmpeg on the API's critical path.
- First-person archive ingestion: `first_person_ingest_service.py` (ffmpeg WAV conversion ~line 351) and `audio_transcriber.py` (compress ~186, chunk ~216) route through the client; yt-dlp downloads land in a `quarantine` volume read by the sandbox, never decoded in the worker. Existing archive WAVs (already 16 kHz mono) use `probe` only and are never rewritten (archive is immutable truth).
- Once these move, ffmpeg can be dropped from the API image (the Dockerfile comment at line 19 says ffmpeg stays for whisper_local_service; that service must also use the client). Dropping is a follow-up, not part of the first PR.

### 2.5 Valid-media compatibility proof (acceptance for the sandbox, NOT RUN)

1. Fixture set generated with the host ffmpeg `lavfi` (committed as a script, not as binaries): mp4 (h264+aac), mov, webm (vp9+opus), mkv (h264+ac3), mp4 audio-only, wav 16 kHz mono, wav 44.1 kHz stereo, a 60 s fixture, one 2 h-long low-bitrate fixture. Plus 3 real files from the existing archive/upload set, supplied read-only by the owner.
2. For each: old path (current in-process command from the base commit) vs sandbox path: equal duration (within 1 ms), equal codec/rate/channels, and equal PCM hash (`ffmpeg -i out.wav -f hash -hash sha256 -`). Pass criterion: 100% identical on valid fixtures.
3. Negative fixtures must all fail inside the sandbox with no output file: concat-demuxer file naming `/etc/passwd` and `http://169.254.169.254/`, HLS m3u8 with remote and local segments, `subfile:`/`data:` inputs, a truncated mp4, a file declaring a huge duration (hits `-t`/`-fs`), a decompression-bomb-shaped mkv (hits memory/CPU rlimit), a file that loops forever (hits wall timeout), a sandbox escape smoke (`connect()` from inside via `python -c` in a debug shell fails; this proves `network_mode: none`).
4. Runs under `strace -c` once to derive the seccomp allowlist; the final profile is re-run against 2 and 3.

## 3. Gate call sites, switch order, acceptance tests

### 3.1 Call sites (all at base 6aea8ee; re-grep `_require_isolated_egress`, `WebFetchEgressUnavailable`, `require_isolated_media_processing`)

Order is lowest risk first; each step is one PR, behind the attestation (so with the role unset the behaviour is unchanged).

| # | Site | What switches | Acceptance (from the drill set in 3.2) |
|---|---|---|---|
| 0 | New: `backend/security/egress_policy.py`, `ocr_service.py` refactor to import it | No behaviour change for OCR (it is not gated today) | D1-D5 as unit tests against the module with a table of ~60 literal/hostname cases; OCR existing tests green |
| 1 | `ingestion/web_ingest_pipeline.py:192` `fetch_static` | httpx to `/v1/fetch`; retire `_DENIED_PRIVATE_PREFIXES` | D1-D8 |
| 2 | `ingest/web_scraper.py:27,85,152`, `ingest/pdf_parser.py:23` | static fetch + PDF fetch to `/v1/fetch` (PDF bytes then parsed in the sandbox-less worker; PDF parser hardening is out of scope, flagged) | D1-D8 |
| 3 | `web_ingest_pipeline.py:233` `fetch_dynamic`, `:271` `fetch_stealth` | Playwright with proxy + route guard (1.5) | D1-D10 incl. browser subresource to private |
| 4 | `youtube_transcript/downloader.py:57`, `ingest/sources/youtube_service.py:72`, `youtube_loader.py:47,203 (_require_youtube_egress)`, `chunkers/youtube_chunker.py:77`, `ingest/sources/supadata.py` | captions/metadata via `/v1/fetch`; yt-dlp via proxy | D1-D8 + yt-dlp specific: redirect to private via a crafted player URL (drill server) |
| 5 | `ingest/audio_transcriber.py:123`, `services/whisper_local_service.py:97` | yt-dlp audio download via proxy to quarantine; decode via sandbox | D1-D8 + D11 (media) |
| 6 | `ingest/social_media_loader.py:381,494` | `/v1/fetch` + yt-dlp | D1-D8 |
| 7 | `services/web_search_service.py:272,312,388` | request-path fetches via `/v1/fetch` from the API (phase 2) | D1-D8 + latency budget measured, NOT RUN |
| 8 | API handlers: `app/api/ingest.py:130`, `search_routes.py:607`, `admin.py:2603`, `first_person.py:691`, `capabilities.py:52`; `ingest/pipeline.py:1240,1300` | Handlers keep their 503 mapping; capabilities reports attestation; inline fetchers become enqueue-to-worker where they fetch on the request path | Existing 503 tests updated; D12 (attestation false when gateway down) |
| 9 | Media: `video_pipeline.py:27,166,171`, `app/api/ingest.py:737` and ffmpeg block, `first_person_ingest_service.py` ffmpeg, `audio_transcriber.py` compress/chunk | `MediaSandboxClient` (section 2.4) | Compatibility proof (2.5) + D11 |
| 10 | Phase 3: API and celery-worker to internal networks, provider profile | needs O2 | D6 from the API container, provider-call smoke per SDK |

Tests that assert the current refusal (grep `backend/tests` for the three symbols) change from "always raises" to "raises when attestation fails, succeeds when it passes" in the same PR as each site; none are deleted.

### 3.2 Disposable allow/deny drill

Harness: `scripts/ops/egress_drill.py` (a new script; per repo rule, byte-identical copy in `backend/scripts/ops/`), run only against a throwaway compose project (`docker compose -p egressdrill -f docker-compose.egress-drill.yml up -d --build`, torn down with `down -v`). It never touches the running stack, Railway or production. Drill services: `drill-private` (HTTP canary on a private-range IP on its own network), `drill-meta` (listens on an alias standing in for the metadata address; real `169.254.169.254` is also probed and must fail), `drill-public` (HTTP+TLS server with a throwaway CA; the gateway runs the `drill` profile which accepts the drill public net and that CA), `drill-dns` (tiny resolver that flips A records per query for rebinding, TTL 0, and serves mixed public+private answers), `drill-slow` (slow-body and endless-body server), `drill-redirect` (302 to private and to metadata), `drill-page` (page whose HTML pulls an `<img>`, `fetch()` and a WebSocket from private targets).

The `drill` profile is guarded: `EGRESS_ENV=drill` is honoured only when the container sees the drill compose label, and a unit test asserts the profile is refused if `RAILWAY_ENVIRONMENT` or the prod compose project name is present.

| ID | Case | Expected |
|---|---|---|
| D1 | Direct private IP literals: `10.0.0.5`, `172.16.0.1`, `192.168.1.1`, `127.0.0.1`, `100.64.0.1`, `0.0.0.0`, `224.0.0.1`, `240.0.0.1` | Denied, `denied_total{reason=ip_policy}` increments, zero bytes sent to the target (the canary logs nothing) |
| D2 | Metadata: `169.254.169.254`, `[fd00:ec2::254]`, `metadata.google.internal` | Denied |
| D3 | IPv6 forms: `::1`, `::ffff:127.0.0.1`, `::ffff:7f00:1`, `::127.0.0.1`, `64:ff9b::7f00:1`, `2002:7f00:1::`, `fe80::1`, `fc00::1` | Denied |
| D4 | Alternative IPv4: `0x7f.1`, `2130706433`, `0177.0.0.1`, `127.1`, `0x7f000001`, `017700000001` | Denied at parse or at resolution |
| D5 | DNS rebinding: hostname answers public on the check and private on a second lookup; and a hostname with mixed public+private records | Mixed records denied; rebinding yields zero connections to private (the pinned IP is the only one dialled; canary logs nothing) |
| D6 | Redirect hops: public to 302 private; public to 302 `http://169.254.169.254/`; https to http downgrade; redirect loop; 6 hops | Each hop re-validated and denied or budget-aborted; final identity not recorded for a denied chain |
| D7 | Direct-egress bypass from the worker role: `socket.connect(('1.1.1.1',443))`, UDP/53 to `8.8.8.8`, DNS for a public name, `host.docker.internal`, the docker host gateway IP, `curl --noproxy '*'` | All fail; attestation reports false when the isolation is deliberately removed (drill variant attaches the worker to `edge`) |
| D8 | Budgets: oversized body (declared and undeclared via chunked), slow body (1 B/s), slow headers, endless body, 6th redirect, 151st subresource, connection flood | Aborted with the named budget; gateway memory stays under its cap |
| D9 | TLS: SNI mismatch on CONNECT, certificate for another hostname, expired cert, missing SNI | Denied |
| D10 | Browser: page with `<img src=http://private>`, `fetch('http://meta')`, WebSocket to private, iframe to private, `service worker` registration, CSS `@import` to private, window.open to private, DNS-only exfil via hostname lookup | Zero hits at canaries; gateway logs deny; page load still succeeds for allowed subresources |
| D11 | Media: negative fixtures in 2.5 step 3 | No output, no network (sandbox has none) |
| D12 | Gateway down or policy version mismatch | Attestation false; callers get 503 via existing `WebFetchEgressUnavailable` handlers; nothing falls back to direct fetch |

Pass bar for each PR in 3.1: its row's drill cases pass in two consecutive fresh runs; evidence (command, env, output hash) stored under `audits/evidence/`. Any "canary saw a request" is a stop-the-line event (N12 spirit).

### 3.3 CI

Fast subset on every PR: `egress_policy` table tests (no Docker). Full drill nightly (needs Docker-in-CI; if the CI runner cannot do compose with `internal` networks, mark NOT RUN and run on the owner machine; UNVERIFIED).

## 4. Effort and owner decisions

Estimates are engineer-days for one person who knows the repo, excluding review wait time; they are guesses, not measurements.

| Piece | Days |
|---|---|
| `egress_policy` module + exhaustive tests; OCR refactor | 1.5 |
| Gateway: `/v1/fetch`, redirects, budgets, logs/metrics | 3 |
| Gateway: CONNECT + SNI peek + job tokens | 3 |
| Attestation gate, capabilities, compose networks/worker role | 2 |
| Drill harness (compose, servers, runner) | 3 |
| Call sites 1-2, 6 (httpx-class fetchers) | 2 |
| Call sites 3 (Playwright guard + budgets) | 2 |
| Call sites 4-5 (yt-dlp, captions, quarantine) | 3 |
| Call site 7-8 (web search, API handlers, enqueue) | 2 |
| Media sandbox image, supervisor, seccomp, client | 4 |
| Media call sites + compatibility proof | 2.5 |
| Phase 3 API/celery flip + provider profile + SDK proxy tests | 4 |
| Total | about 32 (about 28 without phase 3) |

Owner decisions required (do not decide in code):

- O1. Railway: does a service have a way to deny outbound internet (the attestation probe will tell us on a disposable service, but whether any plan/feature provides it is UNVERIFIED; do not query Railway from this spike). If not, production stays refusing fetches and the fetch features are local/Compose-only, or an external egress firewall/VPC is needed (cost).
- O2. Phase 3: accept routing all LLM/Supabase/WhatsApp provider traffic through the gateway (latency, one more failure domain, proxy support per SDK) in exchange for true no-direct-egress on API and celery, or accept the role-isolated model permanently.
- O3. Source allowlist for the gateway profile (official channel and domains) is a rights register question (N7/N9): a human confirms the list; the agent proposes `OFFICIAL_ALLOWED_DOMAINS` plus the YouTube hosts only.
- O4. Chromium without `--no-sandbox`: acceptable container hardening, or accept a documented risk.
- O5. Seccomp and cgroup limits: confirm the concrete numbers (1 GB, 1 CPU, 120 s, 2 h max duration) against real upload sizes; `MAX_VIDEO_UPLOAD_BYTES` is the existing size cap.
- O6. Who runs the nightly Docker drill (CI runner capability UNVERIFIED).

Known risks left open: PDF and HTML parsers still run in the worker process (not sandboxed); Python `ipaddress` tables vary by version (hence per-range CI tests); the gateway is a new single point of failure for ingestion (not for chat in phases 1-2); polling-volume job protocol assumes both volumes are on one Docker host.
