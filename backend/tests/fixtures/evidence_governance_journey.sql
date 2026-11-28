-- Run only on a disposable database with the source release and evidence migrations.
-- Committed fixtures can be resolved again after restarting the database or client.
SET ROLE service_role;
DO $$
DECLARE
    a uuid; b uuid;
    span jsonb := jsonb_build_object('evidence_id','journey-v1','source_id','journey-source',
        'source_type','video','source_title','Fixture teaching','canonical_uri','https://fixture.invalid/one',
        'source_version','1','tags',jsonb_build_array('sky'),'original_text','Original  text','start_time_ms',500,'end_time_ms',2000,
        'content_hash',encode(sha256(convert_to('Original  text','UTF8')),'hex'));
    edition jsonb;
    result jsonb;
    event public.corpus_sync_outbox;
    old_token uuid;
BEGIN
    a := public.register_evidence_source('journey','https://fixture.invalid/one','journey-source',
        'sourcehash1',jsonb_build_array(span),'test-tenant');
    PERFORM public.register_evidence_source('journey','https://fixture.invalid/one','journey-source',
        'sourcehash1',jsonb_build_array(span),'test-tenant');
    ASSERT (SELECT count(*)=3 FROM public.corpus_sync_outbox WHERE release_id=a);
    ASSERT NOT EXISTS(SELECT FROM public.resolve_active_evidence(ARRAY['journey-v1'],'journey','test-tenant'));
    PERFORM public.approve_source_release(a,'fixture reviewer');
    PERFORM public.activate_source_release(a);
    ASSERT NOT EXISTS(SELECT FROM public.resolve_active_evidence(ARRAY['journey-v1'],'journey','test-tenant'));
    UPDATE public.source_releases SET rights_status='licensed',rights_basis_ref='fixture register entry' WHERE id=a;
    SELECT * INTO STRICT result FROM public.resolve_active_evidence(ARRAY['journey-v1'],'journey','test-tenant');
    ASSERT result->'provenance'->'tags'=jsonb_build_array('sky');
    ASSERT result->>'text'='Original  text' AND (result->>'speaker_verified')::boolean=false;
    ASSERT NOT EXISTS(SELECT FROM public.resolve_active_evidence(ARRAY['journey-v1'],'other','test-tenant'));
    ASSERT NOT EXISTS(SELECT FROM public.resolve_active_evidence(ARRAY['journey-v1'],'journey','other'));
    INSERT INTO public.evidence_speaker_reviews(evidence_id,teacher_id,reviewer_id,evidence_ref)
        VALUES ('journey-v1','fixture-speaker',gen_random_uuid(),'fixture review packet');
    SELECT * INTO STRICT result FROM public.resolve_active_evidence(ARRAY['journey-v1'],'journey','test-tenant');
    ASSERT (result->>'speaker_verified')::boolean AND result->>'teacher_id'='fixture-speaker';

    edition := span || jsonb_build_object('evidence_id','journey-v2','source_version','2',
        'original_text','Corrected text','content_hash',encode(sha256(convert_to('Corrected text','UTF8')),'hex'));
    b := public.register_evidence_source('journey','https://fixture.invalid/one','journey-source',
        'sourcehash2',jsonb_build_array(edition),'test-tenant');
    PERFORM public.approve_source_release(b,'fixture reviewer');
    UPDATE public.source_releases SET rights_status='licensed',rights_basis_ref='fixture register entry v2' WHERE id=b;
    PERFORM public.activate_source_release(b);
    ASSERT NOT EXISTS(SELECT FROM public.resolve_active_evidence(ARRAY['journey-v1'],'journey','test-tenant'));
    SELECT * INTO STRICT result FROM public.resolve_active_evidence(ARRAY['journey-v2'],'journey','test-tenant');
    ASSERT result->>'text'='Corrected text' AND (result->>'speaker_verified')::boolean=false;
    PERFORM public.withdraw_evidence_release(b,'fixture withdrawal');
    ASSERT NOT EXISTS(SELECT FROM public.resolve_active_evidence(ARRAY['journey-v2'],'journey','test-tenant'));
    ASSERT (SELECT original_text='Original  text' FROM public.canonical_evidence WHERE evidence_id='journey-v1');

    SELECT * INTO STRICT event FROM public.claim_evidence_delivery('qdrant',60);
    old_token := event.delivery_token;
    UPDATE public.corpus_sync_outbox SET lease_until=clock_timestamp()-interval '1 minute' WHERE id=event.id;
    SELECT * INTO STRICT event FROM public.claim_evidence_delivery('qdrant',60);
    ASSERT event.delivery_token<>old_token;
    ASSERT NOT public.complete_evidence_delivery(event.id,old_token);
    ASSERT public.fail_evidence_delivery(event.id,event.delivery_token,'temporary worker error');
    SELECT * INTO STRICT event FROM public.claim_evidence_delivery('qdrant',60);
    ASSERT public.fail_evidence_delivery(event.id,event.delivery_token,'permanent worker error');
    ASSERT (SELECT status='dead_letter' FROM public.corpus_sync_outbox WHERE id=event.id);
    ASSERT NOT EXISTS(SELECT FROM public.claim_evidence_delivery('qdrant',60));
    ASSERT public.requeue_evidence_delivery(event.id);
    SELECT * INTO STRICT event FROM public.claim_evidence_delivery('qdrant',60);
    ASSERT public.complete_evidence_delivery(event.id,event.delivery_token);
    ASSERT NOT public.complete_evidence_delivery(event.id,event.delivery_token);

    FOR attempt IN 1..3 LOOP
        SELECT * INTO STRICT event FROM public.claim_evidence_delivery('okf',60);
        UPDATE public.corpus_sync_outbox SET lease_until=now()-interval '1 second' WHERE id=event.id;
    END LOOP;
    ASSERT NOT EXISTS(SELECT FROM public.claim_evidence_delivery('okf',60));
    ASSERT (SELECT status='dead_letter' AND last_error='delivery lease expired'
            FROM public.corpus_sync_outbox WHERE id=event.id);
END;
$$;
RESET ROLE;

-- Check privileges and retain an active span for a separate reader process.
DO $$
DECLARE release uuid;
BEGIN
    ASSERT NOT has_table_privilege('anon','public.source_releases','UPDATE');
    ASSERT NOT has_table_privilege('authenticated','public.canonical_evidence','INSERT');
    ASSERT NOT has_table_privilege('service_role','public.canonical_evidence','TRUNCATE');
    ASSERT NOT has_function_privilege('authenticated',
        'public.resolve_active_evidence(text[],text,text)','EXECUTE');
    release := public.register_evidence_source('journey','https://fixture.invalid/durable','durable-identity',
        'durable-checksum',jsonb_build_array(jsonb_build_object('evidence_id','durable-span',
        'source_type','book','source_id','durable-canonical-id','canonical_uri','https://fixture.invalid/durable',
        'source_version','1','original_text','Durable original','page_number',17,
        'content_hash',encode(sha256(convert_to('Durable original','UTF8')),'hex'))),'test-tenant');
    PERFORM public.approve_source_release(release,'fixture reviewer');
    UPDATE public.source_releases SET rights_status='licensed',rights_basis_ref='fixture register' WHERE id=release;
    PERFORM public.activate_source_release(release);
END;
$$;
