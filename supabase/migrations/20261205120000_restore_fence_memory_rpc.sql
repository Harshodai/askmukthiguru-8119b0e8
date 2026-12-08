-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   Re-run CREATE OR REPLACE FUNCTION public.match_user_memories(vector(1024), integer, double precision)
--   from its previous definition, 20261021000200_tenant_scope_legacy_memory.sql (the last file before
--   this one that defines it); signature and grants are unchanged by this file.

-- Fence the browser-callable SECURITY DEFINER memory search as well as direct
-- table reads. API middleware alone cannot protect an authenticated RPC call.
-- Keep the public signature and existing EXECUTE grants intact.
BEGIN;

CREATE OR REPLACE FUNCTION public.match_user_memories(
    p_query_embedding public.vector(1024),
    p_k integer,
    p_min_sim double precision
)
RETURNS TABLE (id uuid, content text, similarity double precision)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
BEGIN
    IF auth.uid() IS NULL THEN
        RAISE EXCEPTION 'not_authenticated';
    END IF;
    IF NOT public.personal_data_serving_allowed() THEN
        RAISE EXCEPTION 'restore_replay_incomplete';
    END IF;
    IF p_query_embedding IS NULL THEN
        RAISE EXCEPTION 'query_embedding_required';
    END IF;
    IF p_k IS NULL OR p_k < 1 OR p_k > 100 THEN
        RAISE EXCEPTION 'invalid_result_limit';
    END IF;
    IF p_min_sim IS NULL OR p_min_sim < 0 OR p_min_sim > 1 THEN
        RAISE EXCEPTION 'invalid_min_similarity';
    END IF;

    RETURN QUERY
    SELECT
        memory.id,
        memory.content,
        (1 - (memory.embedding OPERATOR(public.<=>) p_query_embedding))::double precision
    FROM public.guru_memories AS memory
    WHERE memory.user_id = auth.uid()
      AND (1 - (memory.embedding OPERATOR(public.<=>) p_query_embedding)) >= p_min_sim
    ORDER BY memory.embedding OPERATOR(public.<=>) p_query_embedding
    LIMIT p_k;
END;
$$;

COMMIT;
