CREATE FUNCTION public.stage_whatsapp_link(p_token_hash text,p_user_id uuid) RETURNS TABLE(phone_number_masked text) LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
DECLARE c public.whatsapp_link_challenges;
BEGIN
 SELECT * INTO c FROM public.whatsapp_link_challenges WHERE challenge_token_hash=p_token_hash FOR UPDATE;
 IF NOT FOUND OR p_user_id IS NULL OR c.confirmed_whatsapp IS NOT TRUE OR c.consumed_at IS NOT NULL OR c.expires_at<=now() OR c.expires_at>c.created_at+interval '15 minutes' OR (c.confirmed_web_user_id IS NOT NULL AND c.confirmed_web_user_id<>p_user_id) THEN RAISE EXCEPTION 'Invalid, expired or used linking code'; END IF;
 UPDATE public.whatsapp_link_challenges SET confirmed_web_user_id=p_user_id WHERE id=c.id;
 RETURN QUERY SELECT c.phone_number_masked;
END; $$;
REVOKE ALL ON FUNCTION public.stage_whatsapp_link(text,uuid) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.stage_whatsapp_link(text,uuid) TO service_role;
CREATE OR REPLACE FUNCTION public.redeem_whatsapp_link(p_token_hash text,p_user_id uuid,p_tenant_id text)
RETURNS SETOF public.whatsapp_account_links LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
DECLARE c public.whatsapp_link_challenges; owner_id uuid;
BEGIN
 IF p_user_id IS NULL OR p_tenant_id IS NULL OR p_tenant_id<>'oneness' THEN RAISE EXCEPTION 'Invalid account scope'; END IF;
 SELECT * INTO c FROM public.whatsapp_link_challenges WHERE challenge_token_hash=p_token_hash FOR UPDATE;
 IF NOT FOUND OR c.confirmed_whatsapp IS NOT TRUE OR c.confirmed_web_user_id IS DISTINCT FROM p_user_id OR c.consumed_at IS NOT NULL OR c.expires_at IS NULL OR c.expires_at<=now() OR c.expires_at>c.created_at+interval '15 minutes' THEN RAISE EXCEPTION 'Invalid, unconfirmed, expired or used linking code'; END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended(c.phone_number_hash,0));
 SELECT user_id INTO owner_id FROM public.whatsapp_account_links WHERE phone_number_hash=c.phone_number_hash FOR UPDATE;
 IF FOUND AND owner_id<>p_user_id THEN RAISE EXCEPTION 'Number already belongs to another account'; END IF;
 UPDATE public.whatsapp_link_challenges SET consumed_at=now() WHERE id=c.id;
 RETURN QUERY INSERT INTO public.whatsapp_account_links AS link(user_id,tenant_id,phone_number_hash,phone_number_masked,status)
 VALUES(p_user_id,p_tenant_id,c.phone_number_hash,c.phone_number_masked,'active')
 ON CONFLICT(phone_number_hash) DO UPDATE SET status='active',linked_at=now(),updated_at=now(),revoked_at=NULL,
 sync_history_consent=CASE WHEN link.status='active' THEN link.sync_history_consent ELSE false END,
 memory_write_consent=CASE WHEN link.status='active' THEN link.memory_write_consent ELSE false END RETURNING link.*;
END; $$;
REVOKE ALL ON FUNCTION public.redeem_whatsapp_link(text,uuid,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.redeem_whatsapp_link(text,uuid,text) TO service_role;