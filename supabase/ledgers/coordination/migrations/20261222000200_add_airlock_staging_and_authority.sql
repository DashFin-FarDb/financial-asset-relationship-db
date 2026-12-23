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
    IF TG_OP = 'INSERT' THEN
        IF NOT EXISTS (
            SELECT 1
            FROM public.airlock_staging_items AS item
            WHERE item.tenant_id = NEW.tenant_id
              AND item.staging_id = NEW.staging_id
              AND item.delivery_key = NEW.delivery_key
              AND item.envelope_digest_sha256 = NEW.envelope_digest_sha256
        ) THEN
            RAISE EXCEPTION 'airlock_staging_authority receipt must match its staging item envelope';
        END IF;
        RETURN NEW;
    END IF;
    IF TG_OP = 'DELETE' OR TG_OP = 'TRUNCATE' THEN
        RAISE EXCEPTION 'airlock_staging_authority receipts cannot be deleted';
    END IF;
    RAISE EXCEPTION 'airlock_staging_authority receipts are immutable';
END;
$$;

CREATE FUNCTION public.fardb_airlock_stage_item_v1(
    p_tenant_id VARCHAR(36),
    p_staging_id VARCHAR(64),
    p_delivery_key VARCHAR(128),
    p_state VARCHAR(32),
    p_envelope_digest_sha256 VARCHAR(64),
    p_raw_packet_sha256 VARCHAR(64),
    p_source_id VARCHAR(128),
    p_actor_id VARCHAR(128),
    p_payload_metadata_json TEXT,
    p_created_at TIMESTAMP WITH TIME ZONE,
    p_updated_at TIMESTAMP WITH TIME ZONE,
    p_registry_principal_id VARCHAR(32),
    p_grant_id VARCHAR(32),
    p_custody_sequence INTEGER,
    p_custody_digest VARCHAR(64)
) RETURNS VOID
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF p_state NOT IN ('PROPOSED', 'ESCALATED') THEN
        RAISE EXCEPTION 'airlock_staging_items initial state must be PROPOSED or ESCALATED';
    END IF;

    INSERT INTO public.airlock_staging_items (
        tenant_id,
        staging_id,
        delivery_key,
        state,
        envelope_digest_sha256,
        raw_packet_sha256,
        source_id,
        actor_id,
        reviewer_id,
        decision_rationale,
        payload_metadata_json,
        emitted_assertion_id,
        emitted_event_id,
        created_at,
        updated_at,
        emitted_at
    ) VALUES (
        p_tenant_id,
        p_staging_id,
        p_delivery_key,
        p_state,
        p_envelope_digest_sha256,
        p_raw_packet_sha256,
        p_source_id,
        p_actor_id,
        NULL,
        NULL,
        p_payload_metadata_json,
        NULL,
        NULL,
        p_created_at,
        p_updated_at,
        NULL
    );

    INSERT INTO public.airlock_staging_authority (
        tenant_id,
        staging_id,
        delivery_key,
        envelope_digest_sha256,
        registry_principal_id,
        grant_id,
        custody_sequence,
        custody_digest,
        created_at
    ) VALUES (
        p_tenant_id,
        p_staging_id,
        p_delivery_key,
        p_envelope_digest_sha256,
        p_registry_principal_id,
        p_grant_id,
        p_custody_sequence,
        p_custody_digest,
        p_created_at
    );
END;
$$;

CREATE TRIGGER airlock_staging_guard_row
    BEFORE UPDATE OR DELETE ON public.airlock_staging_items
    FOR EACH ROW EXECUTE FUNCTION public.fardb_airlock_staging_guard();

CREATE TRIGGER airlock_staging_guard_truncate
    BEFORE TRUNCATE ON public.airlock_staging_items
    FOR EACH STATEMENT EXECUTE FUNCTION public.fardb_airlock_staging_guard();

CREATE TRIGGER airlock_authority_guard_row
    BEFORE INSERT OR UPDATE OR DELETE ON public.airlock_staging_authority
    FOR EACH ROW EXECUTE FUNCTION public.fardb_airlock_authority_guard();

CREATE TRIGGER airlock_authority_guard_truncate
    BEFORE TRUNCATE ON public.airlock_staging_authority
    FOR EACH STATEMENT EXECUTE FUNCTION public.fardb_airlock_authority_guard();

REVOKE ALL ON FUNCTION public.fardb_airlock_staging_guard() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.fardb_airlock_authority_guard() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.fardb_airlock_stage_item_v1(
    VARCHAR, VARCHAR, VARCHAR, VARCHAR, VARCHAR, VARCHAR, VARCHAR, VARCHAR,
    TEXT, TIMESTAMP WITH TIME ZONE, TIMESTAMP WITH TIME ZONE,
    VARCHAR, VARCHAR, INTEGER, VARCHAR
) FROM PUBLIC, fardb_runtime_auth, fardb_runtime_graph, fardb_runtime_coordination;
GRANT EXECUTE ON FUNCTION public.fardb_airlock_stage_item_v1(
    VARCHAR, VARCHAR, VARCHAR, VARCHAR, VARCHAR, VARCHAR, VARCHAR, VARCHAR,
    TEXT, TIMESTAMP WITH TIME ZONE, TIMESTAMP WITH TIME ZONE,
    VARCHAR, VARCHAR, INTEGER, VARCHAR
) TO fardb_runtime_coordination;

ALTER TABLE public.airlock_staging_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.airlock_staging_items FORCE ROW LEVEL SECURITY;
ALTER TABLE public.airlock_staging_authority ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.airlock_staging_authority FORCE ROW LEVEL SECURITY;

REVOKE ALL PRIVILEGES ON TABLE public.airlock_staging_items
    FROM PUBLIC, fardb_runtime_auth, fardb_runtime_graph, fardb_runtime_coordination;
REVOKE ALL PRIVILEGES ON TABLE public.airlock_staging_authority
    FROM PUBLIC, fardb_runtime_auth, fardb_runtime_graph, fardb_runtime_coordination;

GRANT SELECT ON TABLE public.airlock_staging_items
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

GRANT SELECT ON TABLE public.airlock_staging_authority
    TO fardb_runtime_coordination;

CREATE POLICY fardb_coordination_select_v1 ON public.airlock_staging_items
    FOR SELECT TO fardb_runtime_coordination USING (true);
CREATE POLICY fardb_coordination_update_v1 ON public.airlock_staging_items
    FOR UPDATE TO fardb_runtime_coordination USING (true) WITH CHECK (true);

CREATE POLICY fardb_coordination_select_v1 ON public.airlock_staging_authority
    FOR SELECT TO fardb_runtime_coordination USING (true);

COMMIT;
