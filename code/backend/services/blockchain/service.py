"""Domain-level access to the Fluxion protocol contracts.

``BlockchainService`` turns the raw contract interfaces into the shapes the
API returns: reads of synthetic assets, liquidity pools, liquidations, and the
governance token; keeper and operator writes signed with the configured key;
and unsigned transaction payloads that end users sign in their own wallets.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Mapping, Optional
from urllib.parse import urlsplit

from eth_utils import event_abi_to_log_topic

from .client import ChainClient, to_hex
from .contracts import (
    CONTRACT_SPECS,
    ERC20,
    GOVERNANCE_TOKEN,
    LIQUIDATION_ENGINE,
    POOL_MANAGER,
    SYNTHETIC_ASSET_FACTORY,
    load_abi,
    resolve_addresses,
)
from .encoding import (
    asset_id_to_bytes32,
    bytes32_to_hex,
    bytes32_to_text,
    clamp_page,
    from_units,
    hex32_to_bytes,
    is_zero_address,
    jsonable,
    position_key,
    to_address,
    to_units,
)
from .errors import (
    BlockchainConfigError,
    BlockchainDisabledError,
    BlockchainError,
    BlockchainInputError,
    BlockchainNotFoundError,
    BlockchainRevertError,
)

logger = logging.getLogger(__name__)

# Short names accepted by the events endpoint.
CONTRACT_ALIASES = {
    "factory": SYNTHETIC_ASSET_FACTORY,
    "synthetics": SYNTHETIC_ASSET_FACTORY,
    "pools": POOL_MANAGER,
    "liquidation": LIQUIDATION_ENGINE,
    "token": GOVERNANCE_TOKEN,
    "governance": GOVERNANCE_TOKEN,
}

PREPARE_ACTIONS = (
    "mint",
    "burn",
    "add_liquidity",
    "remove_liquidity",
    "stake",
    "unstake",
    "claim_rewards",
)

# eth_getLogs windows an explicit block range may span, in multiples of the
# configured chunk size.
_MAX_EVENT_WINDOWS = 50


def _safe_endpoint(url: str) -> str:
    """Return scheme, host, and port only, so API keys in URLs never leak."""
    parts = urlsplit(url)
    host = parts.hostname or "unknown"
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}"


class BlockchainService:
    """Reads protocol state and sends transactions through :class:`ChainClient`."""

    def __init__(self, settings: Optional[Any] = None) -> None:
        if settings is None:
            from config.settings import settings as app_settings

            settings = app_settings.blockchain
        self._settings = settings
        self._client = ChainClient(settings)
        self._addresses: Optional[Dict[str, Optional[str]]] = None
        self._decimals: Dict[str, int] = {}
        self._event_topics: Optional[Dict[str, Any]] = None

    # -------------------------------------------------------------- lifecycle

    @property
    def enabled(self) -> bool:
        return bool(self._settings.BLOCKCHAIN_ENABLED)

    @property
    def client(self) -> ChainClient:
        return self._client

    async def startup(self) -> None:
        """Connect and log configuration problems; never raises."""
        if not self.enabled:
            logger.info("Blockchain integration is disabled")
            return
        try:
            report = await self.status()
        except Exception as exc:
            logger.warning("Blockchain integration failed to start: %s", exc)
            return
        if not report["connected"]:
            logger.warning("Blockchain RPC is not reachable: %s", report["error"])
            return
        for name, info in report["contracts"].items():
            if not info["configured"]:
                logger.warning("Contract %s has no configured address", name)
            elif info["deployed"] is False:
                logger.warning("No contract code at the %s address", name)
        logger.info(
            "Blockchain integration ready on chain %s at block %s",
            report["network"]["chain_id"],
            report["network"]["latest_block"],
        )

    async def shutdown(self) -> None:
        await self._client.close()

    # ---------------------------------------------------------------- helpers

    def _require_enabled(self) -> None:
        if not self.enabled:
            raise BlockchainDisabledError(
                "on-chain integration is disabled; set BLOCKCHAIN_ENABLED=true"
            )

    def _resolved(self) -> Dict[str, Optional[str]]:
        if self._addresses is None:
            self._addresses = resolve_addresses(self._settings)
        return self._addresses

    def _address(self, name: str) -> str:
        address = self._resolved().get(name)
        if is_zero_address(address):
            raise BlockchainConfigError(
                f"{name} address is not configured; set "
                f"{CONTRACT_SPECS[name].setting} or BLOCKCHAIN_DEPLOYMENTS_FILE"
            )
        return str(address)

    def _contract(self, name: str) -> Any:
        self._require_enabled()
        return self._client.contract(name, self._address(name))

    async def _try(self, awaitable: Any) -> Any:
        """Await a call, returning None if it reverts or the RPC fails."""
        try:
            return await awaitable
        except BlockchainError:
            return None

    async def _decimals_of(self, token: str) -> int:
        key = token.lower()
        if key not in self._decimals:
            value = await self._try(
                self._client.call(
                    self._client.contract(ERC20, token).functions.decimals()
                )
            )
            if value is None:
                return 18
            self._decimals[key] = int(value)
        return self._decimals[key]

    async def _token_info(self, token: str) -> Dict[str, Any]:
        erc20 = self._client.contract(ERC20, token)
        name, symbol, supply = await asyncio.gather(
            self._try(self._client.call(erc20.functions.name())),
            self._try(self._client.call(erc20.functions.symbol())),
            self._try(self._client.call(erc20.functions.totalSupply())),
        )
        decimals = await self._decimals_of(token)
        return {
            "address": to_address(token),
            "name": name,
            "symbol": symbol,
            "decimals": decimals,
            "total_supply": None if supply is None else from_units(supply, decimals),
            "total_supply_raw": None if supply is None else str(supply),
        }

    async def _chain_time(self) -> int:
        return int((await self._client.latest_block())["timestamp"])

    # ----------------------------------------------------------------- status

    async def status(self) -> Dict[str, Any]:
        """Connection, signer, and contract-deployment report."""
        report: Dict[str, Any] = {
            "enabled": self.enabled,
            "connected": False,
            "network": {
                "rpc": _safe_endpoint(self._settings.ETH_RPC_URL),
                "chain_id": None,
                "expected_chain_id": int(self._settings.ETH_CHAIN_ID),
                "chain_id_matches": None,
                "latest_block": None,
            },
            "signer": {
                "configured": self._client.signer_address is not None,
                "address": self._client.signer_address,
                "balance_wei": None,
                "balance": None,
                "can_send": False,
            },
            "contracts": {},
            "error": None,
        }
        try:
            addresses = self._resolved()
        except BlockchainError as exc:
            report["error"] = exc.message
            addresses = {name: None for name in CONTRACT_SPECS}
        for name, spec in CONTRACT_SPECS.items():
            report["contracts"][name] = {
                "address": addresses.get(name),
                "configured": addresses.get(name) is not None,
                "deployed": None,
                "setting": spec.setting,
            }
        if not self.enabled:
            return report
        try:
            chain_id = await self._client.chain_id()
            block = await self._client.block_number()
            report["connected"] = True
            report["network"]["chain_id"] = chain_id
            report["network"]["latest_block"] = block
            matches = chain_id == int(self._settings.ETH_CHAIN_ID)
            report["network"]["chain_id_matches"] = matches
            signer = self._client.signer_address
            if signer is not None:
                balance = await self._client.get_balance(signer)
                report["signer"]["balance_wei"] = str(balance)
                report["signer"]["balance"] = from_units(balance, 18)
                report["signer"]["can_send"] = matches
            names = [n for n, info in report["contracts"].items() if info["configured"]]
            codes = await asyncio.gather(
                *[self._client.get_code(addresses[n]) for n in names]
            )
            for name, code in zip(names, codes):
                report["contracts"][name]["deployed"] = len(code) > 0
        except BlockchainError as exc:
            report["connected"] = False
            report["error"] = exc.message
        return report

    def contracts_info(self) -> Dict[str, Any]:
        """Configured contract addresses and what each contract does."""
        self._require_enabled()
        addresses = self._resolved()
        return {
            name: {
                "address": addresses.get(name),
                "setting": spec.setting,
                "description": spec.description,
            }
            for name, spec in CONTRACT_SPECS.items()
        }

    # ------------------------------------------------------ synthetic assets

    async def _factory_parameters(self, factory: Any) -> Dict[str, Any]:
        fn = factory.functions
        values = await asyncio.gather(
            *[
                self._client.call(call)
                for call in (
                    fn.MIN_CR(),
                    fn.LIQ_CR(),
                    fn.LIQ_BONUS(),
                    fn.STABILITY_FEE(),
                    fn.ORACLE_STALENESS(),
                    fn.MAX_LIQUIDATION_BPS(),
                )
            ]
        )
        keys = (
            "min_collateral_ratio_bps",
            "liquidation_ratio_bps",
            "liquidation_bonus_bps",
            "stability_fee_bps_per_year",
            "oracle_staleness_seconds",
            "max_liquidation_bps",
        )
        return {key: int(value) for key, value in zip(keys, values)}

    async def _synthetic_detail(
        self, factory: Any, asset_id: bytes, now: int, staleness: int
    ) -> Dict[str, Any]:
        fn = factory.functions
        asset, minted = await asyncio.gather(
            self._client.call(fn.syntheticAssets(asset_id)),
            self._client.call(fn.totalMinted(asset_id)),
        )
        (
            synthetic_token,
            collateral_token,
            price_oracle,
            chainlink_oracle,
            job_id,
            chainlink_fee,
            cached_price,
            cached_timestamp,
            active,
        ) = asset
        if is_zero_address(synthetic_token):
            raise BlockchainNotFoundError(
                f"synthetic asset {bytes32_to_hex(asset_id)} is not registered"
            )
        oracle: Optional[Mapping[str, Any]] = None
        oracle_error: Optional[str] = None
        try:
            price18, updated_at = await self._client.call(fn.getOraclePrice(asset_id))
            age = max(now - int(updated_at), 0)
            oracle = {
                "price": from_units(price18, 18),
                "price_raw": str(price18),
                "updated_at": int(updated_at),
                "age_seconds": age,
                "stale": age > staleness,
            }
        except BlockchainRevertError as exc:
            oracle_error = exc.message
        synthetic_info, collateral_info = await asyncio.gather(
            self._token_info(synthetic_token), self._token_info(collateral_token)
        )
        return {
            "asset_id": bytes32_to_hex(asset_id),
            "symbol": bytes32_to_text(asset_id),
            "active": bool(active),
            "synthetic_token": synthetic_info,
            "collateral_token": collateral_info,
            "price_oracle": to_address(price_oracle),
            "chainlink_oracle": (
                None
                if is_zero_address(chainlink_oracle)
                else to_address(chainlink_oracle)
            ),
            "chainlink_job_id": bytes32_to_hex(job_id),
            "chainlink_fee_raw": str(chainlink_fee),
            "oracle": oracle,
            "oracle_error": oracle_error,
            "cached_price": from_units(cached_price, 18),
            "cached_price_timestamp": int(cached_timestamp),
            "total_minted": from_units(minted, 18),
            "total_minted_raw": str(minted),
        }

    async def list_synthetics(self, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        limit, offset = clamp_page(limit, offset)
        factory = self._contract(SYNTHETIC_ASSET_FACTORY)
        fn = factory.functions
        total = int(await self._client.call(fn.getAssetCount()))
        indices = range(offset, min(offset + limit, total))
        ids, params, now = await asyncio.gather(
            asyncio.gather(*[self._client.call(fn.assetIds(i)) for i in indices]),
            self._factory_parameters(factory),
            self._chain_time(),
        )
        staleness = params["oracle_staleness_seconds"]
        items = await asyncio.gather(
            *[self._synthetic_detail(factory, bytes(i), now, staleness) for i in ids]
        )
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "parameters": params,
            "items": list(items),
        }

    async def get_synthetic(self, asset_id: str) -> Dict[str, Any]:
        key = asset_id_to_bytes32(asset_id)
        factory = self._contract(SYNTHETIC_ASSET_FACTORY)
        params, now = await asyncio.gather(
            self._factory_parameters(factory), self._chain_time()
        )
        detail = await self._synthetic_detail(
            factory, key, now, params["oracle_staleness_seconds"]
        )
        detail["parameters"] = params
        return detail

    async def get_position(self, asset_id: str, user: str) -> Dict[str, Any]:
        key = asset_id_to_bytes32(asset_id)
        holder = to_address(user, "address")
        factory = self._contract(SYNTHETIC_ASSET_FACTORY)
        fn = factory.functions
        collateral_token = await self._client.call(fn.collateralOf(key))
        if is_zero_address(collateral_token):
            raise BlockchainNotFoundError(
                f"synthetic asset {bytes32_to_hex(key)} is not registered"
            )
        position, stored, params, decimals = await asyncio.gather(
            self._client.call(fn.getPosition(key, holder)),
            self._client.call(fn.positions(key, holder)),
            self._factory_parameters(factory),
            self._decimals_of(collateral_token),
        )
        collateral, debt, ratio_bps, liquidatable = position
        if debt == 0:
            health = "no_debt"
        elif liquidatable:
            health = "liquidatable"
        elif ratio_bps < params["min_collateral_ratio_bps"]:
            health = "undercollateralized"
        else:
            health = "healthy"
        return {
            "asset_id": bytes32_to_hex(key),
            "symbol": bytes32_to_text(key),
            "user": holder,
            "collateral": from_units(collateral, decimals),
            "collateral_raw": str(collateral),
            "debt": from_units(debt, 18),
            "debt_raw": str(debt),
            "collateral_ratio_bps": int(ratio_bps),
            "collateral_ratio_percent": from_units(int(ratio_bps), 2),
            "is_liquidatable": bool(liquidatable),
            "health": health,
            "fee_timestamp": int(stored[2]),
            "min_collateral_ratio_bps": params["min_collateral_ratio_bps"],
            "liquidation_ratio_bps": params["liquidation_ratio_bps"],
        }

    # ------------------------------------------------------- liquidity pools

    async def _pool_detail(self, manager: Any, pool_id: bytes) -> Dict[str, Any]:
        fn = manager.functions
        assets, weights, fee, amplification, active, liquidity = (
            await self._client.call(fn.getPool(pool_id))
        )
        if not assets:
            raise BlockchainNotFoundError(
                f"pool {bytes32_to_hex(pool_id)} does not exist"
            )
        infos, prices = await asyncio.gather(
            asyncio.gather(*[self._token_info(a) for a in assets]),
            asyncio.gather(
                *[
                    self._try(self._client.call(fn.getAssetPrice(a, pool_id)))
                    for a in assets
                ]
            ),
        )
        return {
            "pool_id": bytes32_to_hex(pool_id),
            "active": bool(active),
            "fee": from_units(fee, 18),
            "fee_percent": from_units(int(fee) * 100, 18),
            "amplification": int(amplification),
            "total_liquidity": from_units(liquidity, 18),
            "total_liquidity_raw": str(liquidity),
            "assets": [
                {
                    **info,
                    "weight": from_units(weight, 18),
                    "weight_percent": from_units(int(weight) * 100, 18),
                    "oracle_price_raw": None if price is None else str(price),
                }
                for info, weight, price in zip(infos, weights, prices)
            ],
        }

    async def _pool_ids(self, from_block: Optional[int]) -> List[bytes]:
        manager = self._contract(POOL_MANAGER)
        latest = await self._client.block_number()
        start = (
            self._settings.BLOCKCHAIN_START_BLOCK if from_block is None else from_block
        )
        logs = await self._client.get_logs(manager, "PoolCreated", start, latest)
        return [bytes(log["args"]["poolId"]) for log in logs]

    async def list_pools(
        self, limit: int = 50, offset: int = 0, from_block: Optional[int] = None
    ) -> Dict[str, Any]:
        limit, offset = clamp_page(limit, offset)
        manager = self._contract(POOL_MANAGER)
        ids = await self._pool_ids(from_block)
        page = ids[offset : offset + limit]
        items = await asyncio.gather(*[self._pool_detail(manager, pid) for pid in page])
        return {
            "total": len(ids),
            "limit": limit,
            "offset": offset,
            "items": list(items),
        }

    async def get_pool(self, pool_id: str) -> Dict[str, Any]:
        key = hex32_to_bytes(pool_id, "pool_id")
        return await self._pool_detail(self._contract(POOL_MANAGER), key)

    async def get_user_liquidity(self, pool_id: str, user: str) -> Dict[str, Any]:
        key = hex32_to_bytes(pool_id, "pool_id")
        holder = to_address(user, "address")
        fn = self._contract(POOL_MANAGER).functions
        amount = await self._client.call(fn.getUserLiquidity(key, holder))
        return {
            "pool_id": bytes32_to_hex(key),
            "user": holder,
            "liquidity": from_units(amount, 18),
            "liquidity_raw": str(amount),
        }

    async def get_user_pools(self, user: str) -> Dict[str, Any]:
        holder = to_address(user, "address")
        fn = self._contract(POOL_MANAGER).functions
        count = int(await self._client.call(fn.getUserPoolCount(holder)))
        ids = await asyncio.gather(
            *[self._client.call(fn.getUserPoolAtIndex(holder, i)) for i in range(count)]
        )
        return {
            "user": holder,
            "total": count,
            "pool_ids": [bytes32_to_hex(bytes(i)) for i in ids],
        }

    # ----------------------------------------------------------- liquidations

    async def liquidation_status(self) -> Dict[str, Any]:
        engine = self._contract(LIQUIDATION_ENGINE)
        fn = engine.functions
        names = (
            "liquidationsPaused",
            "totalBadDebt",
            "totalLiquidatedUSD",
            "insuranceFund",
            "vault",
            "LIQ_CR_SOFT",
            "LIQ_CR_HARD",
            "LIQ_CR_CRIT",
            "BONUS_SOFT",
            "BONUS_HARD",
            "BONUS_CRIT",
            "MAX_LIQUIDATION_RATIO",
            "AUCTION_DURATION",
            "AUCTION_BPS_PER_BLOCK",
        )
        values = await asyncio.gather(
            *[self._client.call(getattr(fn, name)()) for name in names]
        )
        data = dict(zip(names, values))
        # The insurance fund is an ERC-20 reserve that the engine itself holds.
        fund_token = to_address(data["insuranceFund"])
        fund_info, fund_balance = await asyncio.gather(
            self._token_info(fund_token),
            self._client.call(
                self._client.contract(ERC20, fund_token).functions.balanceOf(
                    engine.address
                )
            ),
        )
        insurance = {
            "token": fund_info,
            "balance": from_units(fund_balance, fund_info["decimals"]),
            "balance_raw": str(fund_balance),
        }
        return {
            "paused": bool(data["liquidationsPaused"]),
            "total_bad_debt": from_units(data["totalBadDebt"], 18),
            "total_bad_debt_raw": str(data["totalBadDebt"]),
            "total_liquidated_usd": from_units(data["totalLiquidatedUSD"], 18),
            "total_liquidated_usd_raw": str(data["totalLiquidatedUSD"]),
            "insurance_fund": insurance,
            "vault": to_address(data["vault"]),
            "tiers": {
                "soft": {
                    "ratio_bps": int(data["LIQ_CR_SOFT"]),
                    "bonus_bps": int(data["BONUS_SOFT"]),
                },
                "hard": {
                    "ratio_bps": int(data["LIQ_CR_HARD"]),
                    "bonus_bps": int(data["BONUS_HARD"]),
                },
                "critical": {
                    "ratio_bps": int(data["LIQ_CR_CRIT"]),
                    "bonus_bps": int(data["BONUS_CRIT"]),
                },
            },
            "max_liquidation_ratio_bps": int(data["MAX_LIQUIDATION_RATIO"]),
            "auction_duration_blocks": int(data["AUCTION_DURATION"]),
            "auction_discount_bps_per_block": int(data["AUCTION_BPS_PER_BLOCK"]),
        }

    async def get_liquidator_stats(self, address: str) -> Dict[str, Any]:
        holder = to_address(address, "address")
        fn = self._contract(LIQUIDATION_ENGINE).functions
        total, bonus, debt = await self._client.call(fn.liquidatorStats(holder))
        return {
            "liquidator": holder,
            "total_liquidations": int(total),
            "total_bonus_earned": from_units(bonus, 18),
            "total_bonus_earned_raw": str(bonus),
            "total_debt_repaid": from_units(debt, 18),
            "total_debt_repaid_raw": str(debt),
        }

    async def get_auction(self, asset_id: str, user: str) -> Dict[str, Any]:
        key = asset_id_to_bytes32(asset_id)
        holder = to_address(user, "address")
        fn = self._contract(LIQUIDATION_ENGINE).functions
        auction_key = position_key(key, holder)
        start_block, active = await self._client.call(fn.auctions(auction_key))
        bonus = await self._try(self._client.call(fn.getAuctionBonus(key, holder)))
        return {
            "asset_id": bytes32_to_hex(key),
            "user": holder,
            "position_key": bytes32_to_hex(auction_key),
            "active": bool(active),
            "start_block": int(start_block),
            "current_bonus_bps": None if bonus is None else int(bonus),
        }

    # ------------------------------------------------------ governance token

    async def token_info(self) -> Dict[str, Any]:
        token = self._contract(GOVERNANCE_TOKEN)
        fn = token.functions
        names = (
            "name",
            "symbol",
            "decimals",
            "totalSupply",
            "MAX_SUPPLY",
            "totalStaked",
            "paused",
            "rewardRate",
            "treasury",
            "treasuryFeeRate",
            "maxTransferAmount",
            "dailyTransferLimit",
            "proposalThreshold",
            "quorumPercentage",
            "votingDelay",
            "votingPeriod",
            "whitelistEnabled",
            "totalFeesCollected",
            "totalVestingAmount",
        )
        values = await asyncio.gather(
            *[self._client.call(getattr(fn, name)()) for name in names]
        )
        data = dict(zip(names, values))
        decimals = int(data["decimals"])

        def amount(key: str) -> str:
            return from_units(data[key], decimals)

        return {
            "address": token.address,
            "name": data["name"],
            "symbol": data["symbol"],
            "decimals": decimals,
            "total_supply": amount("totalSupply"),
            "max_supply": amount("MAX_SUPPLY"),
            "total_staked": amount("totalStaked"),
            "total_fees_collected": amount("totalFeesCollected"),
            "total_vesting_amount": amount("totalVestingAmount"),
            "paused": bool(data["paused"]),
            "reward_rate": int(data["rewardRate"]),
            "treasury": to_address(data["treasury"]),
            "treasury_fee_rate_bps": int(data["treasuryFeeRate"]),
            "max_transfer_amount": amount("maxTransferAmount"),
            "daily_transfer_limit": amount("dailyTransferLimit"),
            "whitelist_enabled": bool(data["whitelistEnabled"]),
            "governance": {
                "proposal_threshold": amount("proposalThreshold"),
                "quorum_percent": int(data["quorumPercentage"]),
                "voting_delay": int(data["votingDelay"]),
                "voting_period": int(data["votingPeriod"]),
            },
        }

    async def token_account(self, address: str) -> Dict[str, Any]:
        holder = to_address(address, "address")
        token = self._contract(GOVERNANCE_TOKEN)
        fn = token.functions
        decimals = await self._decimals_of(token.address)
        (
            balance,
            votes,
            staking,
            rewards,
            blacklisted,
            whitelisted,
            schedules,
        ) = await asyncio.gather(
            self._client.call(fn.balanceOf(holder)),
            self._client.call(fn.getVotes(holder)),
            self._client.call(fn.stakingInfo(holder)),
            self._client.call(fn.pendingRewards(holder)),
            self._client.call(fn.blacklisted(holder)),
            self._client.call(fn.whitelisted(holder)),
            self._client.call(fn.getVestingScheduleCount(holder)),
        )
        staked, staked_at, last_claim, lock_period, locked = staking
        return {
            "address": holder,
            "balance": from_units(balance, decimals),
            "balance_raw": str(balance),
            "voting_power": from_units(votes, decimals),
            "staking": {
                "staked": from_units(staked, decimals),
                "staked_raw": str(staked),
                "staked_at": int(staked_at),
                "last_reward_claim": int(last_claim),
                "lock_period": int(lock_period),
                "locked": bool(locked),
                "pending_rewards": from_units(rewards, decimals),
            },
            "blacklisted": bool(blacklisted),
            "whitelisted": bool(whitelisted),
            "vesting_schedules": int(schedules),
        }

    # ---------------------------------------------------------------- events

    def _topic_map(self) -> Dict[str, Any]:
        """Map event topic hashes to ``(contract name, event name)`` pairs."""
        if self._event_topics is None:
            mapping: Dict[str, Any] = {}
            for name in CONTRACT_SPECS:
                for item in load_abi(name):
                    if item.get("type") == "event":
                        topic = "0x" + event_abi_to_log_topic(item).hex()
                        mapping.setdefault(topic, []).append((name, item["name"]))
            self._event_topics = mapping
        return self._event_topics

    def _decode_log(self, log: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        topics = log.get("topics") or []
        if not topics:
            return None
        topic = to_hex(topics[0])
        addresses = self._resolved()
        for contract_name, event_name in self._topic_map().get(topic, []):
            expected = addresses.get(contract_name)
            if expected is None or str(log["address"]).lower() != expected.lower():
                continue
            contract = self._client.contract(contract_name, expected)
            try:
                decoded = getattr(contract.events, event_name)().process_log(log)
            except Exception:
                continue
            return {
                "contract": contract_name,
                "event": event_name,
                "address": expected,
                "log_index": int(log["logIndex"]),
                "args": jsonable(dict(decoded["args"])),
            }
        return None

    async def get_events(
        self,
        contract: str,
        event: str,
        from_block: Optional[int] = None,
        to_block: Optional[int] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        """Return recent events of one type, newest first."""
        name = CONTRACT_ALIASES.get(contract.lower(), contract)
        if name not in CONTRACT_SPECS:
            raise BlockchainInputError(
                "contract must be one of: " + ", ".join(sorted(CONTRACT_ALIASES))
            )
        known = {i["name"] for i in load_abi(name) if i.get("type") == "event"}
        if event not in known:
            raise BlockchainInputError(
                f"{name} has no event {event}; known events: "
                + ", ".join(sorted(known))
            )
        maximum = int(self._settings.BLOCKCHAIN_MAX_LOG_RESULTS)
        if limit < 1 or limit > maximum:
            raise BlockchainInputError(f"limit must be between 1 and {maximum}")
        instance = self._contract(name)
        latest = await self._client.block_number()
        end = latest if to_block is None else min(to_block, latest)
        window = int(self._settings.BLOCKCHAIN_LOG_CHUNK_SIZE)
        start = max(end - window + 1, 0) if from_block is None else from_block
        if start < 0 or start > end:
            raise BlockchainInputError("from_block must not be after to_block")
        if end - start + 1 > window * _MAX_EVENT_WINDOWS:
            raise BlockchainInputError(
                f"block range too large; query at most {window * _MAX_EVENT_WINDOWS} blocks"
            )
        logs = await self._client.get_logs(
            instance, event, start, end, limit=limit, newest_first=True
        )
        return {
            "contract": name,
            "event": event,
            "from_block": start,
            "to_block": end,
            "items": [
                {
                    "block_number": int(log["blockNumber"]),
                    "transaction_hash": to_hex(log["transactionHash"]),
                    "log_index": int(log["logIndex"]),
                    "args": jsonable(dict(log["args"])),
                }
                for log in logs
            ],
        }

    # ---------------------------------------------------------- transactions

    def _receipt_summary(self, receipt: Mapping[str, Any]) -> Dict[str, Any]:
        events = []
        for log in receipt.get("logs", []):
            decoded = self._decode_log(log)
            if decoded is not None:
                events.append(decoded)
        return {
            "transaction_hash": to_hex(receipt["transactionHash"]),
            "status": "success" if int(receipt["status"]) == 1 else "reverted",
            "block_number": int(receipt["blockNumber"]),
            "from": receipt["from"],
            "to": receipt.get("to"),
            "gas_used": int(receipt["gasUsed"]),
            "effective_gas_price": int(receipt.get("effectiveGasPrice", 0)),
            "events": events,
        }

    async def get_transaction(self, tx_hash: str) -> Dict[str, Any]:
        self._require_enabled()
        key = hex32_to_bytes(tx_hash, "tx_hash")
        text = bytes32_to_hex(key)
        receipt = await self._client.get_receipt(text)
        if receipt is None:
            pending = await self._client.get_transaction(text)
            if pending is None:
                raise BlockchainNotFoundError(f"transaction {text} was not found")
            return {
                "transaction_hash": text,
                "status": "pending",
                "from": pending["from"],
                "to": pending.get("to"),
                "events": [],
            }
        return self._receipt_summary(receipt)

    async def _transact(
        self, contract_name: str, function: str, *args: Any
    ) -> Dict[str, Any]:
        contract = self._contract(contract_name)
        data = contract.encode_abi(function, args=list(args))
        receipt = await self._client.send(
            contract.address, data, contract_name, function
        )
        return {"transaction": self._receipt_summary(receipt)}

    # -------------------------------------------------- operator (signed) writes

    async def refresh_price(self, asset_id: str) -> Dict[str, Any]:
        key = asset_id_to_bytes32(asset_id)
        return await self._transact(SYNTHETIC_ASSET_FACTORY, "refreshPrice", key)

    async def _ensure_allowance(
        self, token: str, spender: str, amount: int
    ) -> Optional[Dict[str, Any]]:
        """Approve ``spender`` from the signer if its allowance is too low."""
        owner = self._client.signer_address
        if owner is None:
            raise BlockchainConfigError(
                "BLOCKCHAIN_PRIVATE_KEY is not configured; this operation needs a signer"
            )
        erc20 = self._client.contract(ERC20, token)
        current = int(
            await self._client.call(erc20.functions.allowance(owner, spender))
        )
        if current >= amount:
            return None
        data = erc20.encode_abi("approve", args=[spender, amount])
        receipt = await self._client.send(token, data, ERC20, "approve")
        return self._receipt_summary(receipt)

    async def liquidate(
        self, asset_id: str, user: str, debt_repaid: str
    ) -> Dict[str, Any]:
        """Liquidate part of a position as the configured signer.

        The engine pulls the repaid synthetic tokens from the liquidator, so
        the signer must hold them; the allowance is granted here when needed.
        """
        key = asset_id_to_bytes32(asset_id)
        holder = to_address(user, "user")
        amount = to_units(debt_repaid, 18, "debt_repaid")
        factory = self._contract(SYNTHETIC_ASSET_FACTORY)
        synthetic = await self._client.call(factory.functions.syntheticOf(key))
        if is_zero_address(synthetic):
            raise BlockchainNotFoundError(
                f"synthetic asset {bytes32_to_hex(key)} is not registered"
            )
        approval = await self._ensure_allowance(
            synthetic, self._address(LIQUIDATION_ENGINE), amount
        )
        result = await self._transact(
            LIQUIDATION_ENGINE, "liquidate", key, holder, amount
        )
        if approval is not None:
            result["approval"] = approval
        return result

    async def start_auction(self, asset_id: str, user: str) -> Dict[str, Any]:
        key = asset_id_to_bytes32(asset_id)
        return await self._transact(
            LIQUIDATION_ENGINE, "startAuction", key, to_address(user, "user")
        )

    async def set_liquidations_paused(self, paused: bool) -> Dict[str, Any]:
        function = "pauseLiquidations" if paused else "resumeLiquidations"
        return await self._transact(LIQUIDATION_ENGINE, function)

    async def set_pool_active(self, pool_id: str, active: bool) -> Dict[str, Any]:
        key = hex32_to_bytes(pool_id, "pool_id")
        function = "activatePool" if active else "deactivatePool"
        return await self._transact(POOL_MANAGER, function, key)

    # ---------------------------------------- unsigned transactions for wallets

    async def prepare_transaction(
        self, action: str, sender: str, params: Mapping[str, Any]
    ) -> Dict[str, Any]:
        """Build an unsigned transaction a user signs in their own wallet.

        Token approvals the action needs are returned as separate unsigned
        transactions. When an approval is required the main transaction is not
        simulated, because it would revert until the approval is mined.
        """
        self._require_enabled()
        if action not in PREPARE_ACTIONS:
            raise BlockchainInputError(
                "action must be one of: " + ", ".join(PREPARE_ACTIONS)
            )
        user = to_address(sender, "sender")
        return await getattr(self, f"_prepare_{action}")(user, params)

    @staticmethod
    def _need(params: Mapping[str, Any], *names: str) -> None:
        missing = [n for n in names if params.get(n) in (None, "")]
        if missing:
            raise BlockchainInputError("missing parameters: " + ", ".join(missing))

    async def _finalize(
        self,
        action: str,
        contract_name: str,
        function: str,
        args: List[Any],
        user: str,
        approvals: List[Any],
        summary: Dict[str, Any],
    ) -> Dict[str, Any]:
        contract = self._contract(contract_name)
        data = contract.encode_abi(function, args=args)
        required: List[Dict[str, Any]] = []
        for token, spender, amount in approvals:
            erc20 = self._client.contract(ERC20, token)
            current = int(
                await self._client.call(erc20.functions.allowance(user, spender))
            )
            if current < amount:
                approve = erc20.encode_abi("approve", args=[spender, amount])
                tx = await self._client.prepare(token, approve, user)
                required.append(
                    {
                        "token": to_address(token),
                        "spender": spender,
                        "amount_raw": str(amount),
                        "current_allowance_raw": str(current),
                        "transaction": jsonable(tx),
                    }
                )
        tx = await self._client.prepare(
            contract.address, data, user, simulate=not required
        )
        return {
            "action": action,
            "contract": contract_name,
            "function": function,
            "sender": user,
            "simulated": not required,
            "approvals": required,
            "transaction": jsonable(tx),
            **summary,
        }

    async def _prepare_mint(
        self, user: str, params: Mapping[str, Any]
    ) -> Dict[str, Any]:
        self._need(params, "asset_id", "collateral_amount", "mint_amount")
        key = asset_id_to_bytes32(params["asset_id"])
        factory = self._contract(SYNTHETIC_ASSET_FACTORY)
        collateral = await self._client.call(factory.functions.collateralOf(key))
        if is_zero_address(collateral):
            raise BlockchainNotFoundError(
                f"synthetic asset {bytes32_to_hex(key)} is not registered"
            )
        decimals = await self._decimals_of(collateral)
        deposit = to_units(params["collateral_amount"], decimals, "collateral_amount")
        minted = to_units(params["mint_amount"], 18, "mint_amount")
        return await self._finalize(
            "mint",
            SYNTHETIC_ASSET_FACTORY,
            "mintSynthetic",
            [key, deposit, minted],
            user,
            [(collateral, factory.address, deposit)],
            {"asset_id": bytes32_to_hex(key)},
        )

    async def _prepare_burn(
        self, user: str, params: Mapping[str, Any]
    ) -> Dict[str, Any]:
        self._need(params, "asset_id", "amount")
        key = asset_id_to_bytes32(params["asset_id"])
        amount = to_units(params["amount"], 18, "amount")
        return await self._finalize(
            "burn",
            SYNTHETIC_ASSET_FACTORY,
            "burnSynthetic",
            [key, amount],
            user,
            [],
            {"asset_id": bytes32_to_hex(key)},
        )

    async def _prepare_add_liquidity(
        self, user: str, params: Mapping[str, Any]
    ) -> Dict[str, Any]:
        self._need(params, "pool_id", "amounts")
        key = hex32_to_bytes(params["pool_id"], "pool_id")
        manager = self._contract(POOL_MANAGER)
        pool = await self._pool_detail(manager, key)
        amounts = params["amounts"]
        if not isinstance(amounts, (list, tuple)) or len(amounts) != len(
            pool["assets"]
        ):
            raise BlockchainInputError(
                f"amounts must list one value for each of the {len(pool['assets'])} pool assets"
            )
        raw: List[int] = []
        approvals: List[Any] = []
        for asset, value in zip(pool["assets"], amounts):
            if str(value).strip() in ("0", "0.0", ""):
                raw.append(0)
                continue
            units = to_units(value, asset["decimals"], f"amounts[{asset['symbol']}]")
            raw.append(units)
            approvals.append((asset["address"], manager.address, units))
        if not approvals:
            raise BlockchainInputError("at least one amount must be greater than zero")
        return await self._finalize(
            "add_liquidity",
            POOL_MANAGER,
            "addLiquidity",
            [key, raw],
            user,
            approvals,
            {"pool_id": bytes32_to_hex(key)},
        )

    async def _prepare_remove_liquidity(
        self, user: str, params: Mapping[str, Any]
    ) -> Dict[str, Any]:
        self._need(params, "pool_id", "percentage")
        key = hex32_to_bytes(params["pool_id"], "pool_id")
        try:
            percentage = int(params["percentage"])
        except (TypeError, ValueError):
            raise BlockchainInputError("percentage must be an integer from 1 to 100")
        if not 1 <= percentage <= 100:
            raise BlockchainInputError("percentage must be an integer from 1 to 100")
        return await self._finalize(
            "remove_liquidity",
            POOL_MANAGER,
            "removeLiquidity",
            [key, percentage],
            user,
            [],
            {"pool_id": bytes32_to_hex(key)},
        )

    async def _prepare_stake(
        self, user: str, params: Mapping[str, Any]
    ) -> Dict[str, Any]:
        self._need(params, "amount")
        decimals = await self._decimals_of(self._address(GOVERNANCE_TOKEN))
        amount = to_units(params["amount"], decimals, "amount")
        try:
            lock = int(params.get("lock_period", 0))
        except (TypeError, ValueError):
            raise BlockchainInputError("lock_period must be a whole number of seconds")
        if lock < 0:
            raise BlockchainInputError("lock_period must not be negative")
        return await self._finalize(
            "stake", GOVERNANCE_TOKEN, "stake", [amount, lock], user, [], {}
        )

    async def _prepare_unstake(
        self, user: str, params: Mapping[str, Any]
    ) -> Dict[str, Any]:
        self._need(params, "amount")
        decimals = await self._decimals_of(self._address(GOVERNANCE_TOKEN))
        amount = to_units(params["amount"], decimals, "amount")
        return await self._finalize(
            "unstake", GOVERNANCE_TOKEN, "unstake", [amount], user, [], {}
        )

    async def _prepare_claim_rewards(
        self, user: str, params: Mapping[str, Any]
    ) -> Dict[str, Any]:
        return await self._finalize(
            "claim_rewards", GOVERNANCE_TOKEN, "claimRewards", [], user, [], {}
        )
