"""Retention-locked GNC receipts for the FarDb reviewer population."""

import base64
import hashlib
from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Annotated, Final, Literal

import boto3
from botocore.config import Config
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from src.config import get_settings

PREFIX = "gnc/fardb/v1/"
REPOSITORY: Final[Literal["dashfin-fardb/financial-asset-relationship-db"]] = (
    "dashfin-fardb/financial-asset-relationship-db"
)
EventId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,19}-[1-9][0-9]{0,9}$")]
EVENT_ID = TypeAdapter(EventId)
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Commit = Annotated[str, Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")]


class Receipt(BaseModel):
    """Public fields permitted in a reviewer receipt."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    contract: Literal["gnc.active-audit.v1"] = "gnc.active-audit.v1"
    event_id: EventId
    repository: Literal["dashfin-fardb/financial-asset-relationship-db"]
    pr_number: Annotated[int, Field(gt=0)]
    head_sha: Commit
    evaluated_head_sha: Commit | None = None
    evaluated_target_sha: Commit | None = None
    evaluator_sha: Commit
    state: Literal["pass", "block", "needs-human"]
    report_sha256: Digest


@lru_cache(maxsize=1)
def _client():
    """Share the S3 client and its connection pool within one process."""
    return boto3.client("s3", config=Config(connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 2}))


def storage():
    """Bind the client to the configured bucket and AWS account."""
    settings = get_settings()
    if not settings.gnc_audit_bucket or not settings.gnc_audit_owner:
        raise ValueError("Missing GNC audit storage configuration")
    return _client(), {
        "Bucket": settings.gnc_audit_bucket,
        "ExpectedBucketOwner": settings.gnc_audit_owner,
    }


def append(receipt: Receipt) -> str:
    """Create a single protected version, refusing a duplicate event ID."""
    client, target = storage()
    body = receipt.model_dump_json().encode()
    result = client.put_object(
        **target,
        Key=PREFIX + receipt.event_id,
        Body=body,
        IfNoneMatch="*",
        ChecksumSHA256=base64.b64encode(hashlib.sha256(body).digest()).decode(),
        ObjectLockMode="COMPLIANCE",
        ObjectLockRetainUntilDate=datetime.now(timezone.utc) + timedelta(days=366),
    )
    version = result.get("VersionId")
    if not version or version == "null":
        raise ValueError("Missing retention-locked version")
    return version


def read(event_id: str, version: str) -> Receipt:
    """Return only a locked version whose receipt matches the requested event."""
    event_id = EVENT_ID.validate_python(event_id)
    client, target = storage()
    obj = client.get_object(**target, Key=PREFIX + event_id, VersionId=version)
    with closing(obj["Body"]) as stream:
        raw = stream.read(4097)
    if (
        len(raw) > 4096
        or obj.get("VersionId") != version
        or obj.get("ObjectLockMode") != "COMPLIANCE"
        or obj["ObjectLockRetainUntilDate"] < obj["LastModified"] + timedelta(days=365)
    ):
        raise ValueError("Unverified receipt")
    receipt = Receipt.model_validate_json(raw)
    if receipt.event_id != event_id:
        raise ValueError("Receipt identity mismatch")
    return receipt
