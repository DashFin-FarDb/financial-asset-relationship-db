"""Serialize an R1 record as content addressed evidence."""

import hashlib
import json
from pathlib import Path

from src.regulatory_audit.r1_extraction import AssertionRecord


def write_assertion_artifact(record: AssertionRecord, path: Path) -> str:
    """Write deterministic UTF-8 JSON and return its AGC evidence content digest."""
    payload = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    content = (payload + "\n").encode("utf-8")
    with path.open("xb") as stream:
        stream.write(content)
    return hashlib.sha256(content).hexdigest()
