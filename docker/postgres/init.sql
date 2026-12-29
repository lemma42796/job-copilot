-- JobCopilot Postgres init
-- Shared by the single-node entrypoint and Patroni bootstrap.

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

DO $$
BEGIN
    RAISE NOTICE 'JobCopilot extensions enabled: %',
        (SELECT string_agg(extname, ', ') FROM pg_extension);
END $$;
