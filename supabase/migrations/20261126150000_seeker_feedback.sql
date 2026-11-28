-- Match the advisory lock used by serialize_memory_consent_receipt_mutation().
CREATE FUNCTION public.check_seeker_consent_receipt() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE latest public.memory_consent_receipts;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended(NEW.user_id::text || '|' || NEW.tenant_id || '|memory-v1',0));
    SELECT * INTO latest FROM public.memory_consent_receipts
    WHERE user_id=NEW.user_id AND tenant_id=NEW.tenant_id AND consent_version='memory-v1'
    ORDER BY event_sequence DESC LIMIT 1;
    IF latest.id IS NULL OR NOT latest.granted OR latest.revoked_at IS NOT NULL
       OR NEW.consent_receipt_id IS DISTINCT FROM latest.id THEN
        RAISE EXCEPTION 'current consent receipt required' USING ERRCODE='42501';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER check_seeker_consent_receipt BEFORE INSERT OR UPDATE ON public.seeker_comprehension_signals
FOR EACH ROW EXECUTE FUNCTION public.check_seeker_consent_receipt();
REVOKE ALL ON FUNCTION public.check_seeker_consent_receipt() FROM PUBLIC,anon,authenticated;
-- Personal learning data is accessible through the authenticated, tenant-scoped API.
REVOKE ALL ON public.seeker_comprehension_signals FROM PUBLIC,anon,authenticated;
GRANT SELECT,INSERT,DELETE ON public.seeker_comprehension_signals TO service_role;
CREATE INDEX seeker_feedback_receipt_idx ON public.seeker_comprehension_signals
    (user_id,tenant_id,consent_receipt_id,created_at DESC);
