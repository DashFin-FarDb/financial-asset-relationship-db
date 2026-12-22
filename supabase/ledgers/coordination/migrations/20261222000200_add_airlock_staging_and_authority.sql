-- T3-B forward coordination migration: durable airlock staging items and immutable ownership receipts.
-- Managed schema: public. Transaction policy: one atomic transaction.
-- Data/backfill behavior: schema and authorization only; no historical rows are backfilled or rewritten.
-- Rollback/restore: discard the disposable database; applied migrations are forward-only.
-- Provider capability: none. Fixed fardb_runtime_* NOLOGIN roles must already exist.
-- Rejects unexpected pre-existing tables/functions/triggers (no IF NOT EXISTS / OR REPLACE).

BEGIN;

CREATE TABLE public.airlock_staging_items (
    tenant_id VARCHAR(128) NOT NULL,
    staging_id VARCHAR(64) NOT NULL,
    delivery_key VARCHAR(128) NOT NULL,
    state VARCHAR(32) NOT NULL,
    envelope_digest_sha256 VARCHAR(64) NOT NULL,
    raw_packet_sha256 VARCHAR(64) NOT NULL,
    source_id VARCHAR(128) NOT NULL,
    actor_id VARCHAR(128) NOT NULL,
    reviewer_id VARCHAR(128),
    decision_rationale TEXT,
    payload_metadata_json TEXT NOT NULL,
    emitted_assertion_id VARCHAR(64),
    emitted_event_id VARCHAR(64),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    emitted_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (tenant_id, staging_id),
    CONSTRAINT uq_airlock_staging_tenant_delivery_key UNIQUE (tenant_id, delivery_key),
    CONSTRAINT ck_airlock_staging_state CHECK (
        state IN (
            'PROPOSED',
            'ESCALATED',
            'APPROVED_PENDING_EMIT',
            'EMITTED',
            'REJECTED',
            'SUPERSEDED_STAGING',
            'REVOKED_STAGING'
        )
    ),
    CONSTRAINT ck_airlock_staging_envelope_digest_sha256 CHECK (
        length(envelope_digest_sha256) = 64
        AND envelope_digest_sha256 = lower(envelope_digest_sha256)
        AND ltrim(envelope_digest_sha256, '0123456789abcdef') = ''
    ),
    CONSTRAINT ck_airlock_staging_raw_packet_sha256 CHECK (
        length(raw_packet_sha256) = 64
        AND raw_packet_sha256 = lower(raw_packet_sha256)
        AND ltrim(raw_packet_sha256, '0123456789abcdef') = ''
    ),
    CONSTRAINT ck_airlock_staging_reviewer_distinct CHECK (
        reviewer_id IS NULL OR reviewer_id <> actor_id
    ),
    CONSTRAINT ck_airlock_staging_emitted_assertion CHECK (
        (state <> 'EMITTED') OR (
            emitted_assertion_id IS NOT NULL
            AND length(emitted_assertion_id) = 36
            AND emitted_assertion_id = lower(emitted_assertion_id)
        )
    )
);

CREATE INDEX ix_airlock_staging_tenant_state_created
    ON public.airlock_staging_items (tenant_id, state, created_at);
CREATE INDEX ix_airlock_staging_tenant_source
    ON public.airlock_staging_items (tenant_id, source_id);
CREATE INDEX ix_airlock_staging_tenant_emitted_assertion
    ON public.airlock_staging_items (tenant_id, emitted_assertion_id);

CREATE TABLE public.airlock_staging_authority (
    tenant_id VARCHAR(36) NOT NULL,
    staging_id VARCHAR(64) NOT NULL,
    delivery_key VARCHAR(128) NOT NULL,
    envelope_digest_sha256 VARCHAR(64) NOT NULL,
    registry_principal_id VARCHAR(32) NOT NULL,
    grant_id VARCHAR(32) NOT NULL,
    custody_sequence INTEGER NOT NULL,
    custody_digest VARCHAR(64) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (tenant_id, staging_id),
    CONSTRAINT fk_airlock_staging_authority_item
        FOREIGN KEY (tenant_id, staging_id)
        REFERENCES public.airlock_staging_items (tenant_id, staging_id)
        ON DELETE RESTRICT,
    CONSTRAINT uq_airlock_staging_authority_tenant_delivery_key UNIQUE (tenant_id, delivery_key),
    CONSTRAINT ck_airlock_staging_authority_tenant_id CHECK (
        length(tenant_id) = 36
        AND substr(tenant_id, 1, 4) = 'tid_'
        AND ltrim(substr(tenant_id, 5), '0123456789abcdef') = ''
    ),
    CONSTRAINT ck_airlock_staging_authority_envelope_digest CHECK (
        length(envelope_digest_sha256) = 64
        AND envelope_digest_sha256 = lower(envelope_digest_sha256)
        AND ltrim(envelope_digest_sha256, '0123456789abcdef') = ''
    ),
    CONSTRAINT ck_airlock_staging_authority_principal_id CHECK (
        length(registry_principal_id) = 32
        AND registry_principal_id = lower(registry_principal_id)
        AND ltrim(registry_principal_id, '0123456789abcdef') = ''
    ),
    CONSTRAINT ck_airlock_staging_authority_grant_id CHECK (
        length(grant_id) = 32
        AND grant_id = lower(grant_id)
        AND ltrim(grant_id, '0123456789abcdef') = ''
    ),
    CONSTRAINT ck_airlock_staging_authority_custody_sequence CHECK (
        custody_sequence >= 1
    ),
    CONSTRAINT ck_airlock_staging_authority_custody_digest CHECK (
        length(custody_digest) = 64
        AND custody_digest = lower(custody_digest)
        AND ltrim(custody_digest, '0123456789abcdef') = ''
    )
);

CREATE FUNCTION public.fardb_airlock_staging_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF TG_OP = 'DELETE' OR TG_OP = 'TRUNCATE' THEN
        RAISE EXCEPTION 'airlock_staging_items rows cannot be deleted';
    END IF;
    IF NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
       OR NEW.staging_id IS DISTINCT FROM OLD.staging_id
       OR NEW.delivery_key IS DISTINCT FROM OLD.delivery_key
       OR NEW.envelope_digest_sha256 IS DISTINCT FROM OLD.envelope_digest_sha256
       OR NEW.raw_packet_sha256 IS DISTINCT FROM OLD.raw_packet_sha256
       OR NEW.source_id IS DISTINCT FROM OLD.source_id
       OR NEW.actor_id IS DISTINCT FROM OLD.actor_id
       OR NEW.payload_metadata_json IS DISTINCT FROM OLD.payload_metadata_json
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'airlock_staging_items envelope fields are immutable';
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION public.fardb_airlock_authority_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF TG_OP = 'DELETE' OR TG_OP = 'TRUNCATE' THEN
        RAISE EXCEPTION 'airlock_staging_authority receipts cannot be deleted';
    END IF;
    RAISE EXCEPTION 'airlock_staging_authority receipts are immutable';
END;
$$;

CREATE TRIGGER airlock_staging_guard_row
    BEFORE UPDATE OR DELETE ON public.airlock_staging_items
    FOR EACH ROW EXECUTE FUNCTION public.fardb_airlock_staging_guard();

CREATE TRIGGER airlock_staging_guard_truncate
    BEFORE TRUNCATE ON public.airlock_staging_items
    FOR EACH STATEMENT EXECUTE FUNCTION public.fardb_airlock_staging_guard();

CREATE TRIGGER airlock_authority_guard_row
    BEFORE UPDATE OR DELETE ON public.airlock_staging_authority
    FOR EACH ROW EXECUTE FUNCTION public.fardb_airlock_authority_guard();

CREATE TRIGGER airlock_authority_guard_truncate
    BEFORE TRUNCATE ON public.airlock_staging_authority
    FOR EACH STATEMENT EXECUTE FUNCTION public.fardb_airlock_authority_guard();

REVOKE ALL ON FUNCTION public.fardb_airlock_staging_guard() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.fardb_airlock_authority_guard() FROM PUBLIC;

ALTER TABLE public.airlock_staging_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.airlock_staging_items FORCE ROW LEVEL SECURITY;
ALTER TABLE public.airlock_staging_authority ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.airlock_staging_authority FORCE ROW LEVEL SECURITY;

REVOKE ALL PRIVILEGES ON TABLE public.airlock_staging_items
    FROM PUBLIC, fardb_runtime_auth, fardb_runtime_graph, fardb_runtime_coordination;
REVOKE ALL PRIVILEGES ON TABLE public.airlock_staging_authority
    FROM PUBLIC, fardb_runtime_auth, fardb_runtime_graph, fardb_runtime_coordination;

GRANT SELECT, INSERT ON TABLE public.airlock_staging_items
    TO fardb_runtime_coordination;
GRANT UPDATE (
    state,
    reviewer_id,
    decision_rationale,
    emitted_assertion_id,
    emitted_event_id,
    updated_at,
    emitted_at
) ON TABLE public.airlock_staging_items
    TO fardb_runtime_coordination;

GRANT SELECT, INSERT ON TABLE public.airlock_staging_authority
    TO fardb_runtime_coordination;

CREATE POLICY fardb_coordination_select_v1 ON public.airlock_staging_items
    FOR SELECT TO fardb_runtime_coordination USING (true);
CREATE POLICY fardb_coordination_insert_v1 ON public.airlock_staging_items
    FOR INSERT TO fardb_runtime_coordination WITH CHECK (true);
CREATE POLICY fardb_coordination_update_v1 ON public.airlock_staging_items
    FOR UPDATE TO fardb_runtime_coordination USING (true) WITH CHECK (true);

CREATE POLICY fardb_coordination_select_v1 ON public.airlock_staging_authority
    FOR SELECT TO fardb_runtime_coordination USING (true);
CREATE POLICY fardb_coordination_insert_v1 ON public.airlock_staging_authority
    FOR INSERT TO fardb_runtime_coordination WITH CHECK (true);

COMMIT;
