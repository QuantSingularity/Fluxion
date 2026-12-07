# Blockchain integration

This package connects the backend to the deployed Fluxion protocol contracts:
`SyntheticAssetFactory`, `FluxionLiquidityPoolManager`,
`SyntheticLiquidationEngine`, and `FluxionGovernanceToken`. It is disabled by
default, so the API behaves exactly as before until `BLOCKCHAIN_ENABLED=true`.

## What it does

| Capability                | How                                                                                                                                         |
| :------------------------ | :------------------------------------------------------------------------------------------------------------------------------------------ |
| Read protocol state       | Synthetic assets, positions, pools, liquidations, and governance token data, read live over JSON-RPC and returned as exact decimal strings. |
| Discover pools and events | Windowed `eth_getLogs` queries, so large block ranges never hit provider limits.                                                            |
| Operator transactions     | Price refresh, liquidations, auctions, pause and resume, and pool toggles, signed with `BLOCKCHAIN_PRIVATE_KEY` and gated by role.          |
| Wallet transactions       | Unsigned transaction payloads for mint, burn, liquidity, and staking, with any token approvals returned as separate unsigned transactions.  |
| Market views              | Every `/markets` pool and synthetic route accepts `source=onchain` and returns contract data in the existing response envelope.             |
| Health and metrics        | A `blockchain` entry in `/health/detailed`, and `fluxion_blockchain_*` Prometheus metrics.                                                  |

## Configuration

| Setting                                                                                                       | Purpose                                                                                            |
| :------------------------------------------------------------------------------------------------------------ | :------------------------------------------------------------------------------------------------- |
| `BLOCKCHAIN_ENABLED`                                                                                          | Master switch. Default `false`.                                                                    |
| `ETH_RPC_URL`, `ETH_CHAIN_ID`                                                                                 | RPC endpoint and the chain id it must report. A mismatch blocks signing and is shown in `/status`. |
| `SYNTHETIC_ASSET_ADDRESS`, `LIQUIDITY_POOL_ADDRESS`, `LIQUIDATION_ENGINE_ADDRESS`, `GOVERNANCE_TOKEN_ADDRESS` | Contract addresses. Each is validated at startup.                                                  |
| `BLOCKCHAIN_DEPLOYMENTS_FILE`                                                                                 | Manifest written by `code/blockchain/script/Deploy.s.sol`. Explicit addresses take precedence.     |
| `BLOCKCHAIN_PRIVATE_KEY`                                                                                      | Optional operator key, hidden from logs and `repr`. Without it, operator endpoints return 503.     |
| `MAX_GAS_PRICE`, `GAS_PRICE_STRATEGY`                                                                         | Fee cap in gwei and the low, medium, or high priority-fee multiplier.                              |
| `BLOCKCHAIN_REQUEST_TIMEOUT`, `BLOCKCHAIN_TX_TIMEOUT`, `BLOCKCHAIN_CONFIRMATIONS`                             | RPC timeout, receipt timeout, and confirmations to wait for.                                       |
| `BLOCKCHAIN_START_BLOCK`, `BLOCKCHAIN_LOG_CHUNK_SIZE`, `BLOCKCHAIN_MAX_LOG_RESULTS`                           | Where pool discovery starts, log window size, and the events page limit.                           |

## Endpoints

All routes are under `/api/v1/blockchain`. Reads are public. Operator routes need an `admin`, `super_admin`, or `risk_manager` role, and the prepare route needs any signed-in user.

| Group            | Routes                                                                                                                                                                                                                         |
| :--------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Status           | `GET status`, `GET contracts`                                                                                                                                                                                                  |
| Synthetic assets | `GET synthetics`, `GET synthetics/{asset_id}`, `GET synthetics/{asset_id}/positions/{address}`                                                                                                                                 |
| Pools            | `GET pools`, `GET pools/{pool_id}`, `GET pools/{pool_id}/liquidity/{address}`, `GET users/{address}/pools`                                                                                                                     |
| Liquidations     | `GET liquidation/status`, `GET liquidation/liquidators/{address}`, `GET liquidation/auctions/{asset_id}/{address}`                                                                                                             |
| Governance token | `GET governance-token`, `GET governance-token/{address}`                                                                                                                                                                       |
| Events and txs   | `GET events`, `GET transactions/{tx_hash}`                                                                                                                                                                                     |
| Wallet           | `POST transactions/prepare` with `action` of `mint`, `burn`, `add_liquidity`, `remove_liquidity`, `stake`, `unstake`, or `claim_rewards`                                                                                       |
| Operator         | `POST synthetics/{asset_id}/refresh-price`, `POST liquidation/liquidate`, `POST liquidation/auctions`, `POST liquidation/pause`, `POST liquidation/resume`, `POST pools/{pool_id}/activate`, `POST pools/{pool_id}/deactivate` |

Asset ids are either a symbol such as `sBTC` (right-padded to bytes32, like Solidity's `bytes32("sBTC")`) or a full 32-byte hex string. Hex that is not exactly 32 bytes is rejected instead of being treated as a symbol. Amounts are decimal strings in token units, and responses add `*_raw` fields with integer base units.

## Safety properties

| Property                | Behavior                                                                                                                                 |
| :---------------------- | :--------------------------------------------------------------------------------------------------------------------------------------- |
| Wrong-chain protection  | The signer refuses to send when the RPC chain id differs from `ETH_CHAIN_ID`.                                                            |
| Simulate before sending | Every transaction is dry-run through `eth_estimateGas`, so reverts surface as a `409` with the contract's reason instead of costing gas. |
| Fee cap                 | Transactions are refused when the network fee exceeds `MAX_GAS_PRICE`.                                                                   |
| Serialized nonces       | Sends from the operator key are serialized, so concurrent requests cannot reuse a nonce.                                                 |
| No secrets in output    | RPC URLs are reduced to scheme, host, and port in `/status`, and network error messages never echo the URL.                              |
| Exact amounts           | Unit conversion uses 200-digit decimal math, so no token amount is rounded.                                                              |

## Local workflow

```bash
# 1) Build and start a local chain (from code/blockchain)
forge build
anvil

# 2) Deploy and write deployments/31337.json (the factory needs the Chainlink
#    LINK pointer contract, which exists on public networks but not on a bare
#    chain; see tests/integration/test_blockchain_evm.py for a local stand-in)
TREASURY_ADDRESS=<address> INSURANCE_TOKEN=<erc20> \
  forge script script/Deploy.s.sol --rpc-url http://127.0.0.1:8545 \
  --private-key <deployer key> --broadcast

# 3) Run the backend against it (from code/backend)
BLOCKCHAIN_ENABLED=true ETH_CHAIN_ID=31337 \
  BLOCKCHAIN_DEPLOYMENTS_FILE=../blockchain/deployments/31337.json \
  uvicorn app.main:app --reload
```

## Tests

| Suite                     | Command                                                                              | Needs                                                                      |
| :------------------------ | :----------------------------------------------------------------------------------- | :------------------------------------------------------------------------- |
| Unit and route tests      | `pytest tests/unit/test_blockchain_*.py tests/integration/test_blockchain_routes.py` | Nothing beyond the backend requirements                                    |
| Real-EVM end-to-end tests | `pytest tests/integration/test_blockchain_evm.py`                                    | `anvil` on PATH and `forge build` in `code/blockchain`. Skipped otherwise. |

## Updating the ABIs

The bundled ABIs in `abi/` are generated from the Foundry build. After changing a contract:

```bash
cd code/blockchain && forge build
cd ../backend && python scripts/sync_blockchain_abis.py
npx prettier --write services/blockchain/abi
```
