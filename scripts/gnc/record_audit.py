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
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    pr = event["pull_request"]
    if (
        report["repository"].lower() != REPOSITORY
        or event["repository"]["full_name"].lower() != REPOSITORY
        or pr["number"] != report["pr_number"]
    ):
        raise ValueError("Advisory target mismatch")
    receipt = Receipt(
        event_id=f"{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}",
        repository=REPOSITORY,
        pr_number=pr["number"],
        head_sha=pr["head"]["sha"],
        evaluator_sha=pr["base"]["sha"],
        state=report["state"],
        report_sha256=hashlib.sha256(raw).hexdigest(),
    )
    print(f"Recorded {receipt.event_id} version {append(receipt)}")


if __name__ == "__main__":
    main()
