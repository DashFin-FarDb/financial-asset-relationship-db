"""Real two-process HTTP integration tests for shared JWT revocation (NEW-006) against disposable Redis."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

_SECRET_KEY = "pkg2-multiprocess-jwt-revocation-secret-key-32bytes!"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, body


def _start_uvicorn_process(
    *,
    port: int,
    db_path: Path,
    redis_url: str,
    namespace: str,
    seed_user: bool = False,
) -> subprocess.Popen[str]:
    """Launch a genuine independent Python/uvicorn OS process serving the real FastAPI auth routes."""
    server_script = f"""
import os
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from api.auth import get_password_hash, user_repository
from api.database import initialize_schema
from api.rate_limit import limiter
from api.routers.auth import router as auth_router
from api.shared_state import (
    SharedStateCapacityError,
    SharedStateUnavailableError,
    configure_runtime_shared_state,
)

initialize_schema()
if {seed_user!r}:
    user_repository.create_or_update_user(
        username="alice",
        hashed_password=get_password_hash("StrongPass!123"),
        user_profile={{"user_email": "alice@example.com", "user_full_name": "Alice", "is_disabled": False}},
    )

configure_runtime_shared_state(verify_connectivity=False)

app = FastAPI()
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

@app.exception_handler(SharedStateUnavailableError)
async def _unavail(_req: Request, _exc: SharedStateUnavailableError) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={{"detail": "Shared coordination state unavailable."}},
        headers={{"Cache-Control": "no-store"}},
    )

@app.exception_handler(SharedStateCapacityError)
async def _cap(_req: Request, _exc: SharedStateCapacityError) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={{"detail": "Shared coordination state capacity exhausted."}},
        headers={{"Cache-Control": "no-store"}},
    )

@app.get("/healthz")
async def _health() -> dict[str, int]:
    return {{"pid": os.getpid()}}

app.include_router(auth_router)

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port={port}, log_level="warning")
"""
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": f"sqlite:////{db_path.as_posix().lstrip('/')}",
            "SECRET_KEY": _SECRET_KEY,
            "REQUIRE_SHARED_STATE": "true",
            "SHARED_STATE_REDIS_URL": redis_url,
            "SHARED_STATE_NAMESPACE": namespace,
            "RATE_LIMIT_STORAGE_URI": redis_url,
            "ENV": "development",
        }
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", server_script],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            stdout, stderr = proc.communicate(timeout=2)
            raise RuntimeError(f"Uvicorn process exited early ({proc.returncode}): {stdout}\n{stderr}")
        try:
            code, _, _ = _http_request(f"http://127.0.0.1:{port}/healthz", timeout=1.0)
            if code == 200:
                return proc
        except Exception:
            time.sleep(0.1)
    proc.terminate()
    raise TimeoutError(f"Uvicorn process on port {port} did not become ready within 15s")


def _stop_process(proc: subprocess.Popen[str] | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _mint_token(username: str, *, ttl_seconds: float = 300.0) -> str:
    """Mint a valid signed JWT using the shared SECRET_KEY without touching the local process store."""
    import uuid
    from datetime import datetime, timedelta, timezone

    import jwt

    return jwt.encode(
        {
            "sub": username,
            "jti": uuid.uuid4().hex,
            "tenant_id": "default",
            "exp": datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds),
        },
        _SECRET_KEY,
        algorithm="HS256",
        headers={"kid": "default"},
    )


def test_two_independent_uvicorn_processes_shared_jwt_revocation_restart_expiry_outage_and_recovery(
    tmp_path: Path,
) -> None:
    """Two independent OS uvicorn processes enforce shared JWT revocation, restart persistence, expiry, and fail-closed outage."""
    redis_url = os.getenv("FARDB_PKG2_DISPOSABLE_REDIS_URL", "").strip()
    opt_in = os.getenv("FARDB_PKG2_DISPOSABLE_REDIS_OPT_IN", "").strip().lower() in {"1", "true", "yes"}
    container_name = os.getenv("FARDB_PKG2_DISPOSABLE_REDIS_CONTAINER", "").strip()
    if not (redis_url and opt_in):
        pytest.skip("Set FARDB_PKG2_DISPOSABLE_REDIS_URL and FARDB_PKG2_DISPOSABLE_REDIS_OPT_IN=1 for real Redis test")

    import json

    db_path = tmp_path / "shared_auth.db"
    ns = f"pkg2-jwt-{os.getpid()}-{int(time.time() * 1000)}"
    port_a = _free_port()
    port_b = _free_port()
    port_c = _free_port()
    port_other_ns = _free_port()

    proc_a: subprocess.Popen[str] | None = None
    proc_b: subprocess.Popen[str] | None = None
    proc_c: subprocess.Popen[str] | None = None
    proc_other_ns: subprocess.Popen[str] | None = None

    try:
        proc_a = _start_uvicorn_process(port=port_a, db_path=db_path, redis_url=redis_url, namespace=ns, seed_user=True)
        proc_b = _start_uvicorn_process(
            port=port_b, db_path=db_path, redis_url=redis_url, namespace=ns, seed_user=False
        )
        proc_other_ns = _start_uvicorn_process(
            port=port_other_ns, db_path=db_path, redis_url=redis_url, namespace=f"{ns}-other", seed_user=False
        )

        # Confirm Process A and Process B are genuinely distinct OS processes.
        _, _, health_a = _http_request(f"http://127.0.0.1:{port_a}/healthz")
        _, _, health_b = _http_request(f"http://127.0.0.1:{port_b}/healthz")
        pid_a = json.loads(health_a)["pid"]
        pid_b = json.loads(health_b)["pid"]
        assert pid_a != pid_b

        token = _mint_token("alice", ttl_seconds=300.0)
        headers = {"Authorization": f"Bearer {token}"}

        # 1. Valid token accepted on BOTH Process A and Process B.
        code_a, _, body_a = _http_request(f"http://127.0.0.1:{port_a}/api/users/me", headers=headers)
        code_b, _, body_b = _http_request(f"http://127.0.0.1:{port_b}/api/users/me", headers=headers)
        assert code_a == 200 and json.loads(body_a)["username"] == "alice"
        assert code_b == 200 and json.loads(body_b)["username"] == "alice"

        # 2. Revoke token on Process A via real POST /api/auth/logout endpoint.
        logout_code, _, logout_body = _http_request(
            f"http://127.0.0.1:{port_a}/api/auth/logout",
            method="POST",
            headers=headers,
        )
        assert logout_code == 200 and json.loads(logout_body) == {"status": "logged_out"}

        # 3. Process B IMMEDIATELY rejects the revoked token on real GET /api/users/me.
        rejected_b, _, rejected_body_b = _http_request(f"http://127.0.0.1:{port_b}/api/users/me", headers=headers)
        assert rejected_b == 401
        assert json.loads(rejected_body_b)["detail"] == "Token has been revoked"

        # 4. Repeated revocation attempt on Process B is cleanly rejected as already revoked.
        repeat_logout_b, _, repeat_body_b = _http_request(
            f"http://127.0.0.1:{port_b}/api/auth/logout",
            method="POST",
            headers=headers,
        )
        assert repeat_logout_b == 401
        assert json.loads(repeat_body_b)["detail"] == "Token has been revoked"

        # 5. Namespace isolation: a process in a different SHARED_STATE_NAMESPACE does not see ns's revocations.
        other_ns_code, _, _ = _http_request(f"http://127.0.0.1:{port_other_ns}/api/users/me", headers=headers)
        assert other_ns_code == 200

        # 6. Revocation persists across process restart: kill Process B, start fresh Process C.
        _stop_process(proc_b)
        proc_b = None
        proc_c = _start_uvicorn_process(
            port=port_c, db_path=db_path, redis_url=redis_url, namespace=ns, seed_user=False
        )
        _, _, health_c = _http_request(f"http://127.0.0.1:{port_c}/healthz")
        pid_c = json.loads(health_c)["pid"]
        assert pid_c not in {pid_a, pid_b}

        restart_code, _, restart_body = _http_request(f"http://127.0.0.1:{port_c}/api/users/me", headers=headers)
        assert restart_code == 401
        assert json.loads(restart_body)["detail"] == "Token has been revoked"

        # 7. Short-TTL token revocation expires in Redis after its exp window.
        import redis as redis_lib  # type: ignore[import-untyped]

        short_token = _mint_token("alice", ttl_seconds=2.5)
        short_headers = {"Authorization": f"Bearer {short_token}"}
        short_logout, _, _ = _http_request(
            f"http://127.0.0.1:{port_a}/api/auth/logout",
            method="POST",
            headers=short_headers,
        )
        assert short_logout == 200
        short_rej, _, _ = _http_request(f"http://127.0.0.1:{port_c}/api/users/me", headers=short_headers)
        assert short_rej == 401

        rclient = redis_lib.Redis.from_url(redis_url, decode_responses=True)
        try:
            keys_before = rclient.keys(f"fardb:{ns}:jwt_rev:*")
            assert len(keys_before) == 2
            time.sleep(3.0)
            keys_after = rclient.keys(f"fardb:{ns}:jwt_rev:*")
            assert len(keys_after) == 1
        finally:
            rclient.close()

        # 8. Provider outage (fail closed -> 503 with Cache-Control: no-store) and recovery.
        fresh_token = _mint_token("alice", ttl_seconds=300.0)
        fresh_headers = {"Authorization": f"Bearer {fresh_token}"}
        if container_name:
            subprocess.check_call(["docker", "pause", container_name])
            try:
                outage_code, outage_headers, _ = _http_request(
                    f"http://127.0.0.1:{port_c}/api/users/me",
                    headers=fresh_headers,
                    timeout=10.0,
                )
                assert outage_code == 503
                assert outage_headers.get("cache-control") == "no-store"
            finally:
                subprocess.check_call(["docker", "unpause", container_name])

            # After Redis recovers, valid token succeeds (200) and previously revoked token stays rejected (401).
            rec_valid, _, _ = _http_request(f"http://127.0.0.1:{port_c}/api/users/me", headers=fresh_headers)
            rec_revoked, _, _ = _http_request(f"http://127.0.0.1:{port_c}/api/users/me", headers=headers)
            assert rec_valid == 200
            assert rec_revoked == 401
        else:
            # Fallback when container name is not supplied: start a process pointing to unreachable Redis.
            port_down = _free_port()
            proc_down = _start_uvicorn_process(
                port=port_down,
                db_path=db_path,
                redis_url="redis://127.0.0.1:1/0",
                namespace=ns,
                seed_user=False,
            )
            try:
                outage_code, outage_headers, _ = _http_request(
                    f"http://127.0.0.1:{port_down}/api/users/me",
                    headers=fresh_headers,
                    timeout=10.0,
                )
                assert outage_code == 503
                assert outage_headers.get("cache-control") == "no-store"
            finally:
                _stop_process(proc_down)
    finally:
        _stop_process(proc_a)
        _stop_process(proc_b)
        _stop_process(proc_c)
        _stop_process(proc_other_ns)
