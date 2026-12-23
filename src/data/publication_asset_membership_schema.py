"""FarDb publication membership installation and verify-only catalog checks."""

import hashlib

from sqlalchemy import Column, Table, Text, text

from .base import Base

NAME = "publication_asset_membership"
COLUMNS = [
    "publication_id",
    "record_kind",
    "revision_id",
    "rebuild_job_id",
    "execution_id",
    "snapshot_attestation_version",
    "snapshot_sha256",
    "purpose",
    "manifest_version",
    "asset_count",
    "asset_ids_json",
    "manifest_sha256",
]
# Explicit dialect DDL owns the constraints. Register column identities for the privilege matrix.
MEMBERSHIP = Table(NAME, Base.metadata, *(Column(key, Text, primary_key=key == "publication_id") for key in COLUMNS))
INSERT_CHECK = """(((record_kind)::text = 'sealed_v1'::text) AND (NOT (EXISTS ( SELECT 1
   FROM relationship_projection_publications p
  WHERE ((p.id)::text = (publication_asset_membership.publication_id)::text)))))"""
SQLITE_DDL = """CREATE TABLE publication_asset_membership (
    publication_id TEXT NOT NULL PRIMARY KEY,
    record_kind TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    rebuild_job_id TEXT NOT NULL,
    execution_id TEXT,
    snapshot_attestation_version TEXT NOT NULL,
    snapshot_sha256 TEXT,
    purpose TEXT NOT NULL,
    manifest_version INTEGER,
    asset_count INTEGER,
    asset_ids_json TEXT,
    manifest_sha256 TEXT,
    CONSTRAINT fk_pam_publication FOREIGN KEY (publication_id)
        REFERENCES relationship_projection_publications(id)
        ON DELETE RESTRICT ON UPDATE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT ck_pam_identity CHECK (
        length(publication_id)<=36 AND length(revision_id)<=36 AND length(purpose)<=128
        AND length(record_kind)<=16 AND length(execution_id)<=64 AND length(snapshot_sha256)<=64
        AND length(snapshot_attestation_version)<=16 AND length(trim(publication_id)) > 0 AND length(trim(revision_id)) > 0
        AND length(trim(rebuild_job_id)) > 0 AND length(trim(purpose)) > 0
        AND length(trim(snapshot_attestation_version)) > 0),
    CONSTRAINT ck_pam_shape CHECK (
        (record_kind = 'legacy_marker' AND manifest_version IS NULL AND asset_count IS NULL
            AND asset_ids_json IS NULL AND manifest_sha256 IS NULL)
        OR (record_kind = 'sealed_v1' AND manifest_version IS NOT NULL AND manifest_version = 1
            AND execution_id IS NOT NULL AND length(trim(execution_id)) > 0
            AND snapshot_attestation_version = 'v2' AND purpose = 'financial_graph_current_view'
            AND asset_count IS NOT NULL AND typeof(asset_count)='integer' AND asset_count >= 0 AND asset_ids_json IS NOT NULL
            AND snapshot_sha256 IS NOT NULL AND length(snapshot_sha256)=64 AND snapshot_sha256 NOT GLOB '*[^0-9a-f]*'
            AND manifest_sha256 IS NOT NULL AND length(manifest_sha256)=64 AND manifest_sha256 NOT GLOB '*[^0-9a-f]*')),
    CONSTRAINT ck_pam_inventory CHECK (record_kind = 'legacy_marker' OR
        (CASE WHEN json_valid(asset_ids_json) AND json_type(asset_ids_json) = 'array'
              THEN json_array_length(asset_ids_json) = asset_count ELSE FALSE END
         AND ((asset_count = 0) = (asset_ids_json = '[]'))))
)"""
_MARK = """INSERT INTO publication_asset_membership
SELECT p.id, 'legacy_marker', p.revision_id, p.rebuild_job_id, p.execution_id,
       p.snapshot_attestation_version, p.snapshot_sha256, r.purpose, NULL, NULL, NULL, NULL
FROM relationship_projection_publications p
LEFT JOIN relationship_projection_revisions r ON r.id = p.revision_id"""
_GUARDS = tuple(
    f"CREATE TRIGGER fardb_membership_{op.lower()} BEFORE {op} ON {NAME} {condition}"
    "BEGIN SELECT RAISE(ABORT,'immutable publication membership'); END"
    for op, condition in (
        ("UPDATE", ""),
        ("DELETE", ""),
        (
            "INSERT",
            "WHEN NEW.record_kind <> 'sealed_v1' OR EXISTS (SELECT 1 FROM relationship_projection_publications WHERE id=NEW.publication_id) OR EXISTS (SELECT 1 FROM publication_asset_membership WHERE publication_id=NEW.publication_id) ",
        ),
    )
)


def install_sqlite(engine, *, upgrade=False):
    """Install once under an exclusive lock. Never repair a partial registry."""
    with engine.connect() as conn:
        conn.exec_driver_sql("BEGIN EXCLUSIVE")
        existing = conn.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='publication_asset_membership'"
        ).scalar()
        count = conn.exec_driver_sql("SELECT count(*) FROM relationship_projection_publications").scalar_one()
        if existing:
            if upgrade:
                raise RuntimeError("publication membership already installed")
        else:
            if count and not upgrade:
                raise RuntimeError("explicit legacy publication membership upgrade required")
            conn.exec_driver_sql(SQLITE_DDL)
            if count:
                conn.exec_driver_sql(_MARK)
                if conn.exec_driver_sql("SELECT count(*) FROM publication_asset_membership").scalar_one() != count:
                    raise RuntimeError("legacy publication count mismatch")
            for statement in _GUARDS:
                conn.exec_driver_sql(statement)
        _verify_sqlite(conn)
        conn.commit()
        return count


def _verify_sqlite(conn):
    actual = set(
        conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE tbl_name='publication_asset_membership' AND sql IS NOT NULL"
        ).scalars()
    )
    if actual != {SQLITE_DDL, *_GUARDS} or conn.exec_driver_sql("PRAGMA foreign_keys").scalar() != 1:
        raise RuntimeError("invalid publication membership SQLite guards")


_TRIGGERS = [
    "CREATE TRIGGER fardb_membership_insert_v1 BEFORE INSERT ON public.publication_asset_membership FOR EACH ROW EXECUTE FUNCTION fardb_verify_membership_v1()",
    "CREATE CONSTRAINT TRIGGER fardb_membership_seal_v1 AFTER INSERT ON public.publication_asset_membership DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION fardb_verify_membership_v1()",
    "CREATE TRIGGER fardb_imm_publication_asset_membership_u BEFORE UPDATE ON public.publication_asset_membership FOR EACH ROW EXECUTE FUNCTION grac_v1_reject_mutation()",
    "CREATE TRIGGER fardb_imm_publication_asset_membership_d BEFORE DELETE ON public.publication_asset_membership FOR EACH ROW EXECUTE FUNCTION grac_v1_reject_mutation()",
    "CREATE TRIGGER fardb_imm_publication_asset_membership_t BEFORE TRUNCATE ON public.publication_asset_membership FOR EACH STATEMENT EXECUTE FUNCTION grac_v1_reject_mutation()",
]
_BODY_DIGEST = "2676bd630ffc81cd160616899d1b295cc5714b907cc68a0f4d884bfe4a116f07"


# Definitions from the frozen migration, verified against the attested PG15/16
# graph and combined catalogs. Keep SQL literals and operator spelling exact.
_POSTGRES_CHECKS = {
    "ck_pam_identity": (
        "CHECK (((length(TRIM(BOTH FROM publication_id)) > 0) AND (length(TRIM(BOTH FROM revision_id)) > "
        "0) AND (length(TRIM(BOTH FROM rebuild_job_id)) > 0) AND (length(TRIM(BOTH FROM purpose)) > 0) "
        "AND (length(TRIM(BOTH FROM snapshot_attestation_version)) > 0)))"
    ),
    "ck_pam_inventory": (
        "CHECK ((((record_kind)::text = 'legacy_marker'::text) OR (\n"
        "CASE\n"
        "    WHEN (json_typeof((asset_ids_json)::json) = 'array'::text) THEN "
        "(json_array_length((asset_ids_json)::json) = asset_count)\n"
        "    ELSE false\n"
        "END AND ((asset_count = 0) = (asset_ids_json = '[]'::text)))))"
    ),
    "ck_pam_shape": (
        "CHECK (((((record_kind)::text = 'legacy_marker'::text) AND (manifest_version IS NULL) AND "
        "(asset_count IS NULL) AND (asset_ids_json IS NULL) AND (manifest_sha256 IS NULL)) OR "
        "(((record_kind)::text = 'sealed_v1'::text) AND (manifest_version IS NOT NULL) AND "
        "(manifest_version = 1) AND (execution_id IS NOT NULL) AND (length(TRIM(BOTH FROM execution_id)) "
        "> 0) AND ((snapshot_attestation_version)::text = 'v2'::text) AND ((purpose)::text = "
        "'financial_graph_current_view'::text) AND (asset_count IS NOT NULL) AND (asset_count >= 0) AND "
        "(asset_ids_json IS NOT NULL) AND (snapshot_sha256 IS NOT NULL) AND ((snapshot_sha256)::text ~ "
        "'^[0-9a-f]{64}$'::text) AND (manifest_sha256 IS NOT NULL) AND ((manifest_sha256)::text ~ "
        "'^[0-9a-f]{64}$'::text))))"
    ),
}
_POSTGRES_COLUMNS = (
    ("asset_count", "bigint", False),
    ("asset_ids_json", "text", False),
    ("execution_id", "character varying(64)", False),
    ("manifest_sha256", "character varying(64)", False),
    ("manifest_version", "smallint", False),
    ("publication_id", "character varying(36)", True),
    ("purpose", "character varying(128)", True),
    ("rebuild_job_id", "character varying", True),
    ("record_kind", "character varying(16)", True),
    ("revision_id", "character varying(36)", True),
    ("snapshot_attestation_version", "character varying(16)", True),
    ("snapshot_sha256", "character varying(64)", False),
)


def _verify_postgres_table_shape(conn):
    """Check protected table columns and validated CHECK definitions."""
    columns = conn.execute(text("""
        SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod),
               a.attnotnull, a.atthasdef, a.attidentity, a.attgenerated
        FROM pg_catalog.pg_attribute a
        WHERE a.attrelid='public.publication_asset_membership'::regclass
          AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY a.attname COLLATE "C"
    """)).all()
    if columns != [(name, kind, not_null, False, "", "") for name, kind, not_null in _POSTGRES_COLUMNS]:
        raise RuntimeError("invalid publication membership column catalog")

    checks = {
        name: (definition, validated, no_inherit, is_local, parent_count)
        for name, definition, validated, no_inherit, is_local, parent_count in conn.execute(text("""
            SELECT c.conname, pg_catalog.pg_get_constraintdef(c.oid, false),
                   c.convalidated, c.connoinherit, c.conislocal, c.coninhcount
            FROM pg_catalog.pg_constraint c
            WHERE c.conrelid='public.publication_asset_membership'::regclass AND c.contype='c'
        """))
    }
    for name, definition in _POSTGRES_CHECKS.items():
        if checks.get(name) != (definition, True, False, True, 0):
            raise RuntimeError(f"invalid publication membership CHECK: {name}")
    if checks.keys() != _POSTGRES_CHECKS.keys():
        raise RuntimeError("unexpected publication membership CHECK constraints")


def verify_membership(engine):
    """Reject missing, disabled, redefined or elevated membership guards."""
    with engine.connect() as conn:
        if conn.dialect.name == "sqlite":
            _verify_sqlite(conn)
            return
        _verify_postgres_table_shape(conn)
        fk = conn.execute(text("""
            SELECT pg_catalog.pg_get_constraintdef(oid) FROM pg_catalog.pg_constraint
            WHERE conrelid='public.publication_asset_membership'::regclass AND contype='f'
              AND convalidated AND condeferrable AND condeferred
              AND confrelid='public.relationship_projection_publications'::regclass
        """)).scalars().all()
        if fk != [
            "FOREIGN KEY (publication_id) REFERENCES relationship_projection_publications(id) "
            "ON UPDATE RESTRICT ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED"
        ]:
            raise RuntimeError("invalid publication membership foreign key")
        triggers = conn.execute(text("""
            SELECT pg_catalog.pg_get_triggerdef(t.oid), t.tgenabled, n.nspname
            FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_proc p ON p.oid=t.tgfoid
            JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
            WHERE t.tgrelid='public.publication_asset_membership'::regclass AND NOT t.tgisinternal
        """)).all()
        if set(triggers) != {(definition, "O", "public") for definition in _TRIGGERS}:
            raise RuntimeError("invalid publication membership trigger catalog")
        source = conn.execute(text("""
            SELECT p.prosrc FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_language l ON p.prolang=l.oid
            WHERE p.oid='public.fardb_verify_membership_v1()'::regprocedure
            AND p.proowner=(SELECT relowner FROM pg_catalog.pg_class WHERE oid='public.publication_asset_membership'::regclass)
            AND NOT p.prosecdef AND p.provolatile='v' AND l.lanname='plpgsql'
            AND p.proconfig=ARRAY['search_path=pg_catalog']
            AND NOT EXISTS (SELECT FROM pg_catalog.aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                            WHERE a.grantee<>p.proowner)
        """)).scalar_one_or_none()
        if source is None or hashlib.sha256(source.encode()).hexdigest() != _BODY_DIGEST:
            raise RuntimeError("invalid publication membership verifier")
