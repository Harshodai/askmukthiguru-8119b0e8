-- Run only in an empty disposable database; exercises the actual migration with
-- minimal stand-ins for the canonical resolver and projection source tables.
\set ON_ERROR_STOP on
CREATE TABLE public.corpus_sync_outbox (
    id bigint, delivery_token uuid, evidence_id text, release_id text,
    status text, target_store text, lease_until timestamptz
);
CREATE TABLE public.canonical_evidence (
    tenant_id text, evidence_id text, release_id text, provenance jsonb
);
CREATE TABLE public.source_releases (id text, corpus_id text);
CREATE TABLE public.evidence_graph_reviews (
    evidence_id text, tenant_id text, concept_id text, concept_name text,
    reviewer_id text, review_ref text, reviewed_at timestamptz, review_status text
);
CREATE FUNCTION public.resolve_active_evidence(text[], text, text) RETURNS SETOF jsonb
LANGUAGE sql AS $$
    SELECT jsonb_build_object('provenance', jsonb_build_object('release_id', 'release'))
    WHERE $1[1] <> 'withdrawn';
$$;
\i /migrations/20261207013000_graph_projection_character_coordinates.sql

INSERT INTO public.source_releases VALUES ('release', 'corpus');
INSERT INTO public.canonical_evidence VALUES
    ('tenant', 'active', 'release', '{"start_char":0,"end_char":4}'),
    ('tenant', 'withdrawn', 'release', '{"start_char":0,"end_char":4}');
INSERT INTO public.corpus_sync_outbox VALUES
    (1, '00000000-0000-4000-8000-000000000001', 'active', 'release',
     'processing', 'memgraph', now() + interval '1 hour'),
    (2, '00000000-0000-4000-8000-000000000002', 'withdrawn', 'release',
     'processing', 'memgraph', now() + interval '1 hour');
DO $$
DECLARE snapshot jsonb;
BEGIN
    snapshot := public.read_evidence_graph_projection(1, '00000000-0000-4000-8000-000000000001');
    IF snapshot #> '{candidate,provenance,start_char}' IS DISTINCT FROM '0'::jsonb
       OR snapshot #> '{candidate,provenance,end_char}' IS DISTINCT FROM '4'::jsonb THEN
        RAISE EXCEPTION 'canonical offsets not projected: %', snapshot;
    END IF;
    IF public.read_evidence_graph_projection(1, '00000000-0000-4000-8000-000000000002') IS NOT NULL THEN
        RAISE EXCEPTION 'incorrect lease token accepted';
    END IF;
    snapshot := public.read_evidence_graph_projection(2, '00000000-0000-4000-8000-000000000002');
    IF snapshot->'candidate' IS DISTINCT FROM 'null'::jsonb THEN
        RAISE EXCEPTION 'withdrawn candidate became active';
    END IF;
    UPDATE public.canonical_evidence SET provenance = '{}' WHERE evidence_id = 'active';
    snapshot := public.read_evidence_graph_projection(1, '00000000-0000-4000-8000-000000000001');
    IF (snapshot #> '{candidate,provenance}') ?| ARRAY['start_char', 'end_char'] THEN
        RAISE EXCEPTION 'absent coordinates fabricated';
    END IF;
    UPDATE public.corpus_sync_outbox SET lease_until = now() - interval '1 second' WHERE id = 1;
    IF public.read_evidence_graph_projection(1, '00000000-0000-4000-8000-000000000001') IS NOT NULL THEN
        RAISE EXCEPTION 'expired lease accepted';
    END IF;
END;
$$;
