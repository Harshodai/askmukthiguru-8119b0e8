SELECT count(*) FROM public.source_releases;
SELECT count(*) FROM public.canonical_evidence;
SELECT count(*) FROM public.editorial_approvals;

SELECT e.evidence_id, e.original_text, to_char(e.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')
FROM public.editorial_approvals AS a
JOIN public.editorial_projects AS p ON p.id = a.project_id
JOIN public.editorial_scripts AS s ON s.id = a.script_id AND s.project_id = p.id
JOIN public.canonical_evidence AS e ON (s.sections->0->'evidence_ids') ? e.evidence_id
JOIN public.source_releases AS r ON r.id = e.release_id AND r.content_checksum = e.release_checksum
WHERE a.decision = 'approve' AND p.status = 'approved' AND s.validator_passed
  AND r.status = 'active' AND r.rights_status = 'licensed'
  AND e.content_hash = encode(sha256(convert_to(e.original_text, 'UTF8')), 'hex');

SELECT count(*) FROM pg_constraint
WHERE contype = 'f' AND convalidated AND (
    (conrelid = 'public.canonical_evidence'::regclass AND confrelid = 'public.source_releases'::regclass)
    OR (conrelid = 'public.editorial_approvals'::regclass AND confrelid IN (
        'public.editorial_projects'::regclass, 'public.editorial_scripts'::regclass))
);
SELECT tableowner FROM pg_tables WHERE schemaname = 'public' AND tablename = 'canonical_evidence';
SELECT pg_has_role('recovery_member', 'recovery_reader', 'USAGE'),
       has_table_privilege('recovery_member', 'public.canonical_evidence', 'SELECT'),
       (SELECT rolpassword IS NULL FROM pg_authid WHERE rolname = 'recovery_member');

SET ROLE recovery_member;
SELECT count(*) FROM public.canonical_evidence;
RESET ROLE;
SET ROLE service_role;
SELECT count(*) FROM public.canonical_evidence;
