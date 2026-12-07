"""Contract registry: bundled ABIs and deployed addresses."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

from .encoding import is_zero_address, to_address
from .errors import BlockchainConfigError

ABI_DIR = Path(__file__).resolve().parent / "abi"

SYNTHETIC_ASSET_FACTORY = "SyntheticAssetFactory"
POOL_MANAGER = "FluxionLiquidityPoolManager"
LIQUIDATION_ENGINE = "SyntheticLiquidationEngine"
GOVERNANCE_TOKEN = "FluxionGovernanceToken"
ERC20 = "ERC20"


@dataclass(frozen=True)
class ContractSpec:
    """A protocol contract and the setting that holds its address."""

    name: str
    setting: str
    description: str


CONTRACT_SPECS: Dict[str, ContractSpec] = {
    SYNTHETIC_ASSET_FACTORY: ContractSpec(
        SYNTHETIC_ASSET_FACTORY,
        "SYNTHETIC_ASSET_ADDRESS",
        "Registers synthetic assets and manages collateralised positions",
    ),
    POOL_MANAGER: ContractSpec(
        POOL_MANAGER,
        "LIQUIDITY_POOL_ADDRESS",
        "Creates weighted liquidity pools and tracks provider liquidity",
    ),
    LIQUIDATION_ENGINE: ContractSpec(
        LIQUIDATION_ENGINE,
        "LIQUIDATION_ENGINE_ADDRESS",
        "Tiered liquidations, Dutch auctions, and keeper statistics",
    ),
    GOVERNANCE_TOKEN: ContractSpec(
        GOVERNANCE_TOKEN,
        "GOVERNANCE_TOKEN_ADDRESS",
        "Governance token with staking, vesting, and compliance controls",
    ),
}


@lru_cache(maxsize=None)
def load_abi(name: str) -> List[Dict[str, Any]]:
    """Load a bundled ABI by contract name."""
    path = ABI_DIR / f"{name}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BlockchainConfigError(f"ABI for {name} could not be loaded: {exc}")


def load_deployments(path: Optional[str]) -> Dict[str, str]:
    """Read a deployments file mapping contract names to addresses.

    Accepts either ``{"contracts": {"Name": "0x..."}}`` or a flat
    ``{"Name": "0x..."}`` object. Unknown names are ignored.
    """
    if not path:
        return {}
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BlockchainConfigError(
            f"BLOCKCHAIN_DEPLOYMENTS_FILE could not be read: {exc}"
        )
    contracts = payload.get("contracts", payload) if isinstance(payload, dict) else {}
    found: Dict[str, str] = {}
    for name in CONTRACT_SPECS:
        value = contracts.get(name) if isinstance(contracts, dict) else None
        if value:
            found[name] = to_address(value, f"deployments file entry {name}")
    return found


def resolve_addresses(settings: Any) -> Dict[str, Optional[str]]:
    """Resolve every protocol contract address.

    Explicit settings take precedence over the deployments file.
    """
    deployed = load_deployments(getattr(settings, "BLOCKCHAIN_DEPLOYMENTS_FILE", None))
    resolved: Dict[str, Optional[str]] = {}
    for name, spec in CONTRACT_SPECS.items():
        configured = getattr(settings, spec.setting, None)
        address = configured or deployed.get(name)
        resolved[name] = None if is_zero_address(address) else to_address(address)
    return resolved
