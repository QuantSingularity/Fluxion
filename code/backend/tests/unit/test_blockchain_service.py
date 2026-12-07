"""BlockchainService behaviour against a fake chain client.

The fake evaluates real web3 ``ContractFunction`` objects, so argument types
are still validated against the bundled ABIs even though nothing is sent.
"""

from types import SimpleNamespace

import pytest
from config.settings import BlockchainSettings
from services.blockchain import (
    BlockchainConfigError,
    BlockchainDisabledError,
    BlockchainInputError,
    BlockchainNotFoundError,
    BlockchainRevertError,
    BlockchainService,
)
from services.blockchain.contracts import (
    ERC20,
    GOVERNANCE_TOKEN,
    LIQUIDATION_ENGINE,
    POOL_MANAGER,
    SYNTHETIC_ASSET_FACTORY,
    load_abi,
)
from services.blockchain.encoding import to_address
from web3 import AsyncWeb3

E18 = 10**18
FACTORY = "0x" + "f1" * 20
POOLS = "0x" + "f2" * 20
ENGINE = "0x" + "f3" * 20
TOKEN = "0x" + "f4" * 20
SYN = "0x" + "a1" * 20
COL = "0x" + "a2" * 20
ORACLE = "0x" + "a3" * 20
CL = "0x" + "a4" * 20
ASSET0 = "0x" + "b1" * 20
ASSET1 = "0x" + "b2" * 20
USER = "0x" + "c1" * 20
ZERO = "0x" + "00" * 20
ID_A = b"sBTC".ljust(32, b"\x00")
ID_B = b"sETH".ljust(32, b"\x00")
POOL_1 = b"\x01" * 32
POOL_2 = b"\x02" * 32
NOW = 1_000_000


class FakeClient:
    """Stands in for ChainClient; ``responses`` maps (address, function) to values."""

    def __init__(self, responses=None, logs=None, signer=None):
        self.responses = responses or {}
        self.logs = logs or {}
        self.signer_address = signer
        self.calls = 0
        self.sent = []
        self.prepared = []
        self.receipt = None
        self._w3 = AsyncWeb3()

    def contract(self, name, address):
        return self._w3.eth.contract(address=to_address(address), abi=load_abi(name))

    async def call(self, function):
        self.calls += 1
        key = (function.address.lower(), function.fn_name)
        assert key in self.responses, f"unexpected call {key}"
        value = self.responses[key]
        if callable(value):
            value = value(*function.args)
        if isinstance(value, Exception):
            raise value
        return value

    async def chain_id(self):
        return 31337

    async def block_number(self):
        return 100

    async def latest_block(self):
        return {"timestamp": NOW}

    async def get_balance(self, address):
        return 5 * E18

    async def get_code(self, address):
        return b"\x60"

    async def get_logs(self, contract, event_name, from_block, to_block, **kwargs):
        return self.logs.get(event_name, [])

    async def prepare(self, to, data, sender, value=0, simulate=True):
        tx = {
            "from": sender,
            "to": to,
            "data": data,
            "value": value,
            "chainId": 31337,
            "nonce": 7,
            "maxFeePerGas": 2 * 10**9,
            "maxPriorityFeePerGas": 10**9,
        }
        if simulate:
            tx["gas"] = 100_000
        self.prepared.append(tx)
        return tx

    async def send(self, to, data, contract_label, function_label, value=0):
        self.sent.append(SimpleNamespace(to=to, data=data, label=function_label))
        return {
            "transactionHash": b"\xaa" * 32,
            "status": 1,
            "blockNumber": 101,
            "from": self.signer_address,
            "to": to,
            "gasUsed": 90_000,
            "effectiveGasPrice": 10**9,
            "logs": [],
        }

    async def get_receipt(self, tx_hash):
        return self.receipt

    async def get_transaction(self, tx_hash):
        return None

    async def close(self):
        pass


def erc20(address, name, symbol, decimals=18, supply=0):
    return {
        (address, "name"): name,
        (address, "symbol"): symbol,
        (address, "decimals"): decimals,
        (address, "totalSupply"): supply,
    }


def factory_responses():
    asset = (SYN, COL, ORACLE, CL, b"\x07" * 32, 10**15, 50_000 * E18, 999_000, True)

    def oracle(asset_id):
        if asset_id == ID_B:
            return BlockchainRevertError("oracle price is stale")
        return (50_000 * E18, 999_900)

    responses = {
        (FACTORY, "getAssetCount"): 2,
        (FACTORY, "assetIds"): lambda i: [ID_A, ID_B][i],
        (FACTORY, "syntheticAssets"): lambda asset_id: asset,
        (FACTORY, "totalMinted"): lambda asset_id: 3 * E18,
        (FACTORY, "getOraclePrice"): oracle,
        (FACTORY, "collateralOf"): lambda asset_id: COL if asset_id == ID_A else ZERO,
        (FACTORY, "syntheticOf"): lambda asset_id: SYN,
        (FACTORY, "MIN_CR"): 15_000,
        (FACTORY, "LIQ_CR"): 12_000,
        (FACTORY, "LIQ_BONUS"): 500,
        (FACTORY, "STABILITY_FEE"): 200,
        (FACTORY, "ORACLE_STALENESS"): 3_600,
        (FACTORY, "MAX_LIQUIDATION_BPS"): 5_000,
    }
    responses.update(erc20(SYN, "Synthetic BTC", "sBTC", 18, 3 * E18))
    responses.update(erc20(COL, "USD Coin", "USDC", 6, 10**12))
    return responses


def make_service(responses=None, logs=None, signer=None, **overrides):
    values = dict(
        BLOCKCHAIN_ENABLED=True,
        SYNTHETIC_ASSET_ADDRESS=FACTORY,
        LIQUIDITY_POOL_ADDRESS=POOLS,
        LIQUIDATION_ENGINE_ADDRESS=ENGINE,
        GOVERNANCE_TOKEN_ADDRESS=TOKEN,
    )
    values.update(overrides)
    service = BlockchainService(BlockchainSettings(**values))
    service._client = FakeClient(responses or factory_responses(), logs, signer)
    return service


# ------------------------------------------------------------------- status


async def test_disabled_service_makes_no_rpc_calls():
    service = make_service(BLOCKCHAIN_ENABLED=False)
    report = await service.status()
    assert report["enabled"] is False and report["connected"] is False
    assert report["contracts"][SYNTHETIC_ASSET_FACTORY]["configured"] is True
    assert service._client.calls == 0
    with pytest.raises(BlockchainDisabledError):
        await service.list_synthetics()
    with pytest.raises(BlockchainDisabledError):
        service.contracts_info()
    with pytest.raises(BlockchainDisabledError):
        await service.prepare_transaction("stake", USER, {"amount": "1"})


async def test_enabled_status_without_a_signer():
    report = await make_service().status()
    assert report["connected"] is True
    assert report["network"]["chain_id"] == 31337
    assert report["network"]["chain_id_matches"] is False  # ETH_CHAIN_ID defaults to 1
    assert report["signer"] == {
        "configured": False,
        "address": None,
        "balance_wei": None,
        "balance": None,
        "can_send": False,
    }
    assert all(info["deployed"] for info in report["contracts"].values())


async def test_status_with_matching_chain_and_signer():
    service = make_service(ETH_CHAIN_ID=31337)
    service._client.signer_address = USER
    report = await service.status()
    assert report["network"]["chain_id_matches"] is True
    assert report["signer"]["can_send"] is True
    assert report["signer"]["balance"] == "5"


async def test_rpc_credentials_are_not_reported():
    service = make_service(ETH_RPC_URL="https://user:pass@rpc.example:8545/v3/APIKEY")
    report = await service.status()
    assert report["network"]["rpc"] == "https://rpc.example:8545"


async def test_unconfigured_contract_names_its_setting():
    service = make_service(LIQUIDITY_POOL_ADDRESS=None)
    with pytest.raises(BlockchainConfigError, match="LIQUIDITY_POOL_ADDRESS"):
        await service.get_pool("0x" + "01" * 32)


# ---------------------------------------------------------------- synthetics


async def test_list_synthetics_shapes_and_staleness():
    data = await make_service().list_synthetics()
    assert data["total"] == 2
    first, second = data["items"]
    assert first["symbol"] == "sBTC" and second["symbol"] == "sETH"
    assert first["oracle"] == {
        "price": "50000",
        "price_raw": str(50_000 * E18),
        "updated_at": 999_900,
        "age_seconds": 100,
        "stale": False,
    }
    assert second["oracle"] is None and "stale" in second["oracle_error"]
    assert first["collateral_token"]["decimals"] == 6
    assert first["total_minted"] == "3"
    assert first["cached_price"] == "50000"
    assert data["parameters"]["min_collateral_ratio_bps"] == 15_000


async def test_list_synthetics_pagination():
    service = make_service()
    page = await service.list_synthetics(limit=1, offset=1)
    assert [i["symbol"] for i in page["items"]] == ["sETH"]
    assert page["total"] == 2
    empty = await service.list_synthetics(limit=5, offset=5)
    assert empty["items"] == []
    for limit, offset in ((0, 0), (500, 0), (5, -1)):
        with pytest.raises(BlockchainInputError):
            await service.list_synthetics(limit, offset)


async def test_stale_oracle_is_flagged():
    responses = factory_responses()
    responses[(FACTORY, "getOraclePrice")] = lambda asset_id: (50_000 * E18, 1_000)
    detail = await make_service(responses).get_synthetic("sBTC")
    assert detail["oracle"]["stale"] is True
    assert detail["parameters"]["oracle_staleness_seconds"] == 3_600


async def test_unregistered_synthetic_is_not_found():
    responses = factory_responses()
    responses[(FACTORY, "syntheticAssets")] = lambda asset_id: (
        ZERO,
        ZERO,
        ZERO,
        ZERO,
        b"\x00" * 32,
        0,
        0,
        0,
        False,
    )
    with pytest.raises(BlockchainNotFoundError):
        await make_service(responses).get_synthetic("sNOPE")


@pytest.mark.parametrize(
    "collateral, debt, ratio, liquidatable, expected",
    [
        (90_000 * 10**6, 0, 0, False, "no_debt"),
        (90_000 * 10**6, E18, 30_000, False, "healthy"),
        (90_000 * 10**6, E18, 14_000, False, "undercollateralized"),
        (90_000 * 10**6, E18, 9_000, True, "liquidatable"),
    ],
)
async def test_position_health(collateral, debt, ratio, liquidatable, expected):
    responses = factory_responses()
    responses[(FACTORY, "getPosition")] = lambda a, u: (
        collateral,
        debt,
        ratio,
        liquidatable,
    )
    responses[(FACTORY, "positions")] = lambda a, u: (collateral, debt, 555)
    position = await make_service(responses).get_position("sBTC", USER)
    assert position["health"] == expected
    assert position["collateral"] == (
        "90000" if collateral else "0"
    )  # six-decimal collateral token
    assert position["fee_timestamp"] == 555
    assert position["collateral_ratio_percent"] == str(ratio / 100).rstrip("0").rstrip(
        "."
    )


async def test_position_of_unknown_asset_is_not_found():
    with pytest.raises(BlockchainNotFoundError):
        await make_service().get_position("sETH", USER)


# --------------------------------------------------------------------- pools


def pool_responses():
    def get_pool(pool_id):
        if pool_id == POOL_2:
            return ([], [], 0, 0, False, 0)
        return (
            [ASSET0, ASSET1],
            [5 * 10**17, 5 * 10**17],
            3 * 10**15,
            100,
            True,
            30_000 * E18,
        )

    responses = {
        (POOLS, "getPool"): get_pool,
        (POOLS, "getAssetPrice"): lambda asset, pool: (
            BlockchainRevertError("no price")
            if asset.lower() == ASSET1
            else 2_000 * 10**8
        ),
        (POOLS, "getUserLiquidity"): lambda pool, user: 7 * E18,
        (POOLS, "getUserPoolCount"): lambda user: 2,
        (POOLS, "getUserPoolAtIndex"): lambda user, i: [POOL_1, POOL_2][i],
    }
    responses.update(erc20(ASSET0, "Wrapped Ether", "WETH"))
    responses.update(erc20(ASSET1, "Dai", "DAI"))
    return responses


async def test_pool_detail_uses_fractions_and_raw_oracle_prices():
    service = make_service(pool_responses())
    pool = await service.get_pool("0x" + POOL_1.hex())
    assert pool["fee"] == "0.003" and pool["fee_percent"] == "0.3"
    assert pool["amplification"] == 100 and pool["active"] is True
    assert pool["total_liquidity"] == "30000"
    weth, dai = pool["assets"]
    assert (weth["symbol"], weth["weight"], weth["weight_percent"]) == (
        "WETH",
        "0.5",
        "50",
    )
    assert weth["oracle_price_raw"] == str(2_000 * 10**8)
    assert dai["oracle_price_raw"] is None


async def test_pools_are_listed_from_creation_events():
    logs = {"PoolCreated": [{"args": {"poolId": POOL_1}}, {"args": {"poolId": POOL_1}}]}
    service = make_service(pool_responses(), logs)
    data = await service.list_pools(limit=1, offset=1)
    assert data["total"] == 2 and len(data["items"]) == 1


async def test_unknown_pool_is_not_found_and_ids_are_validated():
    service = make_service(pool_responses())
    with pytest.raises(BlockchainNotFoundError):
        await service.get_pool("0x" + POOL_2.hex())
    with pytest.raises(BlockchainInputError):
        await service.get_pool("0x1234")


async def test_user_pools_and_liquidity():
    service = make_service(pool_responses())
    pools = await service.get_user_pools(USER)
    assert pools["total"] == 2
    assert pools["pool_ids"] == ["0x" + POOL_1.hex(), "0x" + POOL_2.hex()]
    liquidity = await service.get_user_liquidity("0x" + POOL_1.hex(), USER)
    assert liquidity["liquidity"] == "7"


# ----------------------------------------------------------- engine and token


def engine_responses():
    names = {
        "liquidationsPaused": False,
        "totalBadDebt": 2 * E18,
        "totalLiquidatedUSD": 10 * E18,
        "insuranceFund": COL,
        "vault": FACTORY,
        "LIQ_CR_SOFT": 13_000,
        "LIQ_CR_HARD": 12_000,
        "LIQ_CR_CRIT": 11_000,
        "BONUS_SOFT": 500,
        "BONUS_HARD": 800,
        "BONUS_CRIT": 1_000,
        "MAX_LIQUIDATION_RATIO": 5_000,
        "AUCTION_DURATION": 100,
        "AUCTION_BPS_PER_BLOCK": 10,
    }
    responses = {(ENGINE, name): value for name, value in names.items()}
    responses[(ENGINE, "liquidatorStats")] = lambda a: (4, 3 * E18, 9 * E18)
    responses[(ENGINE, "auctions")] = lambda key: (55, True)
    responses[(ENGINE, "getAuctionBonus")] = BlockchainRevertError("no auction")
    responses[(COL, "balanceOf")] = lambda a: 250 * 10**6
    responses.update(erc20(COL, "USD Coin", "USDC", 6))
    return responses


async def test_liquidation_status_reports_tiers_and_reserve():
    status = await make_service(engine_responses()).liquidation_status()
    assert status["paused"] is False
    assert status["tiers"]["critical"] == {"ratio_bps": 11_000, "bonus_bps": 1_000}
    assert status["insurance_fund"]["token"]["symbol"] == "USDC"
    assert status["insurance_fund"]["balance"] == "250"
    assert status["total_bad_debt"] == "2"


async def test_liquidator_stats_and_auction():
    service = make_service(engine_responses())
    stats = await service.get_liquidator_stats(USER)
    assert stats["total_liquidations"] == 4 and stats["total_debt_repaid"] == "9"
    auction = await service.get_auction("sBTC", USER)
    assert auction["active"] is True and auction["start_block"] == 55
    assert auction["current_bonus_bps"] is None
    assert (
        auction["position_key"].startswith("0x") and len(auction["position_key"]) == 66
    )


def token_responses():
    names = {
        "name": "Fluxion",
        "symbol": "FLX",
        "decimals": 18,
        "totalSupply": 1_000 * E18,
        "MAX_SUPPLY": 10_000 * E18,
        "totalStaked": 100 * E18,
        "paused": False,
        "rewardRate": 5,
        "treasury": USER,
        "treasuryFeeRate": 50,
        "maxTransferAmount": 500 * E18,
        "dailyTransferLimit": 900 * E18,
        "proposalThreshold": 10 * E18,
        "quorumPercentage": 4,
        "votingDelay": 1,
        "votingPeriod": 5,
        "whitelistEnabled": False,
        "totalFeesCollected": E18,
        "totalVestingAmount": 0,
    }
    responses = {(TOKEN, name): value for name, value in names.items()}
    responses[(TOKEN, "balanceOf")] = lambda a: 42 * E18
    responses[(TOKEN, "getVotes")] = lambda a: 40 * E18
    responses[(TOKEN, "stakingInfo")] = lambda a: (10 * E18, 11, 12, 3_600, True)
    responses[(TOKEN, "pendingRewards")] = lambda a: E18 // 2
    responses[(TOKEN, "blacklisted")] = lambda a: False
    responses[(TOKEN, "whitelisted")] = lambda a: True
    responses[(TOKEN, "getVestingScheduleCount")] = lambda a: 2
    return responses


async def test_governance_token_views():
    service = make_service(token_responses())
    info = await service.token_info()
    assert info["symbol"] == "FLX" and info["total_staked"] == "100"
    assert info["governance"]["quorum_percent"] == 4
    account = await service.token_account(USER)
    assert account["balance"] == "42" and account["voting_power"] == "40"
    assert account["staking"]["locked"] is True
    assert account["staking"]["pending_rewards"] == "0.5"
    assert account["whitelisted"] is True and account["vesting_schedules"] == 2


# -------------------------------------------------------------------- events


async def test_event_validation_happens_before_any_rpc():
    service = make_service()
    for args, kwargs in (
        (("nothing", "Minted"), {}),
        (("factory", "NoSuchEvent"), {}),
        (("factory", "Minted"), {"limit": 0}),
        (("factory", "Minted"), {"limit": 10_000}),
        (("factory", "Minted"), {"from_block": 90, "to_block": 10}),
    ):
        with pytest.raises(BlockchainInputError):
            await service.get_events(*args, **kwargs)
    assert service._client.calls == 0


async def test_events_are_serialised():
    logs = {
        "Minted": [
            {
                "blockNumber": 9,
                "transactionHash": b"\x01" * 32,
                "logIndex": 0,
                "args": {"user": USER, "amount": 2**70, "assetId": ID_A},
            }
        ]
    }
    data = await make_service(logs=logs).get_events("factory", "Minted", limit=5)
    item = data["items"][0]
    assert item["args"]["amount"] == str(2**70)
    assert item["args"]["assetId"] == "0x" + ID_A.hex()
    assert item["transaction_hash"] == "0x" + "01" * 32
    assert data["contract"] == SYNTHETIC_ASSET_FACTORY


async def test_transaction_lookup_states():
    service = make_service()
    tx_hash = "0x" + "aa" * 32
    with pytest.raises(BlockchainNotFoundError):
        await service.get_transaction(tx_hash)
    with pytest.raises(BlockchainInputError):
        await service.get_transaction("0x12")
    service._client.receipt = {
        "transactionHash": b"\xaa" * 32,
        "status": 1,
        "blockNumber": 5,
        "from": USER,
        "to": FACTORY,
        "gasUsed": 21_000,
        "effectiveGasPrice": 7,
        "logs": [],
    }
    summary = await service.get_transaction(tx_hash)
    assert summary["status"] == "success" and summary["block_number"] == 5
    assert summary["transaction_hash"] == tx_hash


# --------------------------------------------------------- unsigned prepares


def prepare_responses(allowance):
    responses = factory_responses()
    responses.update(pool_responses())
    responses[(COL, "allowance")] = lambda owner, spender: allowance
    responses[(ASSET0, "allowance")] = lambda owner, spender: allowance
    responses[(ASSET1, "allowance")] = lambda owner, spender: allowance
    responses[(SYN, "allowance")] = lambda owner, spender: allowance
    return responses


def encode(service, name, function, *args):
    return service._client.contract(name, service._address(name)).encode_abi(
        function, args=list(args)
    )


async def test_prepare_mint_returns_an_approval_when_allowance_is_short():
    service = make_service(prepare_responses(allowance=0))
    result = await service.prepare_transaction(
        "mint",
        USER,
        {"asset_id": "sBTC", "collateral_amount": "300", "mint_amount": "0.5"},
    )
    assert result["simulated"] is False
    approval = result["approvals"][0]
    assert approval["token"].lower() == COL and approval["amount_raw"] == str(
        300 * 10**6
    )
    assert approval["transaction"]["gas"] == 100_000
    assert "gas" not in result["transaction"]
    assert result["transaction"]["data"] == encode(
        service, SYNTHETIC_ASSET_FACTORY, "mintSynthetic", ID_A, 300 * 10**6, E18 // 2
    )


async def test_prepare_mint_is_simulated_when_allowance_is_enough():
    service = make_service(prepare_responses(allowance=10**30))
    result = await service.prepare_transaction(
        "mint",
        USER,
        {"asset_id": "sBTC", "collateral_amount": "300", "mint_amount": "0.5"},
    )
    assert result["simulated"] is True and result["approvals"] == []
    assert result["transaction"]["gas"] == 100_000
    assert result["transaction"]["from"] == to_address(USER)


@pytest.mark.parametrize(
    "action, params, message",
    [
        ("teleport", {}, "action must be one of"),
        ("mint", {"asset_id": "sBTC"}, "missing parameters"),
        (
            "mint",
            {"asset_id": "sBTC", "collateral_amount": "0", "mint_amount": "1"},
            "greater than zero",
        ),
        (
            "mint",
            {"asset_id": "sBTC", "collateral_amount": "1.0000001", "mint_amount": "1"},
            "decimal places",
        ),
        ("burn", {"asset_id": "sBTC", "amount": "-3"}, "greater than zero"),
        (
            "remove_liquidity",
            {"pool_id": "0x" + "01" * 32, "percentage": 0},
            "1 to 100",
        ),
        (
            "remove_liquidity",
            {"pool_id": "0x" + "01" * 32, "percentage": "abc"},
            "1 to 100",
        ),
        ("stake", {"amount": "1", "lock_period": -5}, "negative"),
        ("stake", {"amount": "1", "lock_period": "soon"}, "whole number"),
        ("unstake", {}, "missing parameters"),
    ],
)
async def test_prepare_rejects_bad_input(action, params, message):
    responses = prepare_responses(allowance=0)
    responses.update(token_responses())
    with pytest.raises(BlockchainInputError, match=message):
        await make_service(responses).prepare_transaction(action, USER, params)


async def test_prepare_add_liquidity_approves_only_non_zero_legs():
    service = make_service(prepare_responses(allowance=0))
    result = await service.prepare_transaction(
        "add_liquidity", USER, {"pool_id": "0x" + POOL_1.hex(), "amounts": ["2", "0"]}
    )
    assert [a["token"].lower() for a in result["approvals"]] == [ASSET0]
    assert result["transaction"]["data"] == encode(
        service, POOL_MANAGER, "addLiquidity", POOL_1, [2 * E18, 0]
    )
    for amounts in (["1"], ["1", "1", "1"], ["0", "0"]):
        with pytest.raises(BlockchainInputError):
            await service.prepare_transaction(
                "add_liquidity",
                USER,
                {"pool_id": "0x" + POOL_1.hex(), "amounts": amounts},
            )


async def test_prepare_governance_actions():
    responses = prepare_responses(allowance=0)
    responses.update(token_responses())
    service = make_service(responses)
    stake = await service.prepare_transaction(
        "stake", USER, {"amount": "10", "lock_period": 60}
    )
    assert stake["transaction"]["data"] == encode(
        service, GOVERNANCE_TOKEN, "stake", 10 * E18, 60
    )
    claim = await service.prepare_transaction("claim_rewards", USER, {})
    assert claim["transaction"]["data"] == encode(
        service, GOVERNANCE_TOKEN, "claimRewards"
    )
    unstake = await service.prepare_transaction("unstake", USER, {"amount": "1"})
    assert unstake["function"] == "unstake"


# --------------------------------------------------------- signed operator writes


async def test_writes_need_a_signer_before_anything_is_sent():
    service = make_service(prepare_responses(allowance=0))
    with pytest.raises(BlockchainConfigError, match="signer"):
        await service.liquidate("sBTC", USER, "1")
    assert service._client.sent == []


async def test_liquidate_grants_the_engine_allowance_first():
    service = make_service(prepare_responses(allowance=0), signer=USER)
    result = await service.liquidate("sBTC", USER, "0.5")
    assert [s.label for s in service._client.sent] == ["approve", "liquidate"]
    assert service._client.sent[0].to.lower() == SYN
    assert service._client.sent[1].data == encode(
        service, LIQUIDATION_ENGINE, "liquidate", ID_A, to_address(USER), E18 // 2
    )
    assert result["approval"]["status"] == "success"
    assert result["transaction"]["status"] == "success"


async def test_liquidate_skips_the_approval_when_it_already_exists():
    responses = prepare_responses(allowance=0)
    responses[(SYN, "allowance")] = lambda owner, spender: 10**30
    service = make_service(responses, signer=USER)
    result = await service.liquidate("sBTC", USER, "0.5")
    assert [s.label for s in service._client.sent] == ["liquidate"]
    assert "approval" not in result


async def test_simple_operator_writes_target_the_right_contracts():
    service = make_service(prepare_responses(allowance=0), signer=USER)
    await service.refresh_price("sBTC")
    await service.set_liquidations_paused(True)
    await service.set_liquidations_paused(False)
    await service.set_pool_active("0x" + POOL_1.hex(), True)
    await service.set_pool_active("0x" + POOL_1.hex(), False)
    await service.start_auction("sBTC", USER)
    sent = service._client.sent
    assert [s.label for s in sent] == [
        "refreshPrice",
        "pauseLiquidations",
        "resumeLiquidations",
        "activatePool",
        "deactivatePool",
        "startAuction",
    ]
    assert [s.to.lower() for s in sent] == [
        FACTORY,
        ENGINE,
        ENGINE,
        POOLS,
        POOLS,
        ENGINE,
    ]


async def test_liquidate_validates_before_sending():
    service = make_service(prepare_responses(allowance=0), signer=USER)
    with pytest.raises(BlockchainInputError):
        await service.liquidate("sBTC", "not-an-address", "1")
    with pytest.raises(BlockchainInputError):
        await service.liquidate("sBTC", USER, "0")
    with pytest.raises(BlockchainNotFoundError):
        responses = prepare_responses(allowance=0)
        responses[(FACTORY, "syntheticOf")] = lambda asset_id: ZERO
        await make_service(responses, signer=USER).liquidate("sBTC", USER, "1")
    assert service._client.sent == []


def test_contracts_info_lists_settings():
    info = make_service().contracts_info()
    assert info[POOL_MANAGER]["setting"] == "LIQUIDITY_POOL_ADDRESS"
    assert info[SYNTHETIC_ASSET_FACTORY]["address"].lower() == FACTORY
    assert ERC20 not in info
