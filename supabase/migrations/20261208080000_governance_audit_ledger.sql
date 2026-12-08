-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   Inverse is the existing block just below: DROP TABLE IF EXISTS public.governance_audit_ledger;
--   Export the rows first: they are the only record of alias swaps and takedowns (irreversible loss).

-- REVERT (manual, human-reviewed; see docs/runbooks/MIGRATION_ROLLBACK.md):
--   DROP TABLE IF EXISTS public.governance_audit_ledger;
--   (Export the rows first: they are the only record of alias swaps and takedowns.)

-- Durable governance ledger (owner decision 2026-12-08).
--
-- Why: the Qdrant alias rollback ledger and the corpus takedown receipt were files on local disk
-- (~/mukthiguru_attribution_data/qdrant_alias_ledger.json, audits/evidence/corpus_takedowns.jsonl).
-- Railway's disk is wiped on every redeploy, so a rollback lost the predecessor it is bound to and
-- a takedown lost its proof. One append-only table holds both, keyed by kind and subject
-- (the alias name, or the withdrawn source identity).

CREATE TABLE public.governance_audit_ledger (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('qdrant_alias_swap', 'corpus_takedown')),
    subject text NOT NULL CHECK (length(trim(subject)) BETWEEN 1 AND 512),
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX governance_audit_ledger_kind_subject_idx
    ON public.governance_audit_ledger (kind, subject, id);
ALTER TABLE public.governance_audit_ledger ENABLE ROW LEVEL SECURITY;
-- Append-only: a rollback is bound to the latest entry, so service_role must not be able to
-- rewrite or delete history to unlock an arbitrary target. No RLS policies: clients get nothing.
REVOKE ALL ON public.governance_audit_ledger FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT ON public.governance_audit_ledger TO service_role;
