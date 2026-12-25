"""Unit tests for JWT key rotation (kid) and token revocation (jti + logout)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import api.auth as auth_module
from api.app_factory import create_app
from src.config.settings import get_settings


def _clear_caches() -> None:
    get_settings.cache_clear()
    auth_module._TOKEN_REVOCATION_STORE.clear()


def test_create_access_token_embeds_jti_and_kid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issued JWTs include a unique jti claim and active kid header."""
    monkeypatch.setenv("JWT_KEY_ID", "k-2026-11")
    _clear_caches()
    try:
        token = auth_module.create_access_token({"sub": "alice"})
        header = jwt.get_unverified_header(token)
        payload = jwt.decode(token, auth_module.SECRET_KEY, algorithms=[auth_module.ALGORITHM])
        assert header["kid"] == "k-2026-11"
        assert isinstance(payload["jti"], str) and len(payload["jti"]) >= 16
        assert payload["sub"] == "alice"
    finally:
        _clear_caches()


def test_zero_downtime_key_rotation_verifies_previous_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tokens signed with a rotated previous key still verify during the rotation window."""
    old_secret = "old-rotation-secret-key-at-least-32-chars!"
    new_secret = "new-primary-secret-key-at-least-32-chars!!"
    old_token = jwt.encode(
        {
            "sub": "alice",
            "jti": "legacy-jti-001",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=10),
        },
        old_secret,
        algorithm=auth_module.ALGORITHM,
        headers={"kid": "k-2026-10"},
    )

    monkeypatch.setattr(auth_module, "SECRET_KEY", new_secret)
    monkeypatch.setenv("SECRET_KEY", new_secret)
    monkeypatch.setenv("JWT_KEY_ID", "k-2026-11")
    monkeypatch.setenv("JWT_PREVIOUS_SECRET_KEYS", f"k-2026-10:{old_secret}")
    _clear_caches()
    try:
        username = auth_module._decode_username_from_token(
            token=old_token,
            credentials_exception=auth_module._build_credentials_exception(),
            expired_exception=auth_module._build_expired_exception(),
        )
        assert username == "alice"
    finally:
        _clear_caches()


def test_unknown_key_still_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tokens signed with an unrecognized secret fail with 401."""
    rogue_token = jwt.encode(
        {
            "sub": "mallory",
            "jti": "rogue-jti-001",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=10),
        },
        "completely-unknown-secret-key-32-chars-long!",
        algorithm=auth_module.ALGORITHM,
        headers={"kid": "k-unknown"},
    )
    _clear_caches()
    with pytest.raises(HTTPException) as exc_info:
        auth_module._decode_username_from_token(
            token=rogue_token,
            credentials_exception=auth_module._build_credentials_exception(),
            expired_exception=auth_module._build_expired_exception(),
        )
    assert exc_info.value.status_code == 401


def test_revoked_jti_rejected_and_expired_entries_pruned() -> None:
    """Revoking a token immediately blocks reuse, and expired entries prune automatically."""
    _clear_caches()
    token = auth_module.create_access_token({"sub": "alice"})
    jti = auth_module.revoke_access_token(token)
    assert jti is not None
    assert auth_module.is_token_revoked(jti)

    with pytest.raises(HTTPException) as exc_info:
        auth_module._decode_username_from_token(
            token=token,
            credentials_exception=auth_module._build_credentials_exception(),
            expired_exception=auth_module._build_expired_exception(),
        )
    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Token has been revoked"

    # Expired revocation entry should not remain in the store
    auth_module.revoke_token("already-expired-jti", expires_at=datetime.now(timezone.utc) - timedelta(seconds=5))
    assert not auth_module.is_token_revoked("already-expired-jti")
    _clear_caches()


def test_logout_endpoint_revokes_bearer_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """POST /api/auth/logout revokes the caller's token so subsequent /api/users/me returns 401."""
    _clear_caches()
    fake_user = auth_module.UserInDB(
        username="alice",
        email="alice@example.com",
        full_name="Alice",
        disabled=False,
        hashed_password="x",  # noqa: S106
    )
    monkeypatch.setattr(
        auth_module, "get_user", lambda username, repository=None: fake_user if username == "alice" else None
    )

    app = create_app()
    client = TestClient(app)
    token = auth_module.create_access_token({"sub": "alice"})
    headers = {"Authorization": f"Bearer {token}"}

    me_before = client.get("/api/users/me", headers=headers)
    assert me_before.status_code == 200

    logout_resp = client.post("/api/auth/logout", headers=headers)
    assert logout_resp.status_code == 200
    assert logout_resp.json() == {"status": "logged_out"}

    me_after = client.get("/api/users/me", headers=headers)
    assert me_after.status_code == 401
    assert me_after.json()["detail"] == "Token has been revoked"
    _clear_caches()


def test_shared_token_revocation_cross_replica_namespace_capacity_expiry_and_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared TokenRevocationStore enforces cross-replica revocation, namespace isolation, capacity, TTL, and fail-closed outage."""
    from api.shared_state import (
        InMemorySharedKeyValueBackend,
        SharedStateCapacityError,
        SharedStateUnavailableError,
    )

    now_mono = [1000.0]
    now_wall = [datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)]
    backend = InMemorySharedKeyValueBackend(monotonic_clock=lambda: now_mono[0])

    store_a = auth_module.TokenRevocationStore(
        shared_backend=backend,
        namespace="ns-alpha",
        max_entries=2,
        clock=lambda: now_wall[0],
    )
    store_b = auth_module.TokenRevocationStore(
        shared_backend=backend,
        namespace="ns-alpha",
        max_entries=2,
        clock=lambda: now_wall[0],
    )
    store_other_ns = auth_module.TokenRevocationStore(
        shared_backend=backend,
        namespace="ns-beta",
        max_entries=2,
        clock=lambda: now_wall[0],
    )

    # Revoke on Replica A -> rejected on Replica B, isolated from ns-beta.
    store_a.revoke("jti-1", expires_at=now_wall[0] + timedelta(seconds=30))
    assert store_b.is_revoked("jti-1") is True
    assert store_other_ns.is_revoked("jti-1") is False

    # Repeated revocation of already-revoked jti is idempotent and does not consume extra capacity.
    store_a.revoke("jti-1", expires_at=now_wall[0] + timedelta(seconds=30))
    store_a.revoke("jti-2", expires_at=now_wall[0] + timedelta(seconds=60))
    assert store_b.is_revoked("jti-2") is True

    # At max_entries=2, new jti fails closed without evicting live revocation records.
    with pytest.raises(SharedStateCapacityError):
        store_a.revoke("jti-3", expires_at=now_wall[0] + timedelta(seconds=60))
    assert store_b.is_revoked("jti-1") is True
    assert store_b.is_revoked("jti-2") is True

    # Repeated revocation of live jti-1 still succeeds even at capacity.
    store_a.revoke("jti-1", expires_at=now_wall[0] + timedelta(seconds=30))

    # Advance past jti-1's 30s TTL -> jti-1 expires, freeing 1 slot while jti-2 remains revoked.
    now_mono[0] += 35.0
    now_wall[0] += timedelta(seconds=35)
    assert store_b.is_revoked("jti-1") is False
    assert store_b.is_revoked("jti-2") is True
    store_a.revoke("jti-3", expires_at=now_wall[0] + timedelta(seconds=60))
    assert store_b.is_revoked("jti-3") is True

    # Provider outage fails closed with HTTP 503 + Cache-Control: no-store on /api/users/me and /api/auth/logout.
    class _OutageBackend:
        def get(self, key: str) -> str | None:
            raise SharedStateUnavailableError("redis down")

        def set_if_absent(
            self,
            key: str,
            value: str,
            *,
            ttl_seconds: float | None = None,
            bucket: str | None = None,
            max_entries: int | None = None,
            max_bytes: int | None = None,
        ) -> bool:
            raise SharedStateUnavailableError("redis down")

        def compare_and_swap(
            self,
            key: str,
            *,
            expected: str,
            new_value: str,
            ttl_seconds: float | None = None,
            bucket: str | None = None,
            max_bytes: int | None = None,
        ) -> bool:
            raise SharedStateUnavailableError("redis down")

        def compare_and_delete(
            self,
            key: str,
            *,
            expected: str,
            bucket: str | None = None,
        ) -> bool:
            raise SharedStateUnavailableError("redis down")

    orig_backend = auth_module._TOKEN_REVOCATION_STORE._shared_backend
    fake_user = auth_module.UserInDB(
        username="alice",
        email="alice@example.com",
        full_name="Alice",
        disabled=False,
        hashed_password="x",  # noqa: S106
    )
    monkeypatch.setattr(
        auth_module, "get_user", lambda username, repository=None: fake_user if username == "alice" else None
    )
    app = create_app()
    client = TestClient(app, raise_server_exceptions=False)
    token = auth_module.create_access_token({"sub": "alice"})
    headers = {"Authorization": f"Bearer {token}"}
    try:
        auth_module._TOKEN_REVOCATION_STORE.set_shared_backend(_OutageBackend())
        resp = client.get("/api/users/me", headers=headers)
        assert resp.status_code == 503
        assert resp.headers.get("cache-control") == "no-store"
    finally:
        auth_module._TOKEN_REVOCATION_STORE.set_shared_backend(orig_backend)
        _clear_caches()
