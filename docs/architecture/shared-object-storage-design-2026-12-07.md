# Shared object storage for PDF source bytes (OPEN-ENG-15, with OPEN-ENG-03)

Status: DESIGN ONLY. Nothing here is built or provisioned. Hosted provisioning is blocked on
OPEN-HUM-07 (owner authorization for changes to the Railway `production` environment).

## Problem

`register_pdf_upload` publishes PDF bytes to `CANONICAL_PDF_STORAGE_DIR` as a content-addressed,
immutable file, `<tenant>/<sha[:2]>/<sha>.pdf`, before the database transaction. That directory is
local to the process that received the upload. On Railway a volume attaches to one service, so the
app, the Celery worker and any second replica cannot share a directory. A worker that must re-read a
registered PDF (re-parse, page-locator rebuild, export, tenant erasure) cannot see the app's file.

## Decision (recommended)

Put the same content-addressed objects in a private S3-compatible bucket, behind a small port with
two adapters:

| Adapter | Used for | Why |
| --- | --- | --- |
| `LocalDirObjectStore` (today's code, moved behind the port) | dev, tests, the existing disposable drills | no new dependency, byte-identical behaviour |
| `S3ObjectStore` | hosted | one store visible to app and worker |

Bucket provider: a Railway Bucket in the same project (S3 API, private), because it keeps bytes,
credentials and billing with the services that use them. Supabase Storage is the fallback if a
Railway bucket is not available on the plan; the port makes that a one-adapter change.

## Contract the port must keep (the invariants the local code already enforces)

1. **Key** stays `storage_key(tenant, sha)`. The SQL CHECK recomputes the same string, so the key
   scheme does not change and no migration is needed.
2. **Publish before registering.** The object exists and is verified before the registration RPC
   runs. A crash leaves an orphan object, never a release row pointing at nothing.
3. **Put-if-absent, never overwrite.** Use S3 conditional write (`If-None-Match: *`). If the key
   exists, read it back and compare to the new bytes; a mismatch is a rejection row, as locally.
4. **Verify on read.** Every read recomputes sha256 and compares it with the key. A mismatch raises;
   there is no fallback to another copy.
5. **Tenant scope.** The tenant is the first key segment, validated by the existing `_check_tenant`.
   Erasure deletes by prefix `<tenant>/`.
6. **Fail closed.** Store unreachable or credentials missing means the upload is refused (503), the
   same as an unset `CANONICAL_PDF_STORAGE_DIR` today. No silent fall back to a local directory.
7. **Parser isolation unchanged.** The no-network parser sandbox still receives bytes through its
   inbox volume. It never gets bucket credentials and never talks to the store.

## Security

- Private bucket, no public URLs, no presigned URLs handed to browsers.
- One credential pair for app and worker, scoped to this bucket, held only in Railway variables;
  nothing in the repo (`backend/.env.example` gets variable names only).
- Server-side encryption on. Versioning off: objects are immutable by construction, and a versioned
  bucket would keep deleted tenant data after an erasure.
- Orphan reaper (a worker task): objects with no `source_releases` row older than 24 hours are
  deleted. It lists by prefix and never touches a key a release row references.

## Rollout (every hosted step needs OPEN-HUM-07 authorization first)

1. Implement the port and `S3ObjectStore`; keep `LocalDirObjectStore` as the default.
2. Local proof, no hosted change: a disposable compose with a MinIO container, an app-role process
   writing through `register_pdf_upload`, and a separate worker-role container with no shared
   filesystem reading the object back by key and verifying the hash. Also prove put-if-absent,
   hash-mismatch refusal, store-down refusal, and erasure by prefix.
3. Hosted: create the private bucket, set the variables on app and worker, deploy the candidate,
   then repeat the app-writes, worker-reads proof against the real bucket and record it.
4. Only after step 3 can OPEN-ENG-15 close. OPEN-ENG-03 needs the same hosted proof for its
   "shared object storage for PDFs" gap.

## Not decided here

Bucket region, retention of orphan objects beyond 24 hours (owner decision), and whether other
editorial artifacts share the bucket (separate prefix per artifact kind if so).
