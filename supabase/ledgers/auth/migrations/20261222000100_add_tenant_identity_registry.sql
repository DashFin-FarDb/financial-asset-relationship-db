-- Additive, inactive tenant identity foundation. No historical classifications.
BEGIN;

CREATE TABLE public.tenant_identity_registry (
    tenant_id varchar(36) PRIMARY KEY,
    registration_ref text NOT NULL UNIQUE CHECK (length(btrim(registration_ref)) > 0),
    CONSTRAINT ck_tenant_identity_id CHECK (
        length(tenant_id) = 36 AND substr(tenant_id, 1, 4) = 'tid_'
        AND translate(substr(tenant_id, 5), '0123456789abcdef', '') = ''
    )
);
CREATE TABLE public.tenant_identity_retirements (
    tenant_id varchar(36) PRIMARY KEY REFERENCES public.tenant_identity_registry(tenant_id) ON DELETE RESTRICT,
    retirement_ref text NOT NULL CHECK (length(btrim(retirement_ref)) > 0)
);
CREATE TABLE public.tenant_identity_principals (
    principal_id varchar(32) PRIMARY KEY,
    account_id integer UNIQUE REFERENCES public.user_credentials(id) ON DELETE RESTRICT,
    credential_fingerprint varchar(64) UNIQUE,
    registration_ref text NOT NULL CHECK (length(btrim(registration_ref)) > 0),
    CONSTRAINT ck_tenant_principal_id CHECK (length(principal_id) = 32 AND translate(principal_id, '0123456789abcdef', '') = ''),
    CONSTRAINT ck_tenant_fingerprint CHECK (credential_fingerprint IS NULL OR (length(credential_fingerprint) = 64 AND translate(credential_fingerprint, '0123456789abcdef', '') = '')),
    CONSTRAINT ck_tenant_principal_kind CHECK (
        (account_id IS NOT NULL AND credential_fingerprint IS NULL)
        OR (account_id IS NULL AND credential_fingerprint IS NOT NULL)
    )
);
CREATE TABLE public.tenant_membership_grants (
    grant_id varchar(32) PRIMARY KEY,
    tenant_id varchar(36) NOT NULL REFERENCES public.tenant_identity_registry(tenant_id) ON DELETE RESTRICT,
    principal_id varchar(32) NOT NULL REFERENCES public.tenant_identity_principals(principal_id) ON DELETE RESTRICT,
    grant_ref text NOT NULL CHECK (length(btrim(grant_ref)) > 0),
    CONSTRAINT ck_tenant_grant_id CHECK (length(grant_id) = 32 AND translate(grant_id, '0123456789abcdef', '') = '')
);
CREATE TABLE public.tenant_membership_revocations (
    grant_id varchar(32) PRIMARY KEY REFERENCES public.tenant_membership_grants(grant_id) ON DELETE RESTRICT,
    revocation_ref text NOT NULL CHECK (length(btrim(revocation_ref)) > 0)
);

CREATE FUNCTION public.fardb_tenant_identity_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'tenant identity ledger is immutable';
    END IF;
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'tenant identity transitions require read committed';
    END IF;
    PERFORM pg_advisory_xact_lock(7284100321::bigint);
    IF TG_TABLE_NAME = 'tenant_membership_grants' THEN
        IF EXISTS (SELECT 1 FROM public.tenant_identity_retirements r WHERE r.tenant_id = NEW.tenant_id) THEN
            RAISE EXCEPTION 'tenant is retired';
        END IF;
        IF EXISTS (
            SELECT 1 FROM public.tenant_membership_grants g
            LEFT JOIN public.tenant_membership_revocations r ON r.grant_id = g.grant_id
            WHERE g.tenant_id = NEW.tenant_id AND g.principal_id = NEW.principal_id AND r.grant_id IS NULL
        ) THEN
            RAISE EXCEPTION 'active membership already exists';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION public.fardb_bound_account_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF (TG_OP = 'DELETE' OR NEW.id IS DISTINCT FROM OLD.id OR NEW.username IS DISTINCT FROM OLD.username)
       AND EXISTS (SELECT 1 FROM public.tenant_identity_principals p WHERE p.account_id = OLD.id) THEN
        RAISE EXCEPTION 'registered account identity is immutable';
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END;
$$;

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'tenant_identity_registry', 'tenant_identity_retirements', 'tenant_identity_principals',
        'tenant_membership_grants', 'tenant_membership_revocations'
    ] LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC, fardb_runtime_auth, fardb_runtime_graph, fardb_runtime_coordination', t);
        EXECUTE format('GRANT SELECT ON TABLE public.%I TO fardb_runtime_auth', t);
        EXECUTE format('CREATE POLICY fardb_tenant_read_v1 ON public.%I FOR SELECT TO fardb_runtime_auth USING (true)', t);
        EXECUTE format('CREATE TRIGGER tenant_identity_immutable BEFORE INSERT OR UPDATE OR DELETE ON public.%I FOR EACH ROW EXECUTE FUNCTION public.fardb_tenant_identity_guard()', t);
        EXECUTE format('CREATE TRIGGER tenant_identity_no_truncate BEFORE TRUNCATE ON public.%I FOR EACH STATEMENT EXECUTE FUNCTION public.fardb_tenant_identity_guard()', t);
    END LOOP;
END;
$$;
CREATE TRIGGER tenant_bound_account_immutable BEFORE UPDATE OR DELETE ON public.user_credentials
FOR EACH ROW EXECUTE FUNCTION public.fardb_bound_account_guard();
REVOKE ALL ON FUNCTION public.fardb_tenant_identity_guard() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.fardb_bound_account_guard() FROM PUBLIC;

COMMIT;
