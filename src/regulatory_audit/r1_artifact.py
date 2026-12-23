"""Serialize an R1 record as content addressed evidence."""

import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from src.regulatory_audit.r1 import State
from src.regulatory_audit.r1_extraction import AssertionRecord


def _validate_record(record: object) -> None:
    """Reject malformed wire fields before publishing bytes."""
    if not isinstance(record, dict) or record.keys() != AssertionRecord.__required_keys__:
        raise ValueError("Assertion artifact requires exactly the assertion record fields")
    if (
        type(record["schema_version"]) is not int
        or record["schema_version"] != 1
        or type(record["applies"]) not in (bool, type(None))
    ):
        raise ValueError("Assertion artifact has invalid field values")
    if not isinstance(record["outcome"], State) or not all(
        isinstance(record[key], str) and record[key].strip()
        for key in ("obligation_id", "rule_version", "assessed_at", "scope_ref", "reason")
    ):
        raise ValueError("Assertion artifact has invalid field values")
    if record["applicability_ref"] is not None and (
        not isinstance(record["applicability_ref"], str) or not record["applicability_ref"].strip()
    ):
        raise ValueError("Assertion artifact has invalid field values")
    if not isinstance(record["evidence_refs"], list) or not all(
        isinstance(ref, str) and ref.strip() for ref in record["evidence_refs"]
    ):
        raise ValueError("Assertion artifact has invalid field values")


def _sync_parent(path: Path) -> None:
    """Confirm the directory entry is durable where the platform permits it."""
    if os.name == "nt":
        return
    parent_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def write_assertion_artifact(record: AssertionRecord, path: Path) -> str:
    """Write deterministic UTF-8 JSON and return its AGC evidence content digest."""
    _validate_record(record)
    payload = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    content = (payload + "\n").encode("utf-8")
    digest = hashlib.sha256(content).hexdigest()
    if path.exists():
        if path.read_bytes() == content:
            _sync_parent(path)
            return digest
        raise FileExistsError(path)
    with TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / "artifact"
        with staged.open("wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(staged, path)
    _sync_parent(path)
    return digest
