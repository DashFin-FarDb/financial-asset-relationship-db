# ruff: noqa: S101
"""Unit tests for QuarantineLedger hash-chain tamper detection, 0600 spool permissions, and zero-body custody."""

from __future__ import annotations

import json
import os
import stat
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

import pytest

from src.ingestion.entity_resolver import EntityCandidateScore
from src.ingestion.quarantine import (
    GENESIS_PREV_HASH,
    QuarantineLedger,
    verify_quarantine_spool_file,
)
from src.ingestion.security import compute_raw_sha256


def _write_from_process(path: str) -> None:
    ledger = QuarantineLedger(spool_path=path)
    for _ in range(10):
        ledger.record(
            source_id="feed",
            transport="udp_packet",
            raw_packet_sha256=compute_raw_sha256(b"{}"),
            reason_code="invalid_packet",
        )


@pytest.mark.unit
class TestQuarantineLedger:
    """Verify hash-chained receipts, tamper detection, file permissions, and zero raw-value leakage."""

    @staticmethod
    def test_verifier_detects_truncation_after_receipt(tmp_path: Path) -> None:
        spool = tmp_path / "truncated.ndjson"
        ledger = QuarantineLedger(spool_path=spool)
        ledger.record(
            source_id="feed",
            transport="udp_packet",
            raw_packet_sha256=compute_raw_sha256(b"{}"),
            reason_code="invalid_packet",
        )
        spool.write_bytes(b"")
        assert ledger.verify_integrity() == (False, 1, "spool_changed_or_corrupted")

    @staticmethod
    def test_separate_processes_serialize_spool_chain(tmp_path: Path) -> None:
        spool = tmp_path / "process-shared.ndjson"
        with ProcessPoolExecutor(max_workers=2) as executor:
            list(executor.map(_write_from_process, [str(spool), str(spool)]))
        assert verify_quarantine_spool_file(spool) == (True, 20, None)

    @staticmethod
    def test_independent_writers_serialize_spool_chain(tmp_path: Path) -> None:
        spool = tmp_path / "shared.ndjson"
        writers = [QuarantineLedger(spool_path=spool), QuarantineLedger(spool_path=spool)]

        def append(index: int) -> None:
            writers[index % 2].record(
                source_id="feed",
                transport="udp_packet",
                raw_packet_sha256=compute_raw_sha256(b"{}"),
                reason_code="invalid_packet",
            )

        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(append, range(40)))
        assert verify_quarantine_spool_file(spool) == (True, 40, None)

    @staticmethod
    def test_untrusted_diagnostic_values_are_not_persisted(tmp_path: Path) -> None:
        spool = tmp_path / "quarantine.ndjson"
        ledger = QuarantineLedger(spool_path=spool)
        receipt = ledger.record(
            source_id="feed_one",
            transport="webhook",
            raw_packet_sha256=compute_raw_sha256(b"{}"),
            reason_code="duplicate_json_key",
            diagnostics=("key:sensitive_value", "slot:subject", "line:12"),
        )
        assert receipt.diagnostics == ("slot:subject", "line:12")
        assert "sensitive_value" not in spool.read_text(encoding="utf-8")

    @staticmethod
    def test_hash_chain_continuity_spool_permissions_and_tamper_detection(tmp_path: Path) -> None:
        spool = tmp_path / "quarantine.ndjson"
        ledger = QuarantineLedger(spool_path=spool)

        sensitive_dirty_payload = b'{"subject":"SENSITIVE_PII_JOHN_DOE_SSN_999","object":"UNKNOWN"}'
        r1 = ledger.record(
            source_id="feed_one",
            transport="webhook",
            raw_packet_sha256=compute_raw_sha256(sensitive_dirty_payload),
            reason_code="entity_below_threshold",
            diagnostics=("slot:subject",),
            candidates=(EntityCandidateScore("AAPL_BOND_2030", 4100, 4, "grac.ingest.fuzzy_composite@1"),),
        )
        r2 = ledger.record(
            source_id="feed_one",
            transport="webhook",
            raw_packet_sha256=compute_raw_sha256(b'{"bad": 2}'),
            reason_code="missing_predicate",
        )

        assert r1.sequence == 1
        assert r1.prev_receipt_sha256 == GENESIS_PREV_HASH
        assert r2.sequence == 2
        assert r2.prev_receipt_sha256 == r1.receipt_sha256

        # Spool must never contain raw untrusted payload strings
        spool_text = spool.read_text(encoding="utf-8")
        assert "SENSITIVE_PII_JOHN_DOE_SSN_999" not in spool_text

        if os.name == "posix":
            mode = stat.S_IMODE(spool.stat().st_mode)
            assert mode == 0o600

        valid, count, err = verify_quarantine_spool_file(spool)
        assert valid is True
        assert count == 2
        assert err is None

        # Reopen ledger on existing spool and append 3rd receipt preserving chain continuity
        reopened = QuarantineLedger(spool_path=spool)
        r3 = reopened.record(
            source_id="feed_two",
            transport="cli_file",
            raw_packet_sha256=compute_raw_sha256(b'{"bad": 3}'),
            reason_code="ambiguous_datetime_format",
        )
        assert r3.sequence == 3
        assert r3.prev_receipt_sha256 == r2.receipt_sha256
        assert verify_quarantine_spool_file(spool) == (True, 3, None)

        # Tamper with line 2 reason_code and confirm verifier catches hash mismatch fail-closed
        lines = spool.read_text(encoding="utf-8").splitlines()
        tampered_obj = json.loads(lines[1])
        tampered_obj["reason_code"] = "forged_reason"
        lines[1] = json.dumps(tampered_obj, sort_keys=True)
        spool.write_text("\n".join(lines) + "\n", encoding="utf-8")

        tamper_valid, _tamper_count, tamper_err = verify_quarantine_spool_file(spool)
        assert tamper_valid is False
        assert tamper_err == "receipt_hash_tampered_at_seq_2"

    @staticmethod
    def test_unterminated_spool_and_credential_source_id_are_guarded(tmp_path: Path) -> None:
        spool = tmp_path / "unterminated.ndjson"
        ledger = QuarantineLedger(spool_path=spool)
        pat_like = "ghp_" + ("A" * 36)
        rec = ledger.record(
            source_id=pat_like,
            transport="webhook",
            raw_packet_sha256=compute_raw_sha256(b"{}"),
            reason_code="invalid_packet",
        )
        assert rec.source_id == "redacted_secret_source"
        assert pat_like not in spool.read_text(encoding="utf-8")

        # Strip trailing newline and verify fail-closed detection
        raw_no_nl = spool.read_bytes().rstrip(b"\n")
        spool.write_bytes(raw_no_nl)
        assert verify_quarantine_spool_file(spool)[0] is False
        with pytest.raises(RuntimeError, match="spool_missing_trailing_newline"):
            QuarantineLedger(spool_path=spool)
