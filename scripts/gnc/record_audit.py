"""Record the trusted evaluator's normalized artifact after a live evaluation."""

import hashlib
import json
import os
from pathlib import Path

from scripts.gnc.advisory import MAX_ARTIFACT_BYTES
from src.governance.audit import REPOSITORY, Receipt, append


def main() -> None:
    """Bind the advisory to its triggering PR, evaluator revision and workflow attempt."""
    with (Path(os.environ["RUNNER_TEMP"]) / "gnc-advisory.json").open("rb") as stream:
        raw = stream.read(MAX_ARTIFACT_BYTES + 1)
    if len(raw) > MAX_ARTIFACT_BYTES:
        raise ValueError("Oversized advisory")
    report = json.loads(raw)
    with Path(os.environ["GITHUB_EVENT_PATH"]).open("rb") as stream:
        payload = stream.read(MAX_ARTIFACT_BYTES + 1)
    if len(payload) > MAX_ARTIFACT_BYTES:
        raise ValueError("Oversized event")
    event = json.loads(payload)
    pr = event["pull_request"]
    if (
        report["repository"].lower() != REPOSITORY
        or event["repository"]["full_name"].lower() != REPOSITORY
        or pr["number"] != report["pr_number"]
    ):
        raise ValueError("Advisory target mismatch")
    bindings = report["bindings"]
    head = bindings.get("head_sha")
    target = bindings.get("target_sha")
    if report["state"] != "needs-human" and (head != pr["head"]["sha"] or target != pr["base"]["sha"]):
        raise ValueError("Advisory revision mismatch")
    receipt = Receipt(
        event_id=f"{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}",
        repository="dashfin-fardb/financial-asset-relationship-db",
        pr_number=pr["number"],
        head_sha=pr["head"]["sha"],
        evaluated_head_sha=head,
        evaluated_target_sha=target,
        evaluator_sha=pr["base"]["sha"],
        state=report["state"],
        report_sha256=hashlib.sha256(raw).hexdigest(),
    )
    print(f"Recorded {receipt.event_id} version {append(receipt)}")


if __name__ == "__main__":
    main()
