"""Encapsulated SQLite / PostgreSQL test-store factory for cross-repo GRAC harnesses.

Replaces all direct imports of private FarDb ORM modules (``src.data.base``,
``src.data.db_models``, ``src.data.relationship_assertion_db_models``) and internal
engine/DDL helpers (``configure_sqlite_engine``, ``create_session_factory``, ``init_db``,
``ensure_relationship_assertion_schema``, ``verify_relationship_assertion_schema``).

Dialect policy (ADR 0009 / ADR 0010):
- SQLite: may initialize local tables and immutability triggers when ``allow_sqlite_ddl=True``.
- PostgreSQL: strictly verify-only; never executes runtime DDL.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from src.data.database import configure_sqlite_engine, create_engine_from_url, create_session_factory, init_db
from src.data.relationship_assertion_repository import RelationshipAssertionRepository
from src.data.relationship_assertion_schema import (
    ensure_relationship_assertion_schema,
    verify_relationship_assertion_schema,
)


@dataclass(frozen=True)
class GracTestStoreHandle:
    """Managed handle over a SQLite or PostgreSQL GRAC v1 store."""

    database_url: str
    dialect: str
    engine: Engine
    session_factory: sessionmaker[Session]
    schema_verified: bool

    @contextmanager
    def session(self) -> Iterator[tuple[Session, RelationshipAssertionRepository]]:
        """Yield a managed ``(Session, RelationshipAssertionRepository)`` pair."""
        sess = self.session_factory()
        try:
            yield sess, RelationshipAssertionRepository(sess)
        except Exception:
            sess.rollback()
            raise
        finally:
            sess.close()


@contextmanager
def open_grac_test_store(
    database_url: str,
    *,
    allow_sqlite_ddl: bool = True,
    verify_schema: bool = True,
) -> Iterator[GracTestStoreHandle]:
    """Open a managed GRAC v1 store without exposing private FarDb ORM or DDL internals.

    Parameters:
        database_url: SQLAlchemy database URL (SQLite or PostgreSQL).
        allow_sqlite_ddl: When True and ``dialect == "sqlite"``, ensures local tables and
            GRAC v1 immutability triggers exist. Ignored on PostgreSQL (strictly verify-only).
        verify_schema: When True, verifies GRAC v1 schema compatibility before yielding.
    """
    parsed = make_url(database_url)
    dialect = parsed.get_backend_name()
    engine = create_engine_from_url(database_url)
    try:
        if dialect == "sqlite":
            configure_sqlite_engine(engine)
            if allow_sqlite_ddl:
                init_db(engine)
                ensure_relationship_assertion_schema(engine)
        verified = False
        if verify_schema:
            verify_relationship_assertion_schema(engine)
            verified = True
        factory = create_session_factory(engine)
        yield GracTestStoreHandle(
            database_url=database_url,
            dialect=dialect,
            engine=engine,
            session_factory=factory,
            schema_verified=verified,
        )
    finally:
        engine.dispose()


__all__ = [
    "GracTestStoreHandle",
    "open_grac_test_store",
]
