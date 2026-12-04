CREATE ROLE anon NOLOGIN;
CREATE ROLE authenticated NOLOGIN;
CREATE ROLE service_role NOLOGIN BYPASSRLS;

CREATE TABLE public.ingest_jobs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source_url text NOT NULL,
    status text NOT NULL DEFAULT 'pending',
    error_message text
);
ALTER TABLE public.ingest_jobs ENABLE ROW LEVEL SECURITY;
CREATE POLICY "Service role full access on ingest_jobs"
    ON public.ingest_jobs FOR ALL TO service_role USING (true) WITH CHECK (true);
CREATE POLICY "Anon read-only on ingest_jobs"
    ON public.ingest_jobs FOR SELECT TO anon USING (true);

-- Reproduce a legacy/broad grant that the forward migration must remove.
GRANT ALL PRIVILEGES ON TABLE public.ingest_jobs TO PUBLIC, anon, authenticated, service_role;
INSERT INTO public.ingest_jobs (source_url, status, error_message)
VALUES ('https://private.example/source', 'failed', 'private worker traceback');

