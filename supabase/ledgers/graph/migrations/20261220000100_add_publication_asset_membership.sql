BEGIN;
SET LOCAL search_path = pg_catalog, public;
SET LOCAL row_security = off;
LOCK TABLE public.relationship_projection_publications IN ACCESS EXCLUSIVE MODE;
CREATE TABLE public.publication_asset_membership (
    publication_id VARCHAR(36) NOT NULL PRIMARY KEY,
    record_kind VARCHAR(16) NOT NULL,
    revision_id VARCHAR(36) NOT NULL,
    rebuild_job_id VARCHAR NOT NULL,
    execution_id VARCHAR(64),
    snapshot_attestation_version VARCHAR(16) NOT NULL,
    snapshot_sha256 VARCHAR(64),
    purpose VARCHAR(128) NOT NULL,
    manifest_version SMALLINT,
    asset_count BIGINT,
    asset_ids_json TEXT,
    manifest_sha256 VARCHAR(64),
    CONSTRAINT fk_pam_publication FOREIGN KEY (publication_id)
        REFERENCES public.relationship_projection_publications(id)
        ON DELETE RESTRICT ON UPDATE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT ck_pam_identity CHECK (
        length(trim(publication_id)) > 0 AND length(trim(revision_id)) > 0
        AND length(trim(rebuild_job_id)) > 0 AND length(trim(purpose)) > 0
        AND length(trim(snapshot_attestation_version)) > 0),
    CONSTRAINT ck_pam_shape CHECK (
        (record_kind = 'legacy_marker' AND manifest_version IS NULL AND asset_count IS NULL
            AND asset_ids_json IS NULL AND manifest_sha256 IS NULL)
        OR (record_kind = 'sealed_v1' AND manifest_version IS NOT NULL AND manifest_version = 1
            AND execution_id IS NOT NULL AND length(trim(execution_id)) > 0
            AND snapshot_attestation_version = 'v2' AND purpose = 'financial_graph_current_view'
            AND asset_count IS NOT NULL AND asset_count >= 0 AND asset_ids_json IS NOT NULL
            AND snapshot_sha256 IS NOT NULL AND snapshot_sha256 ~ '^[0-9a-f]{64}$'
            AND manifest_sha256 IS NOT NULL AND manifest_sha256 ~ '^[0-9a-f]{64}$')),
    CONSTRAINT ck_pam_inventory CHECK (record_kind = 'legacy_marker' OR
        (CASE WHEN json_typeof(asset_ids_json::JSON) = 'array'
              THEN json_array_length(asset_ids_json::JSON) = asset_count ELSE FALSE END
         AND ((asset_count = 0) = (asset_ids_json = '[]'))))
);

INSERT INTO public.publication_asset_membership
SELECT p.id, 'legacy_marker', p.revision_id, p.rebuild_job_id, p.execution_id,
       p.snapshot_attestation_version, p.snapshot_sha256, r.purpose, NULL, NULL, NULL, NULL
FROM public.relationship_projection_publications p
LEFT JOIN public.relationship_projection_revisions r ON r.id = p.revision_id;

-- Validate legacy parents before ALTER TABLE. Pending FK events would block DDL.
-- This transaction-local mode ends at COMMIT. Runtime inserts remain initially deferred.
SET CONSTRAINTS public.fk_pam_publication IMMEDIATE;

DO $verify$
BEGIN
    IF (SELECT count(*) FROM public.publication_asset_membership)
        <> (SELECT count(*) FROM public.relationship_projection_publications) THEN
        RAISE EXCEPTION 'legacy publication coverage incomplete';
    END IF;
END;
$verify$;

CREATE FUNCTION public.fardb_verify_membership_v1() RETURNS TRIGGER
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $guard$
BEGIN
    IF pg_catalog.current_setting('transaction_isolation') NOT IN ('repeatable read', 'serializable') THEN
        RAISE EXCEPTION 'fixed publication snapshot required' USING ERRCODE = '23514';
    END IF;
    IF TG_WHEN = 'BEFORE' THEN
        IF (SELECT count(*) FROM public.relationship_projection_publications p WHERE p.id = NEW.publication_id) <> 0 THEN
            RAISE EXCEPTION 'publication already exists' USING ERRCODE = '23514';
        END IF;
    ELSIF NOT EXISTS (
        SELECT 1 FROM public.relationship_projection_publications p
        JOIN public.relationship_projection_revisions r ON r.id = p.revision_id
        JOIN public.rebuild_jobs j ON j.job_id = p.rebuild_job_id
        WHERE p.id = NEW.publication_id AND p.revision_id = NEW.revision_id
          AND r.purpose = NEW.purpose AND p.rebuild_job_id = NEW.rebuild_job_id
          AND p.execution_id = NEW.execution_id AND p.snapshot_sha256 = NEW.snapshot_sha256
          AND p.snapshot_attestation_version = NEW.snapshot_attestation_version
          AND j.execution_id = NEW.execution_id AND j.status = 'succeeded'
          AND j.node_count = NEW.asset_count AND j.snapshot_sha256 = NEW.snapshot_sha256
          AND j.snapshot_attestation_version = NEW.snapshot_attestation_version
    ) THEN
        RAISE EXCEPTION 'unsealed publication' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$guard$;

REVOKE ALL ON FUNCTION public.fardb_verify_membership_v1()
    FROM PUBLIC, fardb_runtime_auth, fardb_runtime_coordination, fardb_runtime_graph;
CREATE TRIGGER fardb_membership_insert_v1 BEFORE INSERT ON public.publication_asset_membership
    FOR EACH ROW EXECUTE FUNCTION public.fardb_verify_membership_v1();
CREATE CONSTRAINT TRIGGER fardb_membership_seal_v1 AFTER INSERT ON public.publication_asset_membership
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.fardb_verify_membership_v1();
CREATE TRIGGER fardb_imm_publication_asset_membership_u BEFORE UPDATE ON public.publication_asset_membership
    FOR EACH ROW EXECUTE FUNCTION public.grac_v1_reject_mutation();
CREATE TRIGGER fardb_imm_publication_asset_membership_d BEFORE DELETE ON public.publication_asset_membership
    FOR EACH ROW EXECUTE FUNCTION public.grac_v1_reject_mutation();
CREATE TRIGGER fardb_imm_publication_asset_membership_t BEFORE TRUNCATE ON public.publication_asset_membership
    FOR EACH STATEMENT EXECUTE FUNCTION public.grac_v1_reject_mutation();

ALTER TABLE public.publication_asset_membership ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.publication_asset_membership FORCE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.publication_asset_membership
    FROM PUBLIC, fardb_runtime_auth, fardb_runtime_coordination, fardb_runtime_graph;
GRANT SELECT, INSERT ON TABLE public.publication_asset_membership TO fardb_runtime_graph;
CREATE POLICY fardb_graph_select_v1 ON public.publication_asset_membership
    FOR SELECT TO fardb_runtime_graph USING (TRUE);
CREATE POLICY fardb_graph_insert_v1 ON public.publication_asset_membership
    FOR INSERT TO fardb_runtime_graph WITH CHECK (
        record_kind = 'sealed_v1' AND NOT EXISTS (
            SELECT 1 FROM public.relationship_projection_publications p WHERE p.id = publication_id
        )
    );
COMMIT;
