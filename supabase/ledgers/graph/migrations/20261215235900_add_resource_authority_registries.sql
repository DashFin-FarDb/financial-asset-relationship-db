-- Additive FarDb resource authority registries in the graph ledger (Stage C2).
-- Transaction policy: one atomic forward-only transaction. Preserves frozen grac.v1 tables.
BEGIN;

CREATE TABLE public.assertion_resource_authority (
    assertion_id VARCHAR(36) PRIMARY KEY,
    resource_class VARCHAR(32) NOT NULL,
    owner_tenant_id VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    classified_by VARCHAR(128) NOT NULL,
    classification_source VARCHAR(512) NOT NULL,
    CONSTRAINT fk_assertion_resource_authority_assertion_id
        FOREIGN KEY (assertion_id)
        REFERENCES public.relationship_assertions (id)
        ON DELETE RESTRICT,
    CONSTRAINT ck_assertion_resource_authority_class_owner CHECK (
        (resource_class = 'shared' AND owner_tenant_id IS NULL)
        OR (
            resource_class = 'tenant_private'
            AND owner_tenant_id IS NOT NULL
            AND length(owner_tenant_id) >= 1
            AND length(owner_tenant_id) <= 64
            AND translate(substr(owner_tenant_id, 1, 1), 'abcdefghijklmnopqrstuvwxyz0123456789', '') = ''
            AND translate(owner_tenant_id, 'abcdefghijklmnopqrstuvwxyz0123456789_-', '') = ''
        )
    ),
    CONSTRAINT ck_assertion_resource_authority_classified_by CHECK (
        length(classified_by) >= 1
        AND length(classified_by) <= 128
        AND classified_by = ltrim(rtrim(classified_by))
    ),
    CONSTRAINT ck_assertion_resource_authority_classification_source CHECK (
        length(classification_source) >= 1
        AND length(classification_source) <= 512
        AND classification_source = ltrim(rtrim(classification_source))
    )
);

CREATE INDEX ix_assertion_resource_authority_class_owner
    ON public.assertion_resource_authority (resource_class, owner_tenant_id);

CREATE TABLE public.evidence_resource_authority (
    evidence_id VARCHAR(36) PRIMARY KEY,
    resource_class VARCHAR(32) NOT NULL,
    owner_tenant_id VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    classified_by VARCHAR(128) NOT NULL,
    classification_source VARCHAR(512) NOT NULL,
    CONSTRAINT fk_evidence_resource_authority_evidence_id
        FOREIGN KEY (evidence_id)
        REFERENCES public.relationship_evidence (id)
        ON DELETE RESTRICT,
    CONSTRAINT ck_evidence_resource_authority_class_owner CHECK (
        (resource_class = 'shared' AND owner_tenant_id IS NULL)
        OR (
            resource_class = 'tenant_private'
            AND owner_tenant_id IS NOT NULL
            AND length(owner_tenant_id) >= 1
            AND length(owner_tenant_id) <= 64
            AND translate(substr(owner_tenant_id, 1, 1), 'abcdefghijklmnopqrstuvwxyz0123456789', '') = ''
            AND translate(owner_tenant_id, 'abcdefghijklmnopqrstuvwxyz0123456789_-', '') = ''
        )
    ),
    CONSTRAINT ck_evidence_resource_authority_classified_by CHECK (
        length(classified_by) >= 1
        AND length(classified_by) <= 128
        AND classified_by = ltrim(rtrim(classified_by))
    ),
    CONSTRAINT ck_evidence_resource_authority_classification_source CHECK (
        length(classification_source) >= 1
        AND length(classification_source) <= 512
        AND classification_source = ltrim(rtrim(classification_source))
    )
);

CREATE INDEX ix_evidence_resource_authority_class_owner
    ON public.evidence_resource_authority (resource_class, owner_tenant_id);

CREATE TRIGGER fardb_imm_assertion_resource_authority_u
    BEFORE UPDATE ON public.assertion_resource_authority
    FOR EACH ROW EXECUTE FUNCTION public.grac_v1_reject_mutation();
CREATE TRIGGER fardb_imm_assertion_resource_authority_d
    BEFORE DELETE ON public.assertion_resource_authority
    FOR EACH ROW EXECUTE FUNCTION public.grac_v1_reject_mutation();
CREATE TRIGGER fardb_imm_assertion_resource_authority_t
    BEFORE TRUNCATE ON public.assertion_resource_authority
    FOR EACH STATEMENT EXECUTE FUNCTION public.grac_v1_reject_mutation();

CREATE TRIGGER fardb_imm_evidence_resource_authority_u
    BEFORE UPDATE ON public.evidence_resource_authority
    FOR EACH ROW EXECUTE FUNCTION public.grac_v1_reject_mutation();
CREATE TRIGGER fardb_imm_evidence_resource_authority_d
    BEFORE DELETE ON public.evidence_resource_authority
    FOR EACH ROW EXECUTE FUNCTION public.grac_v1_reject_mutation();
CREATE TRIGGER fardb_imm_evidence_resource_authority_t
    BEFORE TRUNCATE ON public.evidence_resource_authority
    FOR EACH STATEMENT EXECUTE FUNCTION public.grac_v1_reject_mutation();

ALTER TABLE public.assertion_resource_authority ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.assertion_resource_authority FORCE ROW LEVEL SECURITY;
ALTER TABLE public.evidence_resource_authority ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.evidence_resource_authority FORCE ROW LEVEL SECURITY;

REVOKE ALL PRIVILEGES ON TABLE
    public.assertion_resource_authority,
    public.evidence_resource_authority
    FROM PUBLIC, fardb_runtime_auth, fardb_runtime_graph, fardb_runtime_coordination;

GRANT SELECT, INSERT ON TABLE
    public.assertion_resource_authority,
    public.evidence_resource_authority
    TO fardb_runtime_graph;

CREATE POLICY fardb_graph_select_v1 ON public.assertion_resource_authority
    FOR SELECT TO fardb_runtime_graph USING (true);
CREATE POLICY fardb_graph_insert_v1 ON public.assertion_resource_authority
    FOR INSERT TO fardb_runtime_graph WITH CHECK (true);

CREATE POLICY fardb_graph_select_v1 ON public.evidence_resource_authority
    FOR SELECT TO fardb_runtime_graph USING (true);
CREATE POLICY fardb_graph_insert_v1 ON public.evidence_resource_authority
    FOR INSERT TO fardb_runtime_graph WITH CHECK (true);

COMMIT;
