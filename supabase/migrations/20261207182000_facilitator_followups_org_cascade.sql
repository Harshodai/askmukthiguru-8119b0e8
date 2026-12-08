-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   ALTER TABLE public.facilitator_followups DROP CONSTRAINT facilitator_followups_organization_id_fkey,
--     ADD CONSTRAINT facilitator_followups_organization_id_fkey
--     FOREIGN KEY (organization_id) REFERENCES public.organizations(id);   -- NO ACTION, the prior default
--   Reverting makes organization deletion blocked by follow-ups again (erasure regression).

-- X2: organization deletion must erase its facilitator follow-ups rather than be blocked by the
-- default NO ACTION foreign key (DPDP Art. 17 / erasure). Project deletion already cascades via
-- the composite (project_id, tenant_id) key. Follow-ups carry no learner identity, so the org
-- cascade removes only facilitator-authored action text.
ALTER TABLE public.facilitator_followups
    DROP CONSTRAINT facilitator_followups_organization_id_fkey,
    ADD CONSTRAINT facilitator_followups_organization_id_fkey
        FOREIGN KEY (organization_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
