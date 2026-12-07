// SPDX-License-Identifier: AGPL-3.0
pragma solidity 0.8.19;

import "forge-std/Script.sol";
import "../contracts/SyntheticAssetFactory.sol";
import "../contracts/LiquidityPoolManager.sol";
import "../contracts/SyntheticLiquidationEngine.sol";
import "../contracts/FluxionGovernanceToken.sol";

/// @notice Deploys the Fluxion protocol contracts and writes the addresses to
/// deployments/<chainId>.json, the format the backend reads through
/// BLOCKCHAIN_DEPLOYMENTS_FILE.
///
/// Required environment:
///   TREASURY_ADDRESS  receives governance token fees
///   INSURANCE_TOKEN   ERC-20 the liquidation engine holds as its reserve
///
/// Example:
///   forge script script/Deploy.s.sol --rpc-url $ETH_RPC_URL \
///     --private-key $DEPLOYER_KEY --broadcast
contract Deploy is Script {
    function run() external {
        address treasury = vm.envAddress("TREASURY_ADDRESS");
        address insuranceToken = vm.envAddress("INSURANCE_TOKEN");

        vm.startBroadcast();
        SyntheticAssetFactory factory = new SyntheticAssetFactory();
        FluxionLiquidityPoolManager pools = new FluxionLiquidityPoolManager();
        SyntheticLiquidationEngine engine = new SyntheticLiquidationEngine(
            address(factory),
            insuranceToken
        );
        FluxionGovernanceToken token = new FluxionGovernanceToken(
            "Fluxion Governance",
            "FLX",
            treasury
        );
        vm.stopBroadcast();

        string memory manifest = string.concat(
            '{"chainId":',
            vm.toString(block.chainid),
            ',"contracts":{"SyntheticAssetFactory":"',
            vm.toString(address(factory)),
            '","FluxionLiquidityPoolManager":"',
            vm.toString(address(pools)),
            '","SyntheticLiquidationEngine":"',
            vm.toString(address(engine)),
            '","FluxionGovernanceToken":"',
            vm.toString(address(token)),
            '"}}'
        );
        vm.createDir("deployments", true);
        string memory path = string.concat(
            "deployments/",
            vm.toString(block.chainid),
            ".json"
        );
        vm.writeFile(path, manifest);

        console.log("SyntheticAssetFactory", address(factory));
        console.log("FluxionLiquidityPoolManager", address(pools));
        console.log("SyntheticLiquidationEngine", address(engine));
        console.log("FluxionGovernanceToken", address(token));
        console.log("Wrote", path);
    }
}
