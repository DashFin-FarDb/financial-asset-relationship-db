"""Validate risk inventory rejection paths and evidence binding."""

import copy
import hashlib
import json
from pathlib import Path

import pytest

from scripts.operations import check_ict_register as checker

pytestmark = pytest.mark.unit


def register():
    """Load repository declarations for independent mutation tests."""
    return json.loads((checker.ROOT / checker.REGISTER).read_text(encoding="utf-8"))


def test_shared_control_plane_and_unknown_noncritical_locations():
    """Shared planes cross vendor boundaries and all location gaps are visible."""
    data = register()
    data["services"][1]["vendor_group"] = "independent"
    noncritical = next((service for service in data["services"] if service["id"] == "netlify"), None)
    assert noncritical is not None
    noncritical.update(countries=[], countries_verified=False)
    warnings = checker.findings(data)
    assert any("Concentration by control plane source-control" in w for w in warnings)
    assert any(w.startswith("netlify: deployment") for w in warnings)


@pytest.mark.parametrize("mutation", ["schema", "duplicate", "country", "exit", "evidence"])
def test_malformed_inventory_rejected(mutation):
    """Reject incorrect schema types, duplicate IDs and invalid risk fields."""
    data = register()
    if mutation == "schema":
        data["schema_version"] = True
    elif mutation == "duplicate":
        data["services"].append(copy.deepcopy(data["services"][0]))
    elif mutation == "country":
        data["services"][0]["countries"] = ["ZZ"]
    elif mutation == "exit":
        data["services"][-1]["exit"] = None
    else:
        data["services"][0]["exit"].update(verification="tested", evidence="yes")
    with pytest.raises(ValueError):
        checker.findings(data)


def test_duplicate_json_keys_and_outside_paths_rejected(tmp_path, monkeypatch):
    """Untrusted input cannot select external files or override JSON fields."""
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    (tmp_path / "ambiguous.json").write_text('{"services": [], "services": {}}')
    with pytest.raises(ValueError):
        checker.load_record(Path("ambiguous.json"))
    with pytest.raises(ValueError):
        checker.load_record(tmp_path.parent / "external.json")


def test_receipt_binds_service_procedure_and_hash(tmp_path, monkeypatch):
    """A valid receipt passes, but procedure edits invalidate its evidence."""
    data = register()
    service = data["services"][0]
    plan = service["exit"]
    receipt = dict(
        service_id=service["id"],
        result="passed",
        executed_at="2026-01-01T00:00:00Z",
        procedure_sha256=hashlib.sha256((plan["alternative"] + "\n" + plan["steps"]).encode()).hexdigest(),
    )
    content = json.dumps(receipt).encode()
    (tmp_path / "receipt.json").write_bytes(content)
    plan.update(verification="tested", evidence=dict(path="receipt.json", sha256=hashlib.sha256(content).hexdigest()))
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    checker.findings(data)
    plan["evidence"]["path"] = str(tmp_path / "receipt.json")
    with pytest.raises(ValueError, match="repository-relative"):
        checker.findings(data)
    plan["evidence"]["path"] = "receipt.json"
    plan["steps"] += " changed"
    with pytest.raises(ValueError, match="scope"):
        checker.findings(data)

    plan["steps"] = plan["steps"].removesuffix(" changed")
    (tmp_path / "receipt.json").write_bytes(content + b"\n")
    with pytest.raises(ValueError, match="hash mismatch"):
        checker.findings(data)
