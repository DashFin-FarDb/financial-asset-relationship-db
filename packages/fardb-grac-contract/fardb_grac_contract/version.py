"""Version constants for the standalone ``fardb-grac-contract`` distribution."""

from __future__ import annotations

from typing import Final

CONTRACT_API_VERSION: Final[str] = "1.0.0"
GRAC_SCHEMA_VERSION: Final[str] = "grac.v1"
ATTESTATION_VERSION: Final[str] = "v2"

__all__ = [
    "ATTESTATION_VERSION",
    "CONTRACT_API_VERSION",
    "GRAC_SCHEMA_VERSION",
]
