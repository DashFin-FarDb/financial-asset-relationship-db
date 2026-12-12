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
        if staged.write_bytes(content) != len(content):
            raise OSError("Incomplete assertion artifact write")
        os.link(staged, path)
    return hashlib.sha256(content).hexdigest()
