-- Keep the active link and consent check in the same transaction as the write.
-- Legacy conversations lack verified tenant provenance and cannot be reused.
CREATE OR REPLACE FUNCTION public.sync_whatsapp_turn(
    p_link_id uuid,
    p_user_id uuid,
    p_question text,
    p_answer text
)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
    link public.whatsapp_account_links;
    target_conversation_id uuid;
BEGIN
    SELECT * INTO link FROM public.whatsapp_account_links
        WHERE id = p_link_id AND user_id = p_user_id
        FOR UPDATE;
    IF NOT FOUND OR link.status <> 'active' OR link.sync_history_consent IS NOT TRUE THEN
        RETURN false;
    END IF;

    SELECT id INTO target_conversation_id FROM public.conversations
        WHERE user_id = p_user_id AND tenant_id = link.tenant_id AND title = 'WhatsApp Companion'
        ORDER BY created_at DESC LIMIT 1;
    IF target_conversation_id IS NULL THEN
        INSERT INTO public.conversations(user_id, tenant_id, title, preview)
            VALUES(p_user_id, link.tenant_id, 'WhatsApp Companion', left(p_question, 120))
            RETURNING id INTO target_conversation_id;
    END IF;

    INSERT INTO public.chat_messages(conversation_id, role, content)
        VALUES (target_conversation_id, 'user', p_question), (target_conversation_id, 'guru', p_answer);
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION public.sync_whatsapp_turn(uuid, uuid, text, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sync_whatsapp_turn(uuid, uuid, text, text) TO service_role;
