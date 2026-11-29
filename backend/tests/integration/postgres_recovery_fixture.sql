CREATE ROLE recovery_reader;
-- Synthetic password exercises omission of a real verifier from the role dump.
CREATE ROLE recovery_member LOGIN INHERIT PASSWORD 'disposable-recovery-fixture'; -- gitleaks:allow
CREATE ROLE recovery_owner;
GRANT recovery_reader TO recovery_member;
GRANT SELECT ON public.canonical_evidence TO recovery_reader;
ALTER TABLE public.canonical_evidence OWNER TO recovery_owner;

INSERT INTO public.source_releases (
    id, corpus_id, source_url, source_identity, release_version, content_checksum,
    status, approved_by, approved_at, rights_status, rights_basis_ref
) VALUES (
    '81818181-0000-4000-8000-000000000001', 'recovery-fixture',
    'https://example.invalid/recovery', 'recovery-source', 1, repeat('a', 64),
    'active', 'recovery-fixture', '2026-11-27T08:00:00Z', 'licensed', 'fixture:licence'
);

INSERT INTO public.canonical_evidence (
    evidence_id, source_id, source_type, original_text, content_hash, release_id,
    release_checksum, tenant_id, created_at
) VALUES (
    'recovery-evidence', 'recovery-source', 'document', 'Synthetic recovery passage.',
    encode(sha256(convert_to('Synthetic recovery passage.', 'UTF8')), 'hex'),
    '81818181-0000-4000-8000-000000000001', repeat('a', 64), 'recovery-tenant', '2026-11-27T08:00:01Z'
);

INSERT INTO public.editorial_projects (id, title, topic, status, tenant_id)
VALUES ('81818181-0000-4000-8000-000000000002', 'Recovery fixture', 'Recovery', 'approved', 'recovery-tenant');

INSERT INTO public.editorial_scripts (id, project_id, sections, validator_passed)
VALUES ('81818181-0000-4000-8000-000000000003', '81818181-0000-4000-8000-000000000002',
        '[{"evidence_ids":["recovery-evidence"]}]', true);

INSERT INTO public.editorial_approvals (project_id, script_id, reviewer_id, decision)
VALUES ('81818181-0000-4000-8000-000000000002', '81818181-0000-4000-8000-000000000003',
        '81818181-1111-4111-8111-111111111111', 'approve');
