"""Optional integration replay against the pinned AGC implementation."""

import hashlib
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.regulatory_audit.r1_artifact import write_assertion_artifact
from src.regulatory_audit.r1_evidence import NoticeObservation
from src.regulatory_audit.r1_extraction import extract_applicant_notice

pytestmark = pytest.mark.unit
AGC_REVISION = "d19774a5e86e928b671c76a92c7cc15983d9ff0e"
GATE = Path("synthetic/gate3/baseline")
BIND_SNAPSHOT = """
import json
import sys
from pathlib import Path
from engine.canonical import Canonicalizer

gate = Path("synthetic/gate3/baseline")
lock_path = gate / "gate3.lock.json"
snapshot_path = gate / "input.snapshot.json"
lock = json.loads(lock_path.read_text())
snapshot = json.loads(snapshot_path.read_text())
contract = json.loads(Path(lock["agc_contract_path"]).read_text())
original = snapshot["evidence"][0]["content_sha256"]
for evidence in snapshot["evidence"]:
    if evidence["content_sha256"] == original:
        evidence["content_sha256"] = sys.argv[1]
snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")
if sys.argv[2] == "issue":
    rules = contract["canonicalization"]
    canonicalizer = Canonicalizer(rules["array_sort_keys"])
    lock["snapshot_id"] = canonicalizer.identifier(rules["domains"]["input_snapshot"], snapshot)
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
"""


def test_agc_binds_applicant_notice_and_rejects_changed_content(tmp_path: Path) -> None:
    """Issue a synthetic certificate and reject a changed artifact against it."""
    source = os.environ.get("FARDB_R1_AGC_REPOSITORY", "")
    if not source:
        pytest.skip("Set FARDB_R1_AGC_REPOSITORY to an authorized local AGC checkout")
    root = tmp_path / "agc"
    root.mkdir()
    archive = subprocess.check_output(["git", "-C", source, "archive", AGC_REVISION], timeout=30)
    subprocess.run(["tar", "-xf", "-", "-C", str(root)], input=archive, check=True, timeout=30)
    python = os.environ.get("FARDB_R1_AGC_PYTHON", sys.executable)

    def agc(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        """Run a pinned AGC module or bundle preparation step."""
        if args[0] == "-m":
            args = (*args, "--lock", str(GATE / "gate3.lock.json"))
        return subprocess.run([python, *args], cwd=root, check=check, capture_output=True, text=True, timeout=30)

    assessed_at = datetime(2040, 1, 15, tzinfo=timezone.utc)
    record = extract_applicant_notice(
        rule_version="r1-notice-v1",
        assessed_at=assessed_at,
        scope_ref="recruitment-v1",
        applies=True,
        applicability_ref="review-001",
        recipients=("applicant-001",),
        observations=(NoticeObservation("applicant-001", "recruitment-v1", "notice-001", assessed_at),),
    )
    artifact = tmp_path / "applicant-notice.json"
    digest = write_assertion_artifact(record, artifact)
    agc("-c", BIND_SNAPSHOT, digest, "issue")
    gate = root / GATE
    for module in ("control", "engine", "reference"):
        output = gate / module
        if output.exists():
            shutil.rmtree(output)
        agc("-m", module, "--output-dir", str(output))
    for module, name in (("reconciliation", "reconciliation.json"), ("certificate", "certificate-manifest.json")):
        output = gate / name
        output.unlink(missing_ok=True)
        agc("-m", module, "--output-path", str(output))
    original = agc("-m", "verifier")
    assert original.stdout.startswith("PASS sha256:")

    changed = artifact.read_bytes().replace(b'"reason":"applicant_notice_supported"', b'"reason":"modified_reason"')
    artifact.write_bytes(changed)
    changed_digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    assert changed_digest != digest
    # Feed the verifier the digest recomputed from the presented artifact.
    # The lock and issued certificate retain the original snapshot identity.
    agc("-c", BIND_SNAPSHOT, changed_digest, "verify")
    rejected = agc("-m", "verifier", check=False)
    assert rejected.returncode != 0
    assert "input_hash_mismatch" in rejected.stdout + rejected.stderr
