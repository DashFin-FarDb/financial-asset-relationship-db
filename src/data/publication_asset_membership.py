"""Canonical FarDb asset eligibility evidence. Digests alone do not prove inclusion."""

import hashlib
import json

from sqlalchemy import text

_DOMAIN = b"FarDb/publication-asset-membership/v1\0"
_PURPOSE = "financial_graph_current_view"


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def inventory(graph):
    """Capture the exact projection input including isolated vertices."""
    if any(key != value.id for key, value in graph.assets.items()):
        raise ValueError("publication asset identity mismatch")
    return canonical_ids(graph.assets)


def canonical_ids(values):
    """Sort Unicode scalars by UTF-8 bytes without coercion or deduplication."""
    ids = tuple(values)
    if any(not isinstance(key, str) or not key or "\0" in key for key in ids) or len(set(ids)) != len(ids):
        raise ValueError("invalid publication asset identity")
    return tuple(sorted(ids, key=lambda key: key.encode("utf-8")))


def manifest_digest(identity, ids):
    """Commit ordered binding fields and the canonical inventory in one domain."""
    return hashlib.sha256(_DOMAIN + _encode([1, *identity, len(ids), ids])).hexdigest()


def seal(session, request, publication_id, revision_id):
    """Seal staged membership inside the existing publication transaction."""
    from .repository import AssetGraphRepository

    staged, digest = AssetGraphRepository(session).load_graph_with_attestation_hash(attestation_version="v2")
    ids = inventory(staged)
    if (
        request.asset_ids != ids
        or len(ids) != request.node_count
        or digest != request.snapshot_sha256
        or request.snapshot_attestation_version != "v2"
        or request.projection.revision.purpose != _PURPOSE
    ):
        raise ValueError("publication membership differs from staged snapshot")
    identity = (publication_id, revision_id, request.rebuild_job_id, request.execution_id, "v2", digest, _PURPOSE)
    statement = """INSERT INTO public.publication_asset_membership
        (publication_id,record_kind,revision_id,rebuild_job_id,execution_id,snapshot_attestation_version,
         snapshot_sha256,purpose,manifest_version,asset_count,asset_ids_json,manifest_sha256)
        VALUES (:pid,'sealed_v1',:rid,:job,:execution,'v2',:digest,:purpose,1,:count,:ids,:manifest)"""
    if session.get_bind().dialect.name == "sqlite":
        statement = statement.replace("public.", "main.")
    session.execute(
        text(statement),
        dict(
            pid=publication_id,
            rid=revision_id,
            job=request.rebuild_job_id,
            execution=request.execution_id,
            digest=digest,
            purpose=_PURPOSE,
            count=len(ids),
            ids=_encode(ids).decode(),
            manifest=manifest_digest(identity, ids),
        ),
    )


def verified_ids(session, entry, persisted_graph):
    """Resolve a target inventory without deriving historical eligibility from endpoints."""
    from .repository import AssetGraphRepository

    p = entry.publication
    query = (
        "SELECT * FROM public.publication_asset_membership WHERE publication_id=:pid"
        if session.get_bind().dialect.name == "postgresql"
        else "SELECT * FROM main.publication_asset_membership WHERE publication_id=:pid"
    )
    row = session.execute(text(query), dict(pid=p.id)).mappings().one_or_none()
    identity = (
        p.id,
        p.revision_id,
        p.rebuild_job_id,
        p.execution_id,
        p.snapshot_attestation_version,
        p.snapshot_sha256,
        entry.revision_row.purpose,
    )
    keys = (
        "publication_id",
        "revision_id",
        "rebuild_job_id",
        "execution_id",
        "snapshot_attestation_version",
        "snapshot_sha256",
        "purpose",
    )
    if row is None or identity != tuple(row[k] for k in keys) or identity[-1] != _PURPOSE:
        return None
    if row.record_kind == "legacy_marker":
        if any(row[k] is not None for k in ("manifest_version", "asset_count", "asset_ids_json", "manifest_sha256")):
            return None
        # The caller may supply a graph, but it cannot stand in for original evidence.
        # _qualify_shared_publication already established a coherent read transaction.
        current, digest = AssetGraphRepository(session).load_graph_with_attestation_hash(
            attestation_version=p.snapshot_attestation_version
        )
        if digest != p.snapshot_sha256:
            return None
        ids = inventory(current)
    elif row.record_kind == "sealed_v1" and row.manifest_version == 1 and p.snapshot_attestation_version == "v2":
        try:
            decoded = json.loads(row.asset_ids_json)
            if not isinstance(decoded, list):
                return None
            ids = canonical_ids(decoded)
            if (
                row.asset_count != len(ids)
                or row.asset_ids_json != _encode(ids).decode()
                or row.manifest_sha256 != manifest_digest(identity, ids)
            ):
                return None
        except (ValueError, TypeError, RecursionError):
            return None
    else:
        return None
    if entry.job.node_count != len(ids) or (persisted_graph is not None and inventory(persisted_graph) != ids):
        return None
    return frozenset(ids)


def verify_final_binding(session, publication_id):
    """Check joined publication and success identities before releasing the writer savepoint."""
    statement = """SELECT count(*) FROM public.publication_asset_membership m
         JOIN public.relationship_projection_publications p ON p.id=m.publication_id
         JOIN public.relationship_projection_revisions r ON r.id=p.revision_id
         JOIN public.rebuild_jobs j ON j.job_id=p.rebuild_job_id
         WHERE m.publication_id=:pid AND m.record_kind='sealed_v1'
         AND p.revision_id=m.revision_id AND r.purpose=m.purpose
         AND p.rebuild_job_id=m.rebuild_job_id AND j.status='succeeded'
         AND j.node_count=m.asset_count AND p.execution_id=m.execution_id AND j.execution_id=m.execution_id
         AND j.snapshot_sha256=m.snapshot_sha256 AND p.snapshot_sha256=m.snapshot_sha256
         AND j.snapshot_attestation_version=m.snapshot_attestation_version
         AND p.snapshot_attestation_version=m.snapshot_attestation_version"""
    if session.get_bind().dialect.name == "sqlite":
        statement = statement.replace("public.", "main.")
    if session.scalar(text(statement), {"pid": publication_id}) != 1:
        raise ValueError("publication membership binding mismatch")
