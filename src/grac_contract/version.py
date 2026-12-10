"""Version constants and supported public import paths for the FarDb GRAC contract."""

from __future__ import annotations

from typing import Final

CONTRACT_API_VERSION: Final[str] = "1.0.0"
GRAC_SCHEMA_VERSION: Final[str] = "grac.v1"
ATTESTATION_VERSION: Final[str] = "v2"

SUPPORTED_IMPORT_PATHS: Final[tuple[str, ...]] = (
    "src.grac_contract",
    "src.grac_contract.version",
    "src.grac_contract.ports",
    "src.grac_contract.testkit",
    "src.grac_contract.agc",
)

__all__ = [
    "ATTESTATION_VERSION",
    "CONTRACT_API_VERSION",
    "GRAC_SCHEMA_VERSION",
    "SUPPORTED_IMPORT_PATHS",
]
