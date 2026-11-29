-- Run on a disposable database after applying the conversation and WhatsApp migrations.
BEGIN;
INSERT INTO auth.users(id) VALUES ('f0000000-0000-0000-0000-000000000001');
INSERT INTO public.whatsapp_account_links(id, user_id, tenant_id, phone_number_hash, phone_number_masked, sync_history_consent)
    VALUES ('f0000000-0000-0000-0000-000000000002', 'f0000000-0000-0000-0000-000000000001',
            'oneness', 'whatsapp-tenant-test-fixture', '***01', true);
INSERT INTO public.conversations(id, user_id, tenant_id, title, created_at)
    VALUES ('f0000000-0000-0000-0000-000000000003', 'f0000000-0000-0000-0000-000000000001',
            'unrelated', 'WhatsApp Companion', now() + interval '1 hour');

SET LOCAL ROLE service_role;
DO $$
BEGIN
    IF NOT public.sync_whatsapp_turn('f0000000-0000-0000-0000-000000000002',
        'f0000000-0000-0000-0000-000000000001', 'fixture question 1', 'fixture answer 1') THEN
        RAISE EXCEPTION 'Expected active consent to permit a history write';
    END IF;
    IF NOT public.sync_whatsapp_turn('f0000000-0000-0000-0000-000000000002',
        'f0000000-0000-0000-0000-000000000001', 'fixture question 2', 'fixture answer 2') THEN
        RAISE EXCEPTION 'Expected the second turn to reuse the scoped conversation';
    END IF;
END;
$$;
RESET ROLE;

UPDATE public.whatsapp_account_links SET sync_history_consent = false
    WHERE id = 'f0000000-0000-0000-0000-000000000002';
SET LOCAL ROLE service_role;
DO $$
BEGIN
    IF public.sync_whatsapp_turn('f0000000-0000-0000-0000-000000000002',
        'f0000000-0000-0000-0000-000000000001', 'withheld question', 'withheld answer') THEN
        RAISE EXCEPTION 'A revoked receipt allowed a history write';
    END IF;
END;
$$;
RESET ROLE;

DO $$
DECLARE
    scoped_conversations integer;
    scoped_messages integer;
BEGIN
    SELECT count(*) INTO scoped_conversations FROM public.conversations
        WHERE user_id = 'f0000000-0000-0000-0000-000000000001' AND tenant_id = 'oneness';
    SELECT count(*) INTO scoped_messages FROM public.chat_messages
        WHERE conversation_id IN (SELECT id FROM public.conversations
            WHERE user_id = 'f0000000-0000-0000-0000-000000000001' AND tenant_id = 'oneness');
    IF scoped_conversations <> 1 OR scoped_messages <> 4 OR EXISTS (
        SELECT 1 FROM public.chat_messages WHERE conversation_id = 'f0000000-0000-0000-0000-000000000003'
    ) THEN
        RAISE EXCEPTION 'The RPC used an incorrect tenant or modified history after consent was withdrawn';
    END IF;
    IF has_function_privilege('authenticated', 'public.sync_whatsapp_turn(uuid,uuid,text,text)', 'EXECUTE') THEN
        RAISE EXCEPTION 'An authenticated user can call the service-only RPC';
    END IF;
END;
$$;
ROLLBACK;
