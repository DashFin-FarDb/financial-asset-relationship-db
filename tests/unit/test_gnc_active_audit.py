"""Exercise the active writer and reviewer boundary without hosted credentials."""

import io
import json
from datetime import datetime, timezone
from pathlib import Path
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
    assert write["IfNoneMatch"] == "*"
    assert write["ObjectLockMode"] == "COMPLIANCE"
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

    client.list_object_versions.return_value.update(
        IsTruncated=True, NextKeyMarker=write["Key"], NextVersionIdMarker="v1"
    )
    page = reader.get("/api/gnc/audit", headers=headers).json()
    client.list_object_versions.return_value = {
        "Versions": [{"IsLatest": False, "Key": write["Key"], "VersionId": "older"}],
        "IsTruncated": False,
    }
    second = reader.get(
        "/api/gnc/audit",
        headers=headers,
        params={"after": page["next_after"], "after_version": page["next_after_version"]},
    )
    assert second.status_code == 503
    assert client.list_object_versions.call_args.kwargs["VersionIdMarker"] == "v1"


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


def test_writer_account_scope(monkeypatch):
    """Require a configured owner and bind it to each storage request."""
    monkeypatch.setattr(audit, "get_settings", load_settings)
    monkeypatch.delenv("GNC_AUDIT_OWNER", raising=False)
    monkeypatch.setenv("GNC_AUDIT_BUCKET", "test-bucket")
    client = Mock()
    monkeypatch.setattr(audit, "_client", client)
    with pytest.raises(ValueError):
        audit.storage()
    client.assert_not_called()
    monkeypatch.setenv("GNC_AUDIT_OWNER", "123456789012")
    assert audit.storage()[1] == {"Bucket": "test-bucket", "ExpectedBucketOwner": "123456789012"}


@pytest.mark.parametrize("state", ["pass", "block"])
@pytest.mark.parametrize("oid_length", [40, 64])
def test_matching_evaluated_revisions(tmp_path, monkeypatch, state, oid_length):
    """Capture the actual evaluated revisions for either definitive outcome."""
    for key, value in {
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_RUN_ID": "6",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_EVENT_PATH": str(tmp_path / "event"),
    }.items():
        monkeypatch.setenv(key, value)
    head, base = "a" * oid_length, "b" * oid_length
    event = {
        "repository": {"full_name": audit.REPOSITORY},
        "pull_request": {"number": 8, "head": {"sha": head}, "base": {"sha": base}},
    }
    (tmp_path / "event").write_text(json.dumps(event))
    report = {
        "repository": audit.REPOSITORY,
        "pr_number": 8,
        "state": state,
        "bindings": {"head_sha": head, "target_sha": base},
    }
    artifact = tmp_path / "gnc-advisory.json"
    artifact.write_text(json.dumps(report))
    store = Mock(return_value="v1")
    monkeypatch.setattr(record_audit, "append", store)
    record_audit.main()
    receipt = store.call_args.args[0]
    assert (receipt.evaluated_head_sha, receipt.evaluated_target_sha) == (head, base)
    contract = json.loads(
        (Path(__file__).resolve().parents[2] / "docs/governance/gnc-active-audit-contract.json").read_text()
    )
    assert receipt.contract == contract["contract_id"]
    for key, wrong in (("repository", "other/repo"), ("pr_number", 9)):
        artifact.write_text(json.dumps({**report, key: wrong}))
        with pytest.raises(ValueError):
            record_audit.main()
    artifact.write_text("x" * (record_audit.MAX_ARTIFACT_BYTES + 1))
    with pytest.raises(ValueError):
        record_audit.main()
    assert store.call_count == 1


def test_storage_binds_owner_and_rejects_missing_configuration(monkeypatch):
    """Every S3 operation uses the configured account binding."""
    from types import SimpleNamespace

    client = Mock()
    monkeypatch.setattr(audit, "_client", lambda: client)
    settings = SimpleNamespace(gnc_audit_bucket="audit-test", gnc_audit_owner="123456789012")
    monkeypatch.setattr(audit, "get_settings", lambda: settings)
    assert audit.storage() == (client, {"Bucket": "audit-test", "ExpectedBucketOwner": "123456789012"})
    settings.gnc_audit_owner = ""
    with pytest.raises(ValueError, match="Missing GNC"):
        audit.storage()


def test_read_rejects_invalid_identity_before_storage(monkeypatch):
    """Invalid object identifiers never reach S3."""
    storage = Mock()
    monkeypatch.setattr(audit, "storage", storage)
    with pytest.raises(ValueError):
        audit.read("../other", "v1")
    storage.assert_not_called()


def test_writer_rejects_oversized_event(tmp_path, monkeypatch):
    """Bound the event read before JSON parsing or any storage call."""
    artifact = tmp_path / "gnc-advisory.json"
    artifact.write_text("{}")
    event = tmp_path / "event.json"
    event.write_bytes(b" " * (record_audit.MAX_ARTIFACT_BYTES + 1))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    writer = Mock()
    monkeypatch.setattr(record_audit, "append", writer)
    with pytest.raises(ValueError, match="Oversized event"):
        record_audit.main()
    writer.assert_not_called()


@pytest.mark.parametrize("mismatch", ["report_repository", "event_repository", "pr_number", "oversized"])
def test_writer_rejects_target_mismatch_without_storage(tmp_path, monkeypatch, mismatch):
    """Reject foreign or oversized artifacts before any receipt write."""
    event = {
        "repository": {"full_name": audit.REPOSITORY},
        "pull_request": {"number": 7, "head": {"sha": "a" * 40}, "base": {"sha": "b" * 40}},
    }
    report = {"repository": audit.REPOSITORY, "pr_number": 7, "state": "needs-human", "bindings": {}}
    if mismatch == "report_repository":
        report["repository"] = "other/repository"
    elif mismatch == "event_repository":
        event["repository"]["full_name"] = "other/repository"
    elif mismatch == "pr_number":
        report["pr_number"] = 8
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event))
    raw = b" " * (record_audit.MAX_ARTIFACT_BYTES + 1) if mismatch == "oversized" else json.dumps(report).encode()
    (tmp_path / "gnc-advisory.json").write_bytes(raw)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    writer = Mock()
    monkeypatch.setattr(record_audit, "append", writer)
    with pytest.raises(ValueError):
        record_audit.main()
    writer.assert_not_called()
