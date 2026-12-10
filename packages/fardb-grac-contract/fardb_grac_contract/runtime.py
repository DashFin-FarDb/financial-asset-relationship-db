"""Controlled runtime loader binding ``fardb_grac_contract`` to ``src.grac_contract``.

Eliminates ad-hoc ``sys.path`` hacks and direct private ORM imports from downstream
consumers (such as ``DashFin-FarDb/agc-grac`` harnesses). Consumers interact exclusively
with the versioned public surface (``src.grac_contract``, ``src.grac_contract.ports``,
``src.grac_contract.testkit``, and ``src.grac_contract.agc``).
"""

from __future__ import annotations

import importlib
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from fardb_grac_contract.version import CONTRACT_API_VERSION


class FarDbContractUnavailableError(ImportError):
    """Raised when the FarDb runtime checkout exposing ``src.grac_contract`` cannot be loaded."""


@dataclass(frozen=True)
class FarDbContractBundle:
    """Typed handle to the validated FarDb public GRAC contract modules."""

    api_version: str
    contract: ModuleType
    ports: ModuleType | None = None
    testkit: ModuleType | None = None
    agc: ModuleType | None = None


def _resolve_fardb_checkout(fardb_root: Path | str | None = None) -> Path | None:
    """Locate a FarDb checkout containing ``src/grac_contract`` when not already importable."""
    candidates: list[Path] = []
    if fardb_root is not None:
        candidates.append(Path(fardb_root).expanduser())
    env_root = os.environ.get("FARDB_ROOT")
    if env_root:
        candidates.append(Path(env_root).expanduser())
    # If installed editable from <fardb>/packages/fardb-grac-contract, walk up 3 levels.
    pkg_ancestor = Path(__file__).resolve().parents[3]
    candidates.append(pkg_ancestor)
    # Sibling checkout convention: <workspace>/financial-asset-relationship-db
    cwd_sibling = Path.cwd().resolve().parent / "financial-asset-relationship-db"
    candidates.append(cwd_sibling)

    for candidate in candidates:
        if (candidate / "src" / "grac_contract" / "__init__.py").is_file():
            return candidate
    return None


def load_fardb_contract(
    *,
    fardb_root: Path | str | None = None,
    include_ports: bool = False,
    include_testkit: bool = False,
    include_agc: bool = False,
) -> FarDbContractBundle:
    """Import and version-check the public ``src.grac_contract`` modules.

    Performs zero implicit database connections and zero FastAPI initialization.
    """
    try:
        contract_mod = importlib.import_module("src.grac_contract")
    except ImportError:
        resolved = _resolve_fardb_checkout(fardb_root)
        if resolved is None:
            raise FarDbContractUnavailableError(
                "Could not locate FarDb runtime exposing 'src.grac_contract'. "
                "Set FARDB_ROOT or install fardb-grac-contract from a FarDb checkout."
            ) from None
        root_str = str(resolved)
        if root_str not in sys.path:
            sys.path.insert(0, root_str)
        try:
            contract_mod = importlib.import_module("src.grac_contract")
        except ImportError as exc:
            raise FarDbContractUnavailableError(f"Failed to import 'src.grac_contract' from {resolved}: {exc}") from exc

    loaded_version = getattr(contract_mod, "CONTRACT_API_VERSION", None)
    if loaded_version != CONTRACT_API_VERSION:
        raise FarDbContractUnavailableError(
            f"Incompatible FarDb contract version: expected {CONTRACT_API_VERSION!r}, got {loaded_version!r}"
        )

    ports_mod = importlib.import_module("src.grac_contract.ports") if include_ports else None
    testkit_mod = importlib.import_module("src.grac_contract.testkit") if include_testkit else None
    agc_mod = importlib.import_module("src.grac_contract.agc") if include_agc else None

    return FarDbContractBundle(
        api_version=loaded_version,
        contract=contract_mod,
        ports=ports_mod,
        testkit=testkit_mod,
        agc=agc_mod,
    )


__all__ = [
    "FarDbContractBundle",
    "FarDbContractUnavailableError",
    "load_fardb_contract",
]
