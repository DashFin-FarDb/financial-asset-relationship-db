"""Serialize an R1 record as content addressed evidence."""

import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from src.regulatory_audit.r1_extraction import AssertionRecord


def write_assertion_artifact(record: AssertionRecord, path: Path) -> str:
    """Write deterministic UTF-8 JSON and return its AGC evidence content digest."""
    if not isinstance(record, dict) or record.keys() != AssertionRecord.__required_keys__:
        raise ValueError("Assertion artifact requires exactly the assertion record fields")
    payload = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    content = (payload + "\n").encode("utf-8")
    with TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / "artifact"
        with staged.open("wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(staged, path)
    parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)
    return hashlib.sha256(content).hexdigest()
