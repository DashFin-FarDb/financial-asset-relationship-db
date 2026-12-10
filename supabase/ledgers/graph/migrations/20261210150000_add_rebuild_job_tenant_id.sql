-- Row-level tenant_id ownership on public.rebuild_jobs.
-- Transaction policy: one atomic transaction; idempotent column and index creation.
BEGIN;

ALTER TABLE public.rebuild_jobs
    ADD COLUMN IF NOT EXISTS tenant_id VARCHAR(128) NOT NULL DEFAULT 'default';

CREATE INDEX IF NOT EXISTS ix_rebuild_jobs_tenant_id
    ON public.rebuild_jobs (tenant_id);

COMMIT;
