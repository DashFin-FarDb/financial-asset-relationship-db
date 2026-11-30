"""Exercise the active writer and reviewer boundary without hosted credentials."""

import io
import json
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers import system
from scripts.gnc import record_audit
from src.config.settings import load_settings
from src.governance import audit

pytestmark = pytest.mark.unit


def test_evaluation_receipt_boundary(tmp_path, monkeypatch):
    """Capture a redacted failure verdict and verify access and retention checks."""
    client = Mock()
    monkeypatch.setattr(audit, "storage", lambda: (client, {"Bucket": "local-test"}))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "event.json"))
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GNC_AUDIT_REVIEWER_TOKEN", "local-review-only")
    monkeypatch.setattr(system, "get_settings", load_settings)
    pr = {"number": 7, "head": {"sha": "a" * 40}, "base": {"sha": "b" * 40}}
    (tmp_path / "event.json").write_text(
        json.dumps({"repository": {"full_name": audit.REPOSITORY}, "pull_request": pr})
    )
    (tmp_path / "gnc-advisory.json").write_text(
        json.dumps(
            {
                "repository": audit.REPOSITORY,
                "pr_number": 7,
                "state": "needs-human",
                "subject": "private",
                "bindings": {},
            }
        )
    )
    client.put_object.return_value = {"VersionId": "v1"}
    record_audit.main()
    write = client.put_object.call_args.kwargs
    assert write["IfNoneMatch"] == "*" and write["ObjectLockMode"] == "COMPLIANCE"
    assert b"private" not in write["Body"]
    client.put_object.side_effect = ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
    with pytest.raises(ClientError):
        record_audit.main()
    app = FastAPI()
    app.include_router(system.router)
    reader = TestClient(app)
    path = "/api/gnc/audit/42-1?version=v1"
    unauthorized = reader.get(path)
    assert unauthorized.status_code == 401
    assert unauthorized.headers["WWW-Authenticate"] == "Bearer"
    assert reader.delete(path).status_code == 405
    headers = {"Authorization": "Bearer local-review-only"}
    obj = dict(
        VersionId="v1",
        ObjectLockMode="COMPLIANCE",
        LastModified=datetime.now(timezone.utc),
        ObjectLockRetainUntilDate=write["ObjectLockRetainUntilDate"],
    )
    client.get_object.return_value = dict(obj, Body=io.BytesIO(write["Body"]))
    assert reader.get(path, headers=headers).json()["state"] == "needs-human"
    client.get_object.return_value = dict(obj, Body=io.BytesIO(write["Body"]), ObjectLockMode="GOVERNANCE")
    assert reader.get(path, headers=headers).status_code == 503
    client.list_object_versions.return_value = {
        "Versions": [{"IsLatest": True, "Key": write["Key"], "VersionId": "v1"}],
        "IsTruncated": False,
    }
    assert reader.get("/api/gnc/audit", headers=headers).json()["events"] == [{"event_id": "42-1", "version": "v1"}]


def test_writer_refuses_pass_bound_to_another_head(tmp_path, monkeypatch):
    """Reject a pass for a stale revision before requesting storage."""
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    event_path = tmp_path / "event.json"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    event_path.write_text(
        json.dumps(
            {
                "repository": {"full_name": audit.REPOSITORY},
                "pull_request": {"number": 7, "head": {"sha": "a" * 40}, "base": {"sha": "b" * 40}},
            }
        )
    )
    (tmp_path / "gnc-advisory.json").write_text(
        json.dumps(
            {
                "repository": audit.REPOSITORY,
                "pr_number": 7,
                "state": "pass",
                "bindings": {"head_sha": "c" * 40, "target_sha": "b" * 40},
            }
        )
    )
    with pytest.raises(ValueError, match="revision mismatch"):
        record_audit.main()
