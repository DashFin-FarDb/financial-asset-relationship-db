"""Read content-addressed SLA evidence without granting a write API."""

import hashlib
import json
from pathlib import Path

from .sla_models import MonthlySLAReport, SLAInventory, SLAWindow


def _unique_object(pairs: list[tuple]) -> dict:
    """Reject ambiguous duplicate JSON keys."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate report field")
        result[key] = value
    return result


def _read_json(path: Path, limit: int = 1_048_576) -> tuple[dict, bytes]:
    """Bound report reads before parsing operator-owned evidence."""
    with path.open("rb") as stream:
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise ValueError("SLA evidence exceeds size limit")
    try:
        value = json.loads(content, object_pairs_hook=_unique_object)
    except RecursionError:
        raise ValueError("SLA evidence exceeds nesting limit") from None
    if not isinstance(value, dict):
        raise ValueError("SLA evidence must be an object")
    return value, content


def read_inventory(path: str) -> SLAInventory:
    """Load an explicit independent enrollment inventory."""
    value, _ = _read_json(Path(path))
    return SLAInventory.model_validate(value)


def read_report(root: str, inventory: SLAInventory, window: SLAWindow) -> MonthlySLAReport:
    """Check containment, full-file integrity and tenant/month/deployment binding."""
    try:
        base = Path(root).resolve()
        path = (base / window.tenant / f"{window.month}-{window.sha256}.json").resolve()
    except RuntimeError:
        raise ValueError("Invalid SLA report filesystem evidence") from None
    if not path.is_relative_to(base):
        raise ValueError("Report path outside configured directory")
    value, content = _read_json(path, limit=8192)
    if hashlib.sha256(content).hexdigest() != window.sha256:
        raise ValueError("Report integrity mismatch")
    report = MonthlySLAReport.model_validate(value)
    if (report.tenant, report.month, report.deployment) != (window.tenant, window.month, inventory.deployment):
        raise ValueError("Report identity mismatch")
    return report
