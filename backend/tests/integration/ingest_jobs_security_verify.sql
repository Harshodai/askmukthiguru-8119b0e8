DO $$
BEGIN
  IF has_table_privilege('anon', 'public.ingest_jobs', 'SELECT') THEN
    RAISE EXCEPTION 'anon still has SELECT on ingest_jobs';
  END IF;
  IF has_table_privilege('authenticated', 'public.ingest_jobs', 'SELECT') THEN
    RAISE EXCEPTION 'authenticated still has SELECT on ingest_jobs';
  END IF;
  IF has_table_privilege('service_role', 'public.ingest_jobs', 'SELECT,INSERT,UPDATE,DELETE') IS NOT TRUE THEN
    RAISE EXCEPTION 'service_role lost required table privileges';
  END IF;
  IF EXISTS (
    SELECT 1 FROM pg_policies
    WHERE schemaname = 'public' AND tablename = 'ingest_jobs'
      AND ('anon' = ANY(roles) OR 'public' = ANY(roles) OR 'authenticated' = ANY(roles))
  ) THEN
    RAISE EXCEPTION 'public-facing RLS policy remains on ingest_jobs';
  END IF;
END $$;

SET ROLE anon;
DO $$
BEGIN
  BEGIN
    PERFORM source_url FROM public.ingest_jobs;
    RAISE EXCEPTION 'anon unexpectedly read ingest_jobs';
  EXCEPTION WHEN insufficient_privilege THEN
    NULL;
  END;
END $$;
RESET ROLE;

SET ROLE authenticated;
DO $$
BEGIN
  BEGIN
    PERFORM error_message FROM public.ingest_jobs;
    RAISE EXCEPTION 'authenticated unexpectedly read ingest_jobs';
  EXCEPTION WHEN insufficient_privilege THEN
    NULL;
  END;
END $$;
RESET ROLE;

SET ROLE service_role;
INSERT INTO public.ingest_jobs (source_url, status) VALUES ('https://private.example/new', 'pending');
UPDATE public.ingest_jobs SET status = 'completed' WHERE source_url = 'https://private.example/new';
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM public.ingest_jobs WHERE source_url = 'https://private.example/new' AND status = 'completed') THEN
    RAISE EXCEPTION 'service_role could not read/update ingest_jobs';
  END IF;
END $$;
DELETE FROM public.ingest_jobs WHERE source_url = 'https://private.example/new';
RESET ROLE;
