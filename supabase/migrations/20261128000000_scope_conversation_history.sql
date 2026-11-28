-- Historical conversations lack verified tenant provenance. Preserve their
-- rows and children, while withholding them from scoped history readers.
ALTER TABLE public.conversations ADD COLUMN tenant_id text
    CHECK (tenant_id IS NULL OR (tenant_id <> '' AND tenant_id = btrim(tenant_id)));

CREATE FUNCTION public.conversation_request_tenant()
RETURNS text LANGUAGE sql STABLE SET search_path = '' AS $$
    SELECT COALESCE(
        CASE WHEN jsonb_typeof(auth.jwt()->'tenant_id') = 'string'
             THEN NULLIF(regexp_replace(auth.jwt()->>'tenant_id', '^\s+|\s+$', '', 'g'), '')
        END,
        'oneness'
    );
$$;

REVOKE ALL ON FUNCTION public.conversation_request_tenant() FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION public.conversation_request_tenant() TO authenticated, service_role;

ALTER TABLE public.conversations
    ALTER COLUMN tenant_id SET DEFAULT public.conversation_request_tenant();

CREATE FUNCTION public.enforce_conversation_tenant()
RETURNS trigger LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.tenant_id IS NULL THEN
            RAISE EXCEPTION 'New conversations require a tenant' USING ERRCODE = '23514';
        END IF;
    ELSIF NEW.tenant_id IS DISTINCT FROM OLD.tenant_id THEN
        -- Only a privileged migration may assign a previously unknown tenant,
        -- once its provenance has been independently established.
        IF OLD.tenant_id IS NOT NULL OR NEW.tenant_id IS NULL
            OR current_user IN ('anon', 'authenticated') THEN
            RAISE EXCEPTION 'Conversation tenant is immutable' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

REVOKE ALL ON FUNCTION public.enforce_conversation_tenant() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER enforce_conversation_tenant
    BEFORE INSERT OR UPDATE OF tenant_id ON public.conversations
    FOR EACH ROW EXECUTE FUNCTION public.enforce_conversation_tenant();

CREATE INDEX conversations_owner_tenant_updated_idx
    ON public.conversations(user_id, tenant_id, updated_at DESC);

-- Existing owner policies continue to apply. Message and citation policies
-- query the parent under the authenticated role and inherit this restriction.
CREATE POLICY conversations_verified_tenant ON public.conversations
    AS RESTRICTIVE FOR ALL TO authenticated
    USING (tenant_id = (SELECT public.conversation_request_tenant()))
    WITH CHECK (tenant_id = (SELECT public.conversation_request_tenant()));
