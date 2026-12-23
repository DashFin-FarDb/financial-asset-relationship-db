"""Attested PostgreSQL qualification for the inactive identity ledger."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from scripts.postgresql_drift import catalog_digest, normalized_managed_catalog
from scripts.postgresql_ledger import PlannedTarget, apply_profile_to_database, load_and_validate_manifest
from src.data.tenant_identity_authority import insert_transition, new_principal_id, new_tenant_id
from tests.integration.postgresql_disposable_cluster import (
    ContainerCliRunner,
    connect_owned_attested,
    create_attested_engine,
    verify_applied_profile,
)
from tests.integration.test_postgresql_ledger_profiles import (
    _bootstrap_roles_and_create_database,
    _database_url,
    _drop_database,
    _ephemeral_postgres_url,
)

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("profile", ["auth", "combined"])
def test_identity_catalog_and_history(profile):
    base = _ephemeral_postgres_url()
    name = "tenant_t1_" + uuid4().hex[:12]
    url = _database_url(base, name)
    manifest = load_and_validate_manifest()
    target = PlannedTarget(
        logical_targets=("auth",) if profile == "auth" else ("auth", "graph", "coordination"),
        profile=profile,
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=url,
    )
    _bootstrap_roles_and_create_database(base, name)
    try:
        with ContainerCliRunner(url) as runner:
            apply_profile_to_database(target, manifest, runner=runner)
        connection = connect_owned_attested(url)
        try:
            with connection.cursor() as cursor:
                digest = catalog_digest(normalized_managed_catalog(cursor, profile))
        finally:
            connection.close()
        assert digest == manifest.catalog_digest_for_profile(profile), f"{profile} catalog digest: {digest}"
        verify_applied_profile(url, manifest, profile)
    finally:
        _drop_database(base, name)


def test_identity_concurrent_grants_and_immutability():
    base = _ephemeral_postgres_url()
    name = "tenant_t1_" + uuid4().hex[:12]
    url = _database_url(base, name)
    manifest = load_and_validate_manifest()
    target = PlannedTarget(
        logical_targets=("auth",),
        profile="auth",
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=url,
    )
    _bootstrap_roles_and_create_database(base, name)
    engine = None
    try:
        with ContainerCliRunner(url) as runner:
            apply_profile_to_database(target, manifest, runner=runner)
        engine = create_attested_engine(url, future=True)
        tenant, principal = new_tenant_id(), new_principal_id()
        with engine.begin() as db:
            insert_transition(db, "tenant_identity_registry", {"tenant_id": tenant, "registration_ref": "synthetic"})
            insert_transition(
                db,
                "tenant_identity_principals",
                {
                    "principal_id": principal,
                    "account_id": None,
                    "credential_fingerprint": "a" * 64,
                    "registration_ref": "x",
                },
            )

        holder_ready, contender_ready, release = Event(), Event(), Event()
        pids = {}

        def grant(*, holder):
            try:
                with engine.begin() as db:
                    pids["holder" if holder else "contender"] = db.execute(text("SELECT pg_backend_pid()")).scalar_one()
                    if not holder:
                        contender_ready.set()
                    insert_transition(
                        db,
                        "tenant_membership_grants",
                        {
                            "grant_id": new_principal_id(),
                            "tenant_id": tenant,
                            "principal_id": principal,
                            "grant_ref": "x",
                        },
                    )
                    if holder:
                        holder_ready.set()
                        assert release.wait(30), "holder release timed out"
                return True
            except DBAPIError:
                if holder:
                    raise
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(grant, holder=True)
            assert holder_ready.wait(15), "holder did not acquire the transition lock"
            second = pool.submit(grant, holder=False)
            try:
                assert contender_ready.wait(15), "contender did not open its transaction"
                deadline = monotonic() + 10
                blocked = False
                while monotonic() < deadline:
                    with engine.connect() as observer:
                        blocked = observer.execute(
                            text("SELECT :holder = ANY(pg_blocking_pids(:contender))"),
                            {"holder": pids["holder"], "contender": pids["contender"]},
                        ).scalar_one()
                    if blocked:
                        break
                    sleep(0.01)
                assert blocked, "independent contender did not wait for the holder"
            finally:
                release.set()
            assert first.result(timeout=15) is True
            assert second.result(timeout=15) is False
        with pytest.raises(DBAPIError), engine.begin() as db:
            db.execute(text("DELETE FROM public.tenant_identity_registry"))
        with pytest.raises(DBAPIError), engine.begin() as db:
            db.execute(text("TRUNCATE public.tenant_membership_revocations"))
    finally:
        if engine is not None:
            engine.dispose()
        _drop_database(base, name)


def test_identity_nonempty_auth_upgrade_and_runtime_denial():
    """Upgrade a populated auth ledger without rewriting the existing account."""
    from dataclasses import replace

    from sqlalchemy import create_engine

    from api.database import bind_database_url, verify_runtime_authority
    from tests.integration.test_postgresql_ledger_profiles import (
        _create_runtime_login,
        _drop_runtime_login,
        _runtime_url,
    )

    base = _ephemeral_postgres_url()
    name = "tenant_t1_" + uuid4().hex[:12]
    url = _database_url(base, name)
    manifest = load_and_validate_manifest()
    prefix = replace(manifest, migrations=tuple(m for m in manifest.migrations if m.timestamp != "20261222000100"))
    target = PlannedTarget(
        logical_targets=("auth",),
        profile="auth",
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=url,
    )
    _bootstrap_roles_and_create_database(base, name)
    engine = runtime = None
    login_created = False
    login, password = "fardb_login_auth", uuid4().hex
    try:
        with ContainerCliRunner(url) as runner:
            apply_profile_to_database(target, prefix, runner=runner)
        engine = create_attested_engine(url, future=True)
        with engine.begin() as db:
            db.execute(
                text("INSERT INTO public.user_credentials (username, hashed_password) VALUES ('synthetic', 'hash')")
            )
            before = tuple(db.execute(text("SELECT * FROM public.user_credentials")).one())
        with ContainerCliRunner(url) as runner:
            apply_profile_to_database(target, manifest, runner=runner)
        verify_applied_profile(url, manifest, "auth")
        with engine.begin() as db:
            assert tuple(db.execute(text("SELECT * FROM public.user_credentials")).one()) == before
            tenant = new_tenant_id()
            insert_transition(db, "tenant_identity_registry", {"tenant_id": tenant, "registration_ref": "synthetic"})
        _create_runtime_login(base, login, ("fardb_runtime_auth",), password)
        login_created = True
        runtime_url = _runtime_url(url, login, password)
        runtime = create_engine(runtime_url)
        with bind_database_url(runtime_url):
            verify_runtime_authority()
        # A disposable privilege drift must be detected before restoring the catalog.
        from src.data.database import SchemaCompatibilityError

        with engine.begin() as db:
            db.execute(text("GRANT UPDATE ON public.tenant_identity_registry TO fardb_runtime_auth"))
        try:
            with bind_database_url(runtime_url), pytest.raises(SchemaCompatibilityError):
                verify_runtime_authority()
        finally:
            with engine.begin() as db:
                db.execute(text("REVOKE UPDATE ON public.tenant_identity_registry FROM fardb_runtime_auth"))
        with bind_database_url(runtime_url):
            verify_runtime_authority()
        with engine.begin() as db:
            insert_transition(
                db,
                "tenant_identity_principals",
                {
                    "principal_id": new_principal_id(),
                    "account_id": 1,
                    "credential_fingerprint": None,
                    "registration_ref": "synthetic",
                },
            )
        for statement in (
            "UPDATE public.user_credentials SET username = 'reassigned' WHERE id = 1",
            "DELETE FROM public.user_credentials WHERE id = 1",
        ):
            with pytest.raises(DBAPIError), engine.begin() as db:
                db.execute(text(statement))
        with runtime.begin() as db:
            assert db.execute(text("SELECT tenant_id FROM public.tenant_identity_registry")).scalar_one() == tenant
        for statement in (
            "INSERT INTO public.tenant_identity_registry VALUES ('tid_00000000000000000000000000000000', 'denied')",
            "UPDATE public.tenant_identity_registry SET registration_ref = 'denied'",
            "DELETE FROM public.tenant_identity_registry",
            "TRUNCATE public.tenant_identity_registry",
        ):
            with pytest.raises(DBAPIError), runtime.begin() as db:
                db.execute(text(statement))
        with engine.connect() as db:
            with db.begin():
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
                from src.data.tenant_identity_authority import state_digest

                assert len(state_digest(db)) == 64
    finally:
        if runtime is not None:
            runtime.dispose()
        if engine is not None:
            engine.dispose()
        try:
            _drop_database(base, name)
        finally:
            if login_created:
                _drop_runtime_login(base, login)


def test_identity_mixed_version_authority_incompatibility():
    """Prove both mixed-version combinations fail closed at runtime authority verification."""
    from dataclasses import replace

    from sqlalchemy import create_engine

    from api.database import bind_database_url, verify_runtime_authority
    from src.data.database import SchemaCompatibilityError
    from tests.integration.test_postgresql_ledger_profiles import (
        _create_runtime_login,
        _drop_runtime_login,
        _runtime_url,
    )

    base = _ephemeral_postgres_url()
    name = "tenant_t1_" + uuid4().hex[:12]
    url = _database_url(base, name)
    manifest = load_and_validate_manifest()
    prefix = replace(manifest, migrations=tuple(m for m in manifest.migrations if m.timestamp != "20261222000100"))
    target = PlannedTarget(
        logical_targets=("auth",),
        profile="auth",
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=url,
    )
    _bootstrap_roles_and_create_database(base, name)
    runtime = None
    login_created = False
    login, password = "fardb_login_auth", uuid4().hex
    try:
        # 1. Pre-T1 schema with T1 verifier: must fail closed with SchemaCompatibilityError (not UndefinedFunction).
        with ContainerCliRunner(url) as runner:
            apply_profile_to_database(target, prefix, runner=runner)
        _create_runtime_login(base, login, ("fardb_runtime_auth",), password)
        login_created = True
        runtime_url = _runtime_url(url, login, password)
        with bind_database_url(runtime_url), pytest.raises(SchemaCompatibilityError):
            verify_runtime_authority()

        # 2. Upgrade to T1 schema: T1 verifier passes, while pre-T1 auth_routines_absent check rejects the trigger.
        with ContainerCliRunner(url) as runner:
            apply_profile_to_database(target, manifest, runner=runner)
        with bind_database_url(runtime_url):
            verify_runtime_authority()

        runtime = create_engine(runtime_url)
        with runtime.connect() as db:
            old_auth_routines_absent = db.execute(
                text(
                    "SELECT NOT EXISTS (SELECT 1 FROM pg_trigger AS trigger "
                    "JOIN pg_class AS rel ON rel.oid = trigger.tgrelid "
                    "JOIN pg_namespace AS namespace ON namespace.oid = rel.relnamespace "
                    "WHERE namespace.nspname = current_schema() AND rel.relname = 'user_credentials' "
                    "AND NOT trigger.tgisinternal)"
                )
            ).scalar_one()
        assert old_auth_routines_absent is False
    finally:
        if runtime is not None:
            runtime.dispose()
        try:
            _drop_database(base, name)
        finally:
            if login_created:
                _drop_runtime_login(base, login)


def test_identity_lifecycle_revocation_regrant_and_retirement():
    """Exercise full PostgreSQL revocation, re-grant, retirement, retired-ID reuse, and immutability."""
    base = _ephemeral_postgres_url()
    name = "tenant_t1_" + uuid4().hex[:12]
    url = _database_url(base, name)
    manifest = load_and_validate_manifest()
    target = PlannedTarget(
        logical_targets=("auth",),
        profile="auth",
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=url,
    )
    _bootstrap_roles_and_create_database(base, name)
    engine = None
    try:
        with ContainerCliRunner(url) as runner:
            apply_profile_to_database(target, manifest, runner=runner)
        engine = create_attested_engine(url, future=True)
        tenant, principal = new_tenant_id(), new_principal_id()
        grant1, grant2 = new_principal_id(), new_principal_id()

        with engine.begin() as db:
            insert_transition(db, "tenant_identity_registry", {"tenant_id": tenant, "registration_ref": "lifecycle-t1"})
            insert_transition(
                db,
                "tenant_identity_principals",
                {
                    "principal_id": principal,
                    "account_id": None,
                    "credential_fingerprint": "b" * 64,
                    "registration_ref": "lifecycle-p1",
                },
            )
            insert_transition(
                db,
                "tenant_membership_grants",
                {"grant_id": grant1, "tenant_id": tenant, "principal_id": principal, "grant_ref": "grant-1"},
            )

        # Duplicate active grant must fail.
        with pytest.raises(DBAPIError), engine.begin() as db:
            insert_transition(
                db,
                "tenant_membership_grants",
                {"grant_id": new_principal_id(), "tenant_id": tenant, "principal_id": principal, "grant_ref": "dup-1"},
            )

        # Revoke grant1; duplicate revocation must fail.
        with engine.begin() as db:
            insert_transition(db, "tenant_membership_revocations", {"grant_id": grant1, "revocation_ref": "rev-1"})
        with pytest.raises(DBAPIError), engine.begin() as db:
            insert_transition(db, "tenant_membership_revocations", {"grant_id": grant1, "revocation_ref": "rev-dup"})

        # Re-grant after revocation must succeed, and a second active grant while grant2 is active must fail.
        with engine.begin() as db:
            insert_transition(
                db,
                "tenant_membership_grants",
                {"grant_id": grant2, "tenant_id": tenant, "principal_id": principal, "grant_ref": "grant-2"},
            )
        with pytest.raises(DBAPIError), engine.begin() as db:
            insert_transition(
                db,
                "tenant_membership_grants",
                {"grant_id": new_principal_id(), "tenant_id": tenant, "principal_id": principal, "grant_ref": "dup-2"},
            )

        # Revoke grant2 and retire tenant; duplicate retirement must fail.
        with engine.begin() as db:
            insert_transition(db, "tenant_membership_revocations", {"grant_id": grant2, "revocation_ref": "rev-2"})
            insert_transition(db, "tenant_identity_retirements", {"tenant_id": tenant, "retirement_ref": "retire-1"})
        with pytest.raises(DBAPIError), engine.begin() as db:
            insert_transition(db, "tenant_identity_retirements", {"tenant_id": tenant, "retirement_ref": "retire-dup"})

        # Retired tenant ID reuse must fail.
        with pytest.raises(DBAPIError), engine.begin() as db:
            insert_transition(db, "tenant_identity_registry", {"tenant_id": tenant, "registration_ref": "reuse-t1"})

        # Re-grant after retirement must fail even though prior grants were revoked.
        with pytest.raises(DBAPIError), engine.begin() as db:
            insert_transition(
                db,
                "tenant_membership_grants",
                {
                    "grant_id": new_principal_id(),
                    "tenant_id": tenant,
                    "principal_id": principal,
                    "grant_ref": "post-ret",
                },
            )

        # UPDATE immutability and READ COMMITTED isolation guard must hold.
        for statement in (
            "UPDATE public.tenant_identity_registry SET registration_ref = 'mutated'",
            "UPDATE public.tenant_membership_revocations SET revocation_ref = 'mutated'",
        ):
            with pytest.raises(DBAPIError), engine.begin() as db:
                db.execute(text(statement))

        with pytest.raises(DBAPIError), engine.connect() as db:
            with db.begin():
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
                insert_transition(
                    db,
                    "tenant_identity_registry",
                    {"tenant_id": new_tenant_id(), "registration_ref": "non-rc-write"},
                )
    finally:
        if engine is not None:
            engine.dispose()
        _drop_database(base, name)


def test_identity_concurrent_grant_vs_retirement_and_revocation():
    """Prove separate real connections serialize grant vs. retirement and grant vs. revocation."""
    base = _ephemeral_postgres_url()
    name = "tenant_t1_" + uuid4().hex[:12]
    url = _database_url(base, name)
    manifest = load_and_validate_manifest()
    target = PlannedTarget(
        logical_targets=("auth",),
        profile="auth",
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=url,
    )
    _bootstrap_roles_and_create_database(base, name)
    engine = None
    try:
        with ContainerCliRunner(url) as runner:
            apply_profile_to_database(target, manifest, runner=runner)
        engine = create_attested_engine(url, future=True)
        tenant_ret, tenant_rev = new_tenant_id(), new_tenant_id()
        principal, active_grant = new_principal_id(), new_principal_id()
        with engine.begin() as db:
            insert_transition(
                db, "tenant_identity_registry", {"tenant_id": tenant_ret, "registration_ref": "conc-retire"}
            )
            insert_transition(
                db, "tenant_identity_registry", {"tenant_id": tenant_rev, "registration_ref": "conc-revoke"}
            )
            insert_transition(
                db,
                "tenant_identity_principals",
                {
                    "principal_id": principal,
                    "account_id": None,
                    "credential_fingerprint": "c" * 64,
                    "registration_ref": "conc-p",
                },
            )
            insert_transition(
                db,
                "tenant_membership_grants",
                {"grant_id": active_grant, "tenant_id": tenant_rev, "principal_id": principal, "grant_ref": "initial"},
            )

        def run_race(holder_table, holder_values, contender_values):
            holder_ready, contender_ready, release = Event(), Event(), Event()
            pids = {}

            def holder_fn():
                with engine.begin() as db:
                    pids["holder"] = db.execute(text("SELECT pg_backend_pid()")).scalar_one()
                    insert_transition(db, holder_table, holder_values)
                    holder_ready.set()
                    assert release.wait(30), "holder release timed out"
                return True

            def contender_fn():
                try:
                    with engine.begin() as db:
                        pids["contender"] = db.execute(text("SELECT pg_backend_pid()")).scalar_one()
                        contender_ready.set()
                        insert_transition(db, "tenant_membership_grants", contender_values)
                    return True
                except DBAPIError:
                    return False

            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(holder_fn)
                assert holder_ready.wait(15), "holder did not acquire transition lock"
                second = pool.submit(contender_fn)
                try:
                    assert contender_ready.wait(15), "contender did not open transaction"
                    deadline = monotonic() + 10
                    blocked = False
                    while monotonic() < deadline:
                        with engine.connect() as observer:
                            blocked = observer.execute(
                                text("SELECT :holder = ANY(pg_blocking_pids(:contender))"),
                                {"holder": pids["holder"], "contender": pids["contender"]},
                            ).scalar_one()
                        if blocked:
                            break
                        sleep(0.01)
                    assert blocked, "contender did not block on holder advisory lock"
                finally:
                    release.set()
                assert first.result(timeout=15) is True
                return second.result(timeout=15)

        # Case A: Concurrent retirement commits while grant waits -> grant must fail after unblock.
        assert (
            run_race(
                "tenant_identity_retirements",
                {"tenant_id": tenant_ret, "retirement_ref": "conc-retire-ref"},
                {
                    "grant_id": new_principal_id(),
                    "tenant_id": tenant_ret,
                    "principal_id": principal,
                    "grant_ref": "grant-vs-retire",
                },
            )
            is False
        )

        # Case B: Concurrent revocation commits while re-grant waits -> re-grant must succeed after unblock.
        regrant_id = new_principal_id()
        assert (
            run_race(
                "tenant_membership_revocations",
                {"grant_id": active_grant, "revocation_ref": "conc-revoke-ref"},
                {
                    "grant_id": regrant_id,
                    "tenant_id": tenant_rev,
                    "principal_id": principal,
                    "grant_ref": "regrant-vs-revoke",
                },
            )
            is True
        )
        with engine.connect() as db:
            persisted = db.execute(
                text("SELECT COUNT(*) FROM public.tenant_membership_grants WHERE grant_id = :gid"),
                {"gid": regrant_id},
            ).scalar_one()
        assert persisted == 1
    finally:
        if engine is not None:
            engine.dispose()
        _drop_database(base, name)


def test_t3_coordination_populated_upgrade_and_unexpected_schema_rejection() -> None:
    """Verify populated coordination upgrade parity and fail-closed rejection of unexpected existing schema."""
    from dataclasses import replace
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import create_engine

    from scripts.postgresql_ledger import SupabaseCliError
    from src.data.database import (
        COORDINATION_RUNTIME_CAPABILITY,
        verify_database_schema,
        verify_runtime_database_authority,
    )
    from tests.integration.test_postgresql_ledger_profiles import (
        _create_runtime_login,
        _drop_runtime_login,
        _runtime_url,
    )

    base = _ephemeral_postgres_url()
    name = "tenant_t3_upg_" + uuid4().hex[:12]
    unexpected_name = "tenant_t3_unexp_" + uuid4().hex[:12]
    url = _database_url(base, name)
    unexpected_url = _database_url(base, unexpected_name)
    manifest = load_and_validate_manifest()
    prefix = replace(manifest, migrations=tuple(m for m in manifest.migrations if m.timestamp != "20261222000200"))
    target = PlannedTarget(
        logical_targets=("coordination",),
        profile="coordination",
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=url,
    )
    unexpected_target = PlannedTarget(
        logical_targets=("coordination",),
        profile="coordination",
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=unexpected_url,
    )
    _bootstrap_roles_and_create_database(base, name)
    _bootstrap_roles_and_create_database(base, unexpected_name)
    engine = runtime_coord = unexpected_engine = None
    login_created = False
    coord_login, coord_password = "fardb_login_coordination", uuid4().hex
    try:
        with ContainerCliRunner(url) as runner:
            apply_profile_to_database(target, prefix, runner=runner)
        engine = create_attested_engine(url, future=True)
        now = datetime.now(timezone.utc)
        with engine.begin() as db:
            db.execute(
                text(
                    "INSERT INTO public.distributed_locks (lock_name, holder_id, expires_at, created_at, updated_at) "
                    "VALUES ('t3-upgrade-lock', 'holder-1', :exp, :now, :now)"
                ),
                {"exp": now + timedelta(minutes=5), "now": now},
            )
            before_lock = tuple(db.execute(text("SELECT * FROM public.distributed_locks")).one())

        with ContainerCliRunner(url) as runner:
            apply_profile_to_database(target, manifest, runner=runner)
        verify_applied_profile(url, manifest, "coordination")

        with engine.connect() as db:
            assert tuple(db.execute(text("SELECT * FROM public.distributed_locks")).one()) == before_lock

        _create_runtime_login(base, coord_login, ("fardb_runtime_coordination",), coord_password)
        login_created = True
        runtime_coord = create_engine(_runtime_url(url, coord_login, coord_password), future=True)
        verify_database_schema(
            runtime_coord,
            required_capabilities=(COORDINATION_RUNTIME_CAPABILITY,),
            combined_topology=False,
            require_login_principals=True,
        )
        verify_runtime_database_authority(
            runtime_coord,
            required_capabilities=(COORDINATION_RUNTIME_CAPABILITY,),
            combined_topology=False,
        )

        # Unexpected pre-existing airlock_staging_items table must fail closed rather than be silently adopted.
        with ContainerCliRunner(unexpected_url) as runner:
            apply_profile_to_database(unexpected_target, prefix, runner=runner)
        unexpected_engine = create_attested_engine(unexpected_url, future=True)
        with unexpected_engine.begin() as db:
            db.execute(text("CREATE TABLE public.airlock_staging_items (id integer PRIMARY KEY)"))
        with ContainerCliRunner(unexpected_url) as runner, pytest.raises(SupabaseCliError):
            apply_profile_to_database(unexpected_target, manifest, runner=runner)
    finally:
        if runtime_coord is not None:
            runtime_coord.dispose()
        if engine is not None:
            engine.dispose()
        if unexpected_engine is not None:
            unexpected_engine.dispose()
        if login_created:
            _drop_runtime_login(base, coord_login)
        _drop_database(base, name)
        _drop_database(base, unexpected_name)


def test_t3_coordination_role_isolation_and_append_only_denials() -> None:
    """Verify append-only receipt privileges, immutable staging envelopes, lock preservation, and role isolation."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import create_engine

    from tests.integration.test_postgresql_ledger_profiles import (
        _create_runtime_login,
        _drop_runtime_login,
        _runtime_url,
    )

    base = _ephemeral_postgres_url()
    name = "tenant_t3_priv_" + uuid4().hex[:12]
    url = _database_url(base, name)
    manifest = load_and_validate_manifest()
    target = PlannedTarget(
        logical_targets=("auth", "graph", "coordination"),
        profile="combined",
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=url,
    )
    _bootstrap_roles_and_create_database(base, name)
    coord_engine = auth_engine = graph_engine = None
    created_logins: list[str] = []
    try:
        with ContainerCliRunner(url) as runner:
            apply_profile_to_database(target, manifest, runner=runner)
        verify_applied_profile(url, manifest, "combined")

        passwords = {
            "fardb_login_coordination": uuid4().hex,
            "fardb_login_auth": uuid4().hex,
            "fardb_login_graph": uuid4().hex,
        }
        for login_name, role_name in (
            ("fardb_login_coordination", "fardb_runtime_coordination"),
            ("fardb_login_auth", "fardb_runtime_auth"),
            ("fardb_login_graph", "fardb_runtime_graph"),
        ):
            _create_runtime_login(base, login_name, (role_name,), passwords[login_name])
            created_logins.append(login_name)

        coord_engine = create_engine(
            _runtime_url(url, "fardb_login_coordination", passwords["fardb_login_coordination"]),
            future=True,
        )
        auth_engine = create_engine(
            _runtime_url(url, "fardb_login_auth", passwords["fardb_login_auth"]),
            future=True,
        )
        graph_engine = create_engine(
            _runtime_url(url, "fardb_login_graph", passwords["fardb_login_graph"]),
            future=True,
        )

        now = datetime.now(timezone.utc)
        tenant_id = "tid_" + "a" * 32
        digest = "1" * 64
        raw_sha = "2" * 64
        principal_id = "3" * 32
        grant_id = "4" * 32
        custody_digest = "5" * 64

        # 1. Existing distributed_locks authority is preserved for fardb_runtime_coordination.
        with coord_engine.begin() as db:
            db.execute(
                text(
                    "INSERT INTO public.distributed_locks (lock_name, holder_id, expires_at, created_at, updated_at) "
                    "VALUES ('lock-1', 'h1', :exp, :now, :now)"
                ),
                {"exp": now + timedelta(minutes=1), "now": now},
            )
            db.execute(text("UPDATE public.distributed_locks SET holder_id = 'h2' WHERE lock_name = 'lock-1'"))
            db.execute(text("DELETE FROM public.distributed_locks WHERE lock_name = 'lock-1'"))

        # 2. Seed an earlier committed historical row (without receipt) as migration owner.
        owner_engine = create_attested_engine(url, future=True)
        try:
            with owner_engine.begin() as db:
                db.execute(
                    text(
                        "INSERT INTO public.airlock_staging_items "
                        "(tenant_id, staging_id, delivery_key, state, envelope_digest_sha256, raw_packet_sha256, "
                        "source_id, actor_id, payload_metadata_json, created_at, updated_at) "
                        "VALUES (:tid, 'sid-hist-earlier', 'dk-hist-earlier', 'PROPOSED', :dig, :raw, "
                        "'src-hist', 'actor-hist', '{}', :now, :now)"
                    ),
                    {"tid": tenant_id, "dig": digest, "raw": raw_sha, "now": now},
                )
            # Even migration owner cannot insert a receipt with mismatched delivery_key / envelope_digest_sha256.
            with pytest.raises(DBAPIError), owner_engine.begin() as db:
                db.execute(
                    text(
                        "INSERT INTO public.airlock_staging_authority "
                        "(tenant_id, staging_id, delivery_key, envelope_digest_sha256, registry_principal_id, "
                        "grant_id, custody_sequence, custody_digest, created_at) "
                        "VALUES (:tid, 'sid-hist-earlier', 'dk-forged', :forged, :pid, :gid, 1, :cdig, :now)"
                    ),
                    {
                        "tid": tenant_id,
                        "forged": "f" * 64,
                        "pid": principal_id,
                        "gid": grant_id,
                        "cdig": custody_digest,
                        "now": now,
                    },
                )
        finally:
            owner_engine.dispose()

        # 3. Direct restricted-role SQL INSERT into either table is denied (even after updating historical row version).
        with pytest.raises(DBAPIError), coord_engine.begin() as db:
            db.execute(
                text(
                    "INSERT INTO public.airlock_staging_items "
                    "(tenant_id, staging_id, delivery_key, state, envelope_digest_sha256, raw_packet_sha256, "
                    "source_id, actor_id, payload_metadata_json, created_at, updated_at) "
                    "VALUES (:tid, 'sid-raw', 'dk-raw', 'PROPOSED', :dig, :raw, 'src-1', 'actor-1', '{}', :now, :now)"
                ),
                {"tid": tenant_id, "dig": digest, "raw": raw_sha, "now": now},
            )
        with pytest.raises(DBAPIError), coord_engine.begin() as db:
            db.execute(
                text(
                    "UPDATE public.airlock_staging_items SET updated_at = :now "
                    "WHERE tenant_id = :tid AND staging_id = 'sid-hist-earlier'"
                ),
                {"tid": tenant_id, "now": now + timedelta(seconds=1)},
            )
            db.execute(
                text(
                    "INSERT INTO public.airlock_staging_authority "
                    "(tenant_id, staging_id, delivery_key, envelope_digest_sha256, registry_principal_id, "
                    "grant_id, custody_sequence, custody_digest, created_at) "
                    "VALUES (:tid, 'sid-hist-earlier', 'dk-hist-earlier', :dig, :pid, :gid, 1, :cdig, :now)"
                ),
                {
                    "tid": tenant_id,
                    "dig": digest,
                    "pid": principal_id,
                    "gid": grant_id,
                    "cdig": custody_digest,
                    "now": now,
                },
            )
        # Calling atomic helper against an earlier committed historical item must fail (no upsert) with zero receipt.
        with pytest.raises(DBAPIError), coord_engine.begin() as db:
            db.execute(
                text(
                    "SELECT public.fardb_airlock_stage_item_v1("
                    ":tid, 'sid-hist-earlier', 'dk-hist-earlier', 'PROPOSED', :dig, :raw, "
                    "'src-hist', 'actor-hist', '{}', :now, :now, :pid, :gid, 1, :cdig)"
                ),
                {
                    "tid": tenant_id,
                    "dig": digest,
                    "raw": raw_sha,
                    "pid": principal_id,
                    "gid": grant_id,
                    "cdig": custody_digest,
                    "now": now,
                },
            )
        with coord_engine.connect() as db:
            assert (
                db.execute(
                    text("SELECT COUNT(*) FROM public.airlock_staging_authority WHERE staging_id = 'sid-hist-earlier'")
                ).scalar_one()
                == 0
            )

        # 4. Valid atomic creation via hardened SECURITY DEFINER helper, plus lifecycle UPDATE.
        with coord_engine.begin() as db:
            db.execute(
                text(
                    "SELECT public.fardb_airlock_stage_item_v1("
                    ":tid, 'sid-1', 'dk-1', 'PROPOSED', :dig, :raw, "
                    "'src-1', 'actor-1', '{}', :now, :now, :pid, :gid, 1, :cdig)"
                ),
                {
                    "tid": tenant_id,
                    "dig": digest,
                    "raw": raw_sha,
                    "pid": principal_id,
                    "gid": grant_id,
                    "cdig": custody_digest,
                    "now": now,
                },
            )
            db.execute(
                text(
                    "UPDATE public.airlock_staging_items SET state = 'ESCALATED', updated_at = :now "
                    "WHERE tenant_id = :tid AND staging_id = 'sid-1'"
                ),
                {"tid": tenant_id, "now": now + timedelta(seconds=1)},
            )

        # 5. Append-only receipt denials (UPDATE, DELETE, TRUNCATE) and immutable envelope/delete denials.
        denied_coord_statements = (
            "UPDATE public.airlock_staging_authority SET grant_id = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'",
            "DELETE FROM public.airlock_staging_authority",
            "TRUNCATE public.airlock_staging_authority",
            "UPDATE public.airlock_staging_items SET actor_id = 'tampered'",
            'UPDATE public.airlock_staging_items SET payload_metadata_json = \'{"tampered": "yes"}\'',
            "DELETE FROM public.airlock_staging_items",
            "TRUNCATE public.airlock_staging_items",
        )
        for statement in denied_coord_statements:
            with pytest.raises(DBAPIError), coord_engine.begin() as db:
                db.execute(text(statement))

        # 6. Atomic rollback on partial failure (invalid grant_id or forbidden initial state) leaves zero orphan rows.
        for bad_sid, bad_state, bad_grant in (
            ("sid-orphan-grant", "PROPOSED", "BAD_GRANT"),
            ("sid-orphan-state", "EMITTED", grant_id),
        ):
            with pytest.raises(DBAPIError), coord_engine.begin() as db:
                db.execute(
                    text(
                        "SELECT public.fardb_airlock_stage_item_v1("
                        ":tid, :sid, :dk, :st, :dig, :raw, "
                        "'src-1', 'actor-1', '{}', :now, :now, :pid, :gid, 1, :cdig)"
                    ),
                    {
                        "tid": tenant_id,
                        "sid": bad_sid,
                        "dk": f"dk-{bad_sid}",
                        "st": bad_state,
                        "dig": digest,
                        "raw": raw_sha,
                        "pid": principal_id,
                        "gid": bad_grant,
                        "cdig": custody_digest,
                        "now": now,
                    },
                )
        with coord_engine.connect() as db:
            orphan_count = db.execute(
                text(
                    "SELECT COUNT(*) FROM public.airlock_staging_items "
                    "WHERE staging_id IN ('sid-orphan-grant', 'sid-orphan-state')"
                )
            ).scalar_one()
        assert orphan_count == 0

        # 7. Concurrent duplicate creation via atomic helper: exactly one succeeds, one fails with conflict.
        def _stage_dup() -> bool:
            try:
                with coord_engine.begin() as db:
                    db.execute(
                        text(
                            "SELECT public.fardb_airlock_stage_item_v1("
                            ":tid, 'sid-conc-dup', 'dk-conc-dup', 'PROPOSED', :dig, :raw, "
                            "'src-1', 'actor-1', '{}', :now, :now, :pid, :gid, 1, :cdig)"
                        ),
                        {
                            "tid": tenant_id,
                            "dig": digest,
                            "raw": raw_sha,
                            "pid": principal_id,
                            "gid": grant_id,
                            "cdig": custody_digest,
                            "now": now,
                        },
                    )
                return True
            except DBAPIError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            dup_results = [f.result(timeout=15) for f in (pool.submit(_stage_dup), pool.submit(_stage_dup))]
        assert sorted(dup_results) == [False, True]
        with coord_engine.connect() as db:
            assert (
                db.execute(
                    text("SELECT COUNT(*) FROM public.airlock_staging_items WHERE staging_id = 'sid-conc-dup'")
                ).scalar_one()
                == 1
            )
            assert (
                db.execute(
                    text("SELECT COUNT(*) FROM public.airlock_staging_authority WHERE staging_id = 'sid-conc-dup'")
                ).scalar_one()
                == 1
            )

        # 8. Auth and graph runtime roles have ZERO privileges on airlock tables and atomic staging helper.
        for other_engine in (auth_engine, graph_engine):
            for statement in (
                "SELECT * FROM public.airlock_staging_items",
                "SELECT * FROM public.airlock_staging_authority",
                (
                    "SELECT public.fardb_airlock_stage_item_v1("
                    "'tid_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'sid-x', 'dk-x', 'PROPOSED', "
                    "'1111111111111111111111111111111111111111111111111111111111111111', "
                    "'2222222222222222222222222222222222222222222222222222222222222222', "
                    "'src', 'act', '{}', now(), now(), "
                    "'33333333333333333333333333333333', '44444444444444444444444444444444', 1, "
                    "'5555555555555555555555555555555555555555555555555555555555555555')"
                ),
            ):
                with pytest.raises(DBAPIError), other_engine.connect() as db:
                    db.execute(text(statement))
    finally:
        for eng in (coord_engine, auth_engine, graph_engine):
            if eng is not None:
                eng.dispose()
        for login_name in created_logins:
            _drop_runtime_login(base, login_name)
        _drop_database(base, name)


def test_t3_postgres_end_to_end_staging_historical_denial_concurrent_retry_and_interrupted_ack(tmp_path) -> None:
    """Verify PG end-to-end staging, historical denial, interrupted ack, and concurrent retry with single effect."""
    import hashlib
    import shutil
    import subprocess
    from datetime import datetime, timezone
    from pathlib import Path

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from src.data.resource_authority import (
        TenantAuthorityConfig,
        authorize_human_principal,
        bind_tenant_identity_authority,
        dispose_tenant_authority_engines,
        mint_tenant_authority_scope,
    )
    from src.data.scoped_assertion_repository import ScopedAssertionRepository
    from src.data.tenant_identity_authority import Checkpoint, state_digest
    from src.governance.relationship_assertion import AssertionProposal, AuthorityContext
    from src.ingestion.outbox_emitter import compute_envelope_digest
    from src.ingestion.staging_models import AirlockAuthorityError, AirlockStagingCreate, AirlockStagingItem
    from src.ingestion.staging_repository import AirlockStagingRepository, StagingTenantBinding
    from tests.integration.test_postgresql_ledger_profiles import (
        _create_runtime_login,
        _drop_runtime_login,
        _runtime_url,
    )

    base = _ephemeral_postgres_url()
    name = "tenant_t3_e2e_" + uuid4().hex[:12]
    url = _database_url(base, name)
    manifest = load_and_validate_manifest()
    target = PlannedTarget(
        logical_targets=("auth", "graph", "coordination"),
        profile="combined",
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=url,
    )
    _bootstrap_roles_and_create_database(base, name)
    owner_engine = auth_engine = graph_engine = coord_engine = None
    created_logins: list[str] = []
    try:
        with ContainerCliRunner(url) as runner:
            apply_profile_to_database(target, manifest, runner=runner)
        owner_engine = create_attested_engine(url, future=True)

        tenant_alpha = new_tenant_id()
        proposer_pid = new_principal_id()
        reviewer_pid = new_principal_id()
        proposer_grant = new_principal_id()
        reviewer_grant = new_principal_id()
        with owner_engine.begin() as db:
            proposer_acct = db.execute(
                text(
                    "INSERT INTO public.user_credentials (username, hashed_password, disabled) "
                    "VALUES ('pg_proposer', 'hash', 0) RETURNING id"
                )
            ).scalar_one()
            reviewer_acct = db.execute(
                text(
                    "INSERT INTO public.user_credentials (username, hashed_password, disabled) "
                    "VALUES ('pg_reviewer', 'hash', 0) RETURNING id"
                )
            ).scalar_one()
            insert_transition(db, "tenant_identity_registry", {"tenant_id": tenant_alpha, "registration_ref": "alpha"})
            insert_transition(
                db,
                "tenant_identity_principals",
                {
                    "principal_id": proposer_pid,
                    "account_id": int(proposer_acct),
                    "credential_fingerprint": None,
                    "registration_ref": "proposer",
                },
            )
            insert_transition(
                db,
                "tenant_identity_principals",
                {
                    "principal_id": reviewer_pid,
                    "account_id": int(reviewer_acct),
                    "credential_fingerprint": None,
                    "registration_ref": "reviewer",
                },
            )
            insert_transition(
                db,
                "tenant_membership_grants",
                {
                    "grant_id": proposer_grant,
                    "tenant_id": tenant_alpha,
                    "principal_id": proposer_pid,
                    "grant_ref": "g-proposer",
                },
            )
            insert_transition(
                db,
                "tenant_membership_grants",
                {
                    "grant_id": reviewer_grant,
                    "tenant_id": tenant_alpha,
                    "principal_id": reviewer_pid,
                    "grant_ref": "g-reviewer",
                },
            )

        # Publish signed Ed25519 custody checkpoint for PostgreSQL auth DB.
        openssl_bin = shutil.which("openssl")
        assert openssl_bin is not None
        openssl_path = Path(openssl_bin).resolve()
        private_key_path = tmp_path / "pg_t3_private.pem"
        public_key_path = tmp_path / "pg_t3_public.pem"
        journal_dir = tmp_path / "pg_t3_custody"
        journal_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [str(openssl_path), "genpkey", "-algorithm", "ED25519", "-out", str(private_key_path)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [str(openssl_path), "pkey", "-in", str(private_key_path), "-pubout", "-out", str(public_key_path)],
            check=True,
            capture_output=True,
        )
        with owner_engine.connect() as db, db.begin():
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            digest_val = state_digest(db)
        checkpoint = Checkpoint("pg-t3-qual", 1, "0" * 64, digest_val)
        msg_path = tmp_path / "pg_t3_msg_1"
        sig_path = journal_dir / f"{1:020d}.signature"
        cp_path = journal_dir / f"{1:020d}.checkpoint"
        msg_path.write_bytes(checkpoint.bytes())
        subprocess.run(
            [
                str(openssl_path),
                "pkeyutl",
                "-sign",
                "-inkey",
                str(private_key_path),
                "-rawin",
                "-in",
                str(msg_path),
                "-out",
                str(sig_path),
            ],
            check=True,
            capture_output=True,
        )
        cp_path.write_bytes(checkpoint.bytes())

        # Seed a historical staging row WITHOUT an ownership receipt as migration owner.
        now = datetime.now(timezone.utc)
        raw_hist = hashlib.sha256(b"pg-historical").hexdigest()
        hist_digest = compute_envelope_digest(
            tenant_id=tenant_alpha,
            delivery_key="pg-hist-dk",
            raw_packet_sha256=raw_hist,
            source_id="legacy-feed",
            actor_id="pg_proposer",
            payload_metadata_json="{}",
        )
        with owner_engine.begin() as db:
            db.execute(
                text(
                    "INSERT INTO public.airlock_staging_items "
                    "(tenant_id, staging_id, delivery_key, state, envelope_digest_sha256, raw_packet_sha256, "
                    "source_id, actor_id, payload_metadata_json, created_at, updated_at) "
                    "VALUES (:tid, 'pg-hist-sid', 'pg-hist-dk', 'PROPOSED', :dig, :raw, "
                    "'legacy-feed', 'pg_proposer', '{}', :now, :now)"
                ),
                {"tid": tenant_alpha, "dig": hist_digest, "raw": raw_hist, "now": now},
            )

        passwords = {
            "fardb_login_auth": uuid4().hex,
            "fardb_login_graph": uuid4().hex,
            "fardb_login_coordination": uuid4().hex,
        }
        for login_name, role_name in (
            ("fardb_login_auth", "fardb_runtime_auth"),
            ("fardb_login_graph", "fardb_runtime_graph"),
            ("fardb_login_coordination", "fardb_runtime_coordination"),
        ):
            _create_runtime_login(base, login_name, (role_name,), passwords[login_name])
            created_logins.append(login_name)

        auth_runtime_url = _runtime_url(url, "fardb_login_auth", passwords["fardb_login_auth"])
        auth_engine = create_engine(auth_runtime_url, future=True)
        graph_engine = create_engine(
            _runtime_url(url, "fardb_login_graph", passwords["fardb_login_graph"]), future=True
        )
        coord_engine = create_engine(
            _runtime_url(url, "fardb_login_coordination", passwords["fardb_login_coordination"]),
            future=True,
        )

        config = TenantAuthorityConfig(
            auth_database_url=auth_runtime_url,
            custody_journal_dir=journal_dir,
            custody_public_key=public_key_path,
            custody_openssl=openssl_path,
        )
        staging_repo = AirlockStagingRepository(coord_engine)

        def _build_proposal(item: AirlockStagingItem, assertion_id: str) -> AssertionProposal:
            return AssertionProposal(
                assertion_id=assertion_id,
                predicate_id="owns_stake",
                subject_id="EQ_PG_A",
                object_id="EQ_PG_B",
                method_id="airlock.pg.v1",
                proposition=f"pg delivery {item.delivery_key}",
                effective_from=datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
            )

        proposer_ctx = AuthorityContext(
            actor_id="pg_proposer",
            roles=frozenset({"proposer"}),
            policy_version="grac.v1.policy.2026-12",
            correlation_id="corr-pg-t3",
        )
        reviewer_ctx = AuthorityContext(
            actor_id="pg_reviewer",
            roles=frozenset({"acceptor"}),
            policy_version="grac.v1.policy.2026-12",
            correlation_id="corr-pg-t3-rev",
        )

        with bind_tenant_identity_authority(config):
            proposer_scope = mint_tenant_authority_scope(
                authorize_human_principal("pg_proposer", expected_tenant_id=tenant_alpha),
                principal_id="pg_proposer",
                classification_source="test:pg:t3",
            )
            reviewer_scope = mint_tenant_authority_scope(
                authorize_human_principal("pg_reviewer", expected_tenant_id=tenant_alpha),
                principal_id="pg_reviewer",
                classification_source="test:pg:t3",
            )
            proposer_binding = StagingTenantBinding(proposer_scope)
            reviewer_binding = StagingTenantBinding(reviewer_scope)

            # 1. Historical row without receipt is denied fail-closed with zero mutation.
            assert staging_repo.get_item(tenant_id=proposer_binding, staging_id="pg-hist-sid") is None
            assert staging_repo.list_items(tenant_id=proposer_binding) == ([], 0)
            with pytest.raises(AirlockAuthorityError, match="lacks verified ownership receipt"):
                staging_repo.stage_item(
                    AirlockStagingCreate(
                        tenant_id=tenant_alpha,
                        staging_id="pg-hist-sid",
                        delivery_key="pg-hist-dk",
                        raw_packet_sha256=raw_hist,
                        source_id="legacy-feed",
                        actor_id="pg_proposer",
                        payload_metadata={},
                        envelope_digest_sha256=hist_digest,
                    ),
                    tenant_binding=proposer_binding,
                )

            # 2. Genuine same-tenant stage -> approve -> interrupted ack -> retry -> idempotent replay.
            staged = staging_repo.stage_item(
                AirlockStagingCreate(
                    tenant_id=tenant_alpha,
                    delivery_key="pg-dk-interrupted",
                    raw_packet_sha256=hashlib.sha256(b"pg-interrupted").hexdigest(),
                    source_id="pg-feed",
                    actor_id="pg_proposer",
                    payload_metadata={"predicate_id": "owns_stake", "subject_id": "EQ_PG_A", "object_id": "EQ_PG_B"},
                ),
                tenant_binding=proposer_binding,
            )
            staging_repo.approve_for_emission(
                tenant_id=reviewer_binding,
                staging_id=staged.staging_id,
                reviewer_ctx=reviewer_ctx,
                rationale="pg reviewer approved",
            )

            with Session(graph_engine) as graph_session:
                graph_repo = ScopedAssertionRepository(graph_session, proposer_scope)
                with pytest.raises(RuntimeError, match="simulated interrupted ack"):
                    staging_repo.emit_approved_to_grac(
                        tenant_id=proposer_binding,
                        delivery_key="pg-dk-interrupted",
                        proposal_builder=_build_proposal,
                        proposer_ctx=proposer_ctx,
                        graph_repo=graph_repo,
                        commit_graph=graph_session.commit,
                        expected_digest_sha256=staged.envelope_digest_sha256,
                        on_graph_committed=lambda _aid: (_ for _ in ()).throw(
                            RuntimeError("simulated interrupted ack")
                        ),
                    )
                mid = staging_repo.get_by_delivery_key(tenant_id=proposer_binding, delivery_key="pg-dk-interrupted")
                assert mid is not None
                assert mid.state == "APPROVED_PENDING_EMIT"

                emitted, assertion_1, event_1, action_1 = staging_repo.emit_approved_to_grac_with_outcome(
                    tenant_id=proposer_binding,
                    delivery_key="pg-dk-interrupted",
                    proposal_builder=_build_proposal,
                    proposer_ctx=proposer_ctx,
                    graph_repo=graph_repo,
                    commit_graph=graph_session.commit,
                    expected_digest_sha256=staged.envelope_digest_sha256,
                )
                assert action_1 == "idempotent_ack"
                assert emitted.state == "EMITTED"
                assert emitted.emitted_assertion_id == assertion_1.assertion_id
                assert emitted.emitted_event_id == event_1.event_id

            # 3. Concurrent retry on PostgreSQL produces exactly one durable graph effect.
            staged_conc = staging_repo.stage_item(
                AirlockStagingCreate(
                    tenant_id=tenant_alpha,
                    delivery_key="pg-dk-concurrent",
                    raw_packet_sha256=hashlib.sha256(b"pg-concurrent").hexdigest(),
                    source_id="pg-feed",
                    actor_id="pg_proposer",
                    payload_metadata={"predicate_id": "owns_stake", "subject_id": "EQ_PG_A", "object_id": "EQ_PG_B"},
                ),
                tenant_binding=proposer_binding,
            )
            staging_repo.approve_for_emission(
                tenant_id=reviewer_binding,
                staging_id=staged_conc.staging_id,
                reviewer_ctx=reviewer_ctx,
                rationale="pg concurrent approved",
            )

            def _concurrent_emit() -> tuple[str, str, str]:
                with bind_tenant_identity_authority(config), Session(graph_engine) as gs:
                    fresh_scope = mint_tenant_authority_scope(
                        authorize_human_principal("pg_proposer", expected_tenant_id=tenant_alpha),
                        principal_id="pg_proposer",
                        classification_source="test:pg:t3:concurrent",
                    )
                    item, assertion, event_row, action = staging_repo.emit_approved_to_grac_with_outcome(
                        tenant_id=StagingTenantBinding(fresh_scope),
                        delivery_key="pg-dk-concurrent",
                        proposal_builder=_build_proposal,
                        proposer_ctx=proposer_ctx,
                        graph_repo=ScopedAssertionRepository(gs, fresh_scope),
                        commit_graph=gs.commit,
                        expected_digest_sha256=staged_conc.envelope_digest_sha256,
                    )
                    assert item.state == "EMITTED"
                    return action, assertion.assertion_id, event_row.event_id

            with ThreadPoolExecutor(max_workers=2) as pool:
                r1, r2 = [f.result(timeout=30) for f in (pool.submit(_concurrent_emit), pool.submit(_concurrent_emit))]
            assert {r1[0], r2[0]} == {"emit", "already_emitted"}
            assert r1[1:] == r2[1:]

        with graph_engine.connect() as db:
            assertion_count = db.execute(text("SELECT COUNT(*) FROM public.relationship_assertions")).scalar_one()
            event_count = db.execute(text("SELECT COUNT(*) FROM public.relationship_assertion_events")).scalar_one()
        assert assertion_count == 2
        assert event_count == 2
    finally:
        dispose_tenant_authority_engines()
        for eng in (coord_engine, graph_engine, auth_engine, owner_engine):
            if eng is not None:
                eng.dispose()
        for login_name in created_logins:
            _drop_runtime_login(base, login_name)
        _drop_database(base, name)
