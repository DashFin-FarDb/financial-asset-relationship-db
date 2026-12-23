"""Independent encoding and append-only membership proofs."""

import hashlib

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from src.data.publication_asset_membership import canonical_ids, manifest_digest
from tests.helpers.snapshot_attestation_fixtures import (
    create_sample_test_graph,
    publish_test_graph_snapshot,
    setup_disposable_sqlite_db,
)


@pytest.mark.parametrize(
    ("values", "encoded"),
    [
        ((), "[]"),
        (("isolated",), '["isolated"]'),
        (("é", "B", "A"), '["A","B","é"]'),
        (('a"b',), r'["a\"b"]'),
        (("ab", "c"), '["ab","c"]'),
        (("a", "bc"), '["a","bc"]'),
    ],
)
def test_membership_bytes(values, encoded):
    """Pin exact UTF-8 domain, delimiter, binding order and unescaped Unicode."""
    purpose = "financial_graph_current_view"
    identity = ("p", "r", "j", "e", "v2", "a" * 64, purpose)
    literal = (
        '[1,"p","r","j","e","v2","'
        + ("a" * 64)
        + '","financial_graph_current_view",'
        + str(len(values))
        + ","
        + encoded
        + "]"
    )
    expected = hashlib.sha256(b"FarDb/publication-asset-membership/v1\x00" + literal.encode()).hexdigest()
    assert manifest_digest(identity, canonical_ids(values)) == expected


@pytest.mark.parametrize("invalid", [("",), ("a", "a"), ("a\0",), ("\ud800",), (None,), (1,)])
def test_invalid_ids(invalid):
    """Invalid and duplicate IDs cannot be normalized into membership."""
    with pytest.raises(ValueError):
        canonical_ids(invalid)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE publication_asset_membership SET asset_count=asset_count",
        "DELETE FROM publication_asset_membership",
        "INSERT OR REPLACE INTO publication_asset_membership SELECT * FROM publication_asset_membership",
        "INSERT INTO publication_asset_membership SELECT * FROM publication_asset_membership WHERE true ON CONFLICT DO UPDATE SET asset_count=0",
    ],
)
def test_sqlite_guards(tmp_path, statement):
    """Even replacement and upsert cannot change an existing seal."""
    _, factory = setup_disposable_sqlite_db(tmp_path)
    with factory.begin() as session:
        publish_test_graph_snapshot(session, create_sample_test_graph())
    with factory() as session:
        assert session.scalar(text("PRAGMA foreign_keys")) == 1
        with pytest.raises(IntegrityError, match="immutable publication membership"):
            session.execute(text(statement))
        session.rollback()
        assert session.scalar(text("SELECT asset_ids_json FROM publication_asset_membership")) == '["AAPL","MSFT"]'


@pytest.mark.parametrize(
    "mutation",
    [
        'asset_ids_json=\'["MSFT","AAPL"]\'',
        'asset_ids_json=\'["AAPL","AAPL"]\'',
        'asset_ids_json=\'["AAPL","OTHER"]\'',
        "asset_ids_json='[\"AAPL\"]', asset_count=1",
        'asset_ids_json=\'["AAPL","MSFT","OTHER"]\', asset_count=3',
        'asset_ids_json=\'["AAPL", "MSFT"]\'',
        "revision_id='unrelated'",
        "execution_id='unrelated'",
        "manifest_sha256=lower(hex(zeroblob(32)))",
    ],
)
def test_corrupt_seal_withheld(tmp_path, mutation):
    """Simulate storage corruption below the ordinary immutability boundary."""
    from src.data.scoped_assertion_repository import ScopedSharedPublicationRepository

    _, factory = setup_disposable_sqlite_db(tmp_path)
    with factory.begin() as session:
        publish_test_graph_snapshot(session, create_sample_test_graph())
        pid = session.scalar(text("SELECT publication_id FROM publication_asset_membership"))
        assert ScopedSharedPublicationRepository.qualify_shared_publication(session, pid) is not None
    with factory.begin() as session:
        session.execute(text("DROP TRIGGER fardb_membership_update"))
        session.execute(text("UPDATE publication_asset_membership SET " + mutation))  # noqa: S608
    with factory() as session:
        assert ScopedSharedPublicationRepository.qualify_shared_publication(session, pid) is None
