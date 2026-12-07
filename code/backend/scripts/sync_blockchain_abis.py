"""Regenerate the bundled contract ABIs from Foundry build output.

Run after changing a Solidity contract and rebuilding it:

    cd code/blockchain && forge build
    cd ../backend && python scripts/sync_blockchain_abis.py

The backend ships its ABIs under ``services/blockchain/abi`` so it can talk to
deployed contracts without a Foundry toolchain. Format the generated files with
Prettier afterwards (``npx prettier --write services/blockchain/abi``).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, Tuple

# Bundled ABI name -> (Foundry source file, contract name)
CONTRACTS: Dict[str, Tuple[str, str]] = {
    "SyntheticAssetFactory": ("SyntheticAssetFactory.sol", "SyntheticAssetFactory"),
    "FluxionLiquidityPoolManager": (
        "LiquidityPoolManager.sol",
        "FluxionLiquidityPoolManager",
    ),
    "SyntheticLiquidationEngine": (
        "SyntheticLiquidationEngine.sol",
        "SyntheticLiquidationEngine",
    ),
    "FluxionGovernanceToken": (
        "FluxionGovernanceToken.sol",
        "FluxionGovernanceToken",
    ),
}

BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = BACKEND_ROOT.parent / "blockchain" / "out"
DEFAULT_TARGET = BACKEND_ROOT / "services" / "blockchain" / "abi"


def sync(out_dir: Path, target_dir: Path) -> int:
    """Copy the ABI of every tracked contract; return the number written."""
    target_dir.mkdir(parents=True, exist_ok=True)
    written = 0
    for name, (source, contract) in CONTRACTS.items():
        artifact = out_dir / source / f"{contract}.json"
        if not artifact.is_file():
            print(f"missing build artifact: {artifact}", file=sys.stderr)
            return -1
        abi = json.loads(artifact.read_text(encoding="utf-8"))["abi"]
        destination = target_dir / f"{name}.json"
        destination.write_text(json.dumps(abi, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {destination} ({len(abi)} entries)")
        written += 1
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="forge out dir")
    parser.add_argument(
        "--target", type=Path, default=DEFAULT_TARGET, help="ABI destination dir"
    )
    args = parser.parse_args()
    return 0 if sync(args.out, args.target) > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
