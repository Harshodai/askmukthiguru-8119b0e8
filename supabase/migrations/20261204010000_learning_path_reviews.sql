-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP TABLE IF EXISTS public.learning_path_reviews;   -- before revisions (FK)
--   DROP TABLE IF EXISTS public.learning_path_revisions;
--   Append-only review history is lost: export both tables first.

-- Drafts and review decisions are append-only and accessible only to the API's
-- service role. Tenant and reviewer identities are supplied by authenticated API.
CREATE TABLE public.learning_path_revisions (
    revision_id uuid PRIMARY KEY,
    tenant_id text NOT NULL,
    corpus_id text NOT NULL,
    title text NOT NULL,
    evidence_ids jsonb NOT NULL CHECK (jsonb_typeof(evidence_ids) = 'array'),
    prerequisites jsonb NOT NULL CHECK (jsonb_typeof(prerequisites) = 'array'),
    author_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (revision_id, tenant_id)
);
CREATE TABLE public.learning_path_reviews (
    revision_id uuid PRIMARY KEY,
    tenant_id text NOT NULL,
    reviewer_id uuid NOT NULL,
    decision text NOT NULL CHECK (decision IN ('approved', 'rejected')),
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (revision_id, tenant_id) REFERENCES public.learning_path_revisions(revision_id, tenant_id)
);
ALTER TABLE public.learning_path_revisions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.learning_path_reviews ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.learning_path_revisions, public.learning_path_reviews FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT ON public.learning_path_revisions, public.learning_path_reviews TO service_role;
